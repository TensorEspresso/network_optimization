// Native scoring engine — implementation.
#include "engine.h"

#include <cmath>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <set>
#include <vector>

namespace {


struct EngineImpl {
    int member_count = 0;
    std::vector<double> member_lat;
    std::vector<double> member_lon;
    std::vector<int> member_county;

    int provider_count = 0;
    std::vector<double> provider_lat;
    std::vector<double> provider_lon;
    std::vector<int> provider_entity;
    std::vector<int> provider_specialty;

    int cell_count = 0;
    std::vector<int> cell_county;
    std::vector<int> cell_specialty;
    std::vector<double> cell_radius_rad;

    int entity_count = 0;
    std::vector<int> entity_provider_count;  // providers per entity

    // Precomputed per-entity, per-cell bitsets.
    // words_per_cell = (member_count + 63) / 64
    int words_per_cell = 0;
    std::vector<std::vector<std::vector<uint64_t>>> entity_cell_mask;  // [entity][cell] = words

    std::vector<int> members_of_county;  // flat concatenated member indices
    std::vector<int> county_start;       // members_of_county[county_start[c] .. county_start[c+1])

    std::vector<bool> in_network;
    std::vector<bool> aside;

    static int num_words(int n) { return (n + 63) / 64; }

    double haversine_rad(double lat1, double lon1, double lat2, double lon2) const {
        const double phi1 = lat1 * M_PI / 180.0;
        const double phi2 = lat2 * M_PI / 180.0;
        const double dphi = (lat2 - lat1) * M_PI / 180.0;
        const double dl = (lon2 - lon1) * M_PI / 180.0;
        const double s2 = std::sin(dphi / 2.0) * std::sin(dphi / 2.0)
                        + std::cos(phi1) * std::cos(phi2) * std::sin(dl / 2.0) * std::sin(dl / 2.0);
        // Clamp tiny negative due to floating point
        const double a = s2 < 0.0 ? 0.0 : s2;
        return 2.0 * std::asin(std::sqrt(a));
    }

    // Count members covered in cell c (bitset OR over given entities).
    int cell_covered_count(int c, const std::vector<int>* extra_entity) const {
        const int words = words_per_cell;
        std::vector<uint64_t> or_mask(words, 0ULL);

        for (int e = 0; e < entity_count; ++e) {
            if (!in_network[e]) continue;
            const std::vector<uint64_t>& m = entity_cell_mask[e][c];
            for (int w = 0; w < words; ++w) or_mask[w] |= m[w];
        }
        if (extra_entity && !extra_entity->empty()) {
            const int extra = (*extra_entity)[0];
            if (!in_network[extra] && !aside[extra]) {
                const std::vector<uint64_t>& m = entity_cell_mask[extra][c];
                for (int w = 0; w < words; ++w) or_mask[w] |= m[w];
            }
        }

        int count = 0;
        for (int w = 0; w < words; ++w) count += __builtin_popcountll(or_mask[w]);
        // Only count members that belong to this cell's county — the mask
        // already only sets bits for that county, but double-check consistency.
        return count;
    }

    int members_in_county(int c) const {
        const int from = county_start[cell_county[c]];
        const int to = county_start[cell_county[c] + 1];
        return to - from;
    }

    double score_with_extra(const std::vector<int>& extra) const {
        if (cell_count == 0) return 0.0;
        double sum = 0.0;
        for (int c = 0; c < cell_count; ++c) {
            int total = members_in_county(c);
            int covered = cell_covered_count(c, extra.empty() ? nullptr : &extra);
            sum += total > 0 ? (double(covered) / double(total)) : 0.0;
        }
        return sum / double(cell_count) * 100.0;
    }
};

}  // namespace

extern "C" {

Engine* engine_build(int member_count, int provider_count, int cell_count,
                     const double* member_lat, const double* member_lon,
                     const int* member_county,
                     const double* provider_lat, const double* provider_lon,
                     const int* provider_entity, const int* provider_specialty,
                     const int* cell_county, const int* cell_specialty,
                     const double* cell_radius_rad) {
    if (member_count <= 0 || cell_count <= 0) return nullptr;

    auto* e = new EngineImpl();
    e->member_count = member_count;
    e->member_lat.assign(member_lat, member_lat + member_count);
    e->member_lon.assign(member_lon, member_lon + member_count);
    e->member_county.assign(member_county, member_county + member_count);

    e->provider_count = provider_count;
    if (provider_count > 0) {
        e->provider_lat.assign(provider_lat, provider_lat + provider_count);
        e->provider_lon.assign(provider_lon, provider_lon + provider_count);
        e->provider_entity.assign(provider_entity, provider_entity + provider_count);
        e->provider_specialty.assign(provider_specialty, provider_specialty + provider_count);
    }

    e->cell_count = cell_count;
    e->cell_county.assign(cell_county, cell_county + cell_count);
    e->cell_specialty.assign(cell_specialty, cell_specialty + cell_count);
    e->cell_radius_rad.assign(cell_radius_rad, cell_radius_rad + cell_count);

    // Find max/min specialty and county indices to allocate vectors
    int max_entity = -1;
    int max_county = -1;
    int max_specialty = -1;
    for (int i = 0; i < member_count; ++i) max_county = std::max(max_county, member_county[i]);
    for (int i = 0; i < provider_count; ++i) {
        max_entity = std::max(max_entity, provider_entity[i]);
        max_specialty = std::max(max_specialty, provider_specialty[i]);
    }
    for (int i = 0; i < cell_count; ++i) {
        max_county = std::max(max_county, cell_county[i]);
        max_specialty = std::max(max_specialty, cell_specialty[i]);
    }
    if (max_entity < 0) max_entity = 0;
    if (max_county < 0) max_county = 0;

    e->entity_count = max_entity + 1;
    e->entity_provider_count.assign(e->entity_count, 0);

    // Members per county (members_of_county is not actually used — county
    // iteration uses members_in_county via county_start; keep layout simple)
    e->county_start.assign(max_county + 2, 0);
    for (int c = 0; c <= max_county; ++c) {
        e->county_start[c + 1] = e->county_start[c] +
                                 int(std::count(e->member_county.begin(), e->member_county.end(), c));
    }
    e->members_of_county.assign(member_count, 0);
    std::vector<int> cursor(e->county_start.begin(), e->county_start.end());
    for (int m = 0; m < member_count; ++m) {
        const int c = e->member_county[m];
        e->members_of_county[cursor[c]++] = m;
    }

    // Build per-entity per-cell coverage bitsets
    e->words_per_cell = EngineImpl::num_words(member_count);
    e->entity_cell_mask.assign(e->entity_count,
                               std::vector<std::vector<uint64_t>>(cell_count));

    // Group providers by entity
    std::vector<std::vector<int>> providers_of_entity(e->entity_count);
    for (int p = 0; p < provider_count; ++p) providers_of_entity[e->provider_entity[p]].push_back(p);

    // For each entity: its specialty set
    // Then for each cell with matching specialty: bitset
    for (int ent = 0; ent < e->entity_count; ++ent) {
        std::set<int> ent_specs;
        for (int p : providers_of_entity[ent]) {
            ent_specs.insert(e->provider_specialty[p]);
            e->entity_provider_count[ent]++;
        }
        for (int c = 0; c < cell_count; ++c) {
            if (ent_specs.find(e->cell_specialty[c]) == ent_specs.end()) {
                // no matching specialty — leave mask empty
                e->entity_cell_mask[ent][c].assign(e->words_per_cell, 0ULL);
                continue;
            }
            std::vector<uint64_t> mask(e->words_per_cell, 0ULL);
            const int from = e->county_start[e->cell_county[c]];
            const int to = e->county_start[e->cell_county[c] + 1];
            for (int p : providers_of_entity[ent]) {
                const double plat = e->provider_lat[p];
                const double plon = e->provider_lon[p];
                const double radius = e->cell_radius_rad[c];
                for (int i = from; i < to; ++i) {
                    const int m = e->members_of_county[i];
                    const double d = e->haversine_rad(e->member_lat[m], e->member_lon[m], plat, plon);
                    // radius_rad is in radians of arc; haversine_rad returns radians too
                    if (d <= radius) {
                        mask[m / 64] |= (1ULL << (m % 64));
                    }
                }
            }
            e->entity_cell_mask[ent][c] = mask;
        }
    }

    e->in_network.assign(e->entity_count, false);
    e->aside.assign(e->entity_count, false);

    return (Engine*)e;
}

void engine_free(Engine* e) {
    delete (EngineImpl*)e;
}

int engine_entity_count(Engine* e) {
    return ((EngineImpl*)e)->entity_count;
}

int engine_cell_count(Engine* e) {
    return ((EngineImpl*)e)->cell_count;
}

int engine_is_in_network(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return 0;
    return p->in_network[entity_idx] ? 1 : 0;
}

int engine_is_aside(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return 0;
    return p->aside[entity_idx] ? 1 : 0;
}

double engine_score(Engine* e) {
    auto* p = (EngineImpl*)e;
    std::vector<int> extra;
    return p->score_with_extra(extra);
}

double engine_score_candidate(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return engine_score(e);
    std::vector<int> extra{entity_idx};
    return p->score_with_extra(extra);
}

void engine_add(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return;
    if (p->aside[entity_idx]) return;
    p->in_network[entity_idx] = true;
}

void engine_remove(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return;
    p->in_network[entity_idx] = false;
}

void engine_clear_network(Engine* e) {
    auto* p = (EngineImpl*)e;
    std::fill(p->in_network.begin(), p->in_network.end(), false);
}

void engine_set_aside(Engine* e, int entity_idx, int aside) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return;
    p->aside[entity_idx] = (aside != 0);
    if (p->aside[entity_idx]) {
        // An entity that is set aside must not be in the network.
        p->in_network[entity_idx] = false;
    }
}

}  // extern "C"
