// Native scoring engine — implementation.
#include "engine.h"

#include <cmath>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <set>
#include <vector>

namespace {

constexpr double EARTH_RADIUS_MI = 3958.8;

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

    // Per-entity, per-cell coverage bitsets.
    // words_per_cell = (member_count + 63) / 64
    int words_per_cell = 0;
    std::vector<std::vector<std::vector<uint64_t>>> entity_cell_mask;  // [entity][cell] = words

    std::vector<int> members_of_county;  // flat concatenated member indices
    std::vector<int> county_start;       // members_of_county[county_start[c] .. county_start[c+1])

    std::vector<bool> in_roster;
    std::vector<bool> aside;

    // ── distance objective state ──
    // specialty_count = max provider specialty index + 1 (unknown-specialty
    // cells have specialty -1 and no providers).
    int specialty_count = 0;
    // Per-entity × member: min haversine distance (miles) to any provider of
    // this entity. Flat [entity][member].
    std::vector<double> entity_member_dist;
    // Eligibility: [entity][cell] = 1 if the entity has >= 1 provider with
    // the cell's specialty.
    std::vector<std::vector<uint8_t>> eligible;
    // Running per-member min distance per specialty: m1n[member][specialty].
    // Reset to INF when the roster is empty or entities are removed.
    std::vector<double> m1n;  // [member][specialty], INF-padded
    // Running per-cell mean distance (miles) for cells with members.
    std::vector<double> cell_distance;  // [cell]
    // Singleton-roster raw distance min/max (normalization, computed at build).
    double min_norm = 0.0;
    double max_norm = 1.0;
    // Dataset-wide worst-case distance (max over all member×provider pairs).
    double max_distance = 0.0;
    // Count of cells with >= 1 member (the denominator for the raw mean).
    int scored_cell_count = 0;

    // ── weighted objective state ──
    // Per-entity metric sums (flat [entity][metric]), pool min/max, and the
    // running roster totals. Weights + distance_weight are session state.
    int metric_count = 0;
    std::vector<double> entity_metric_sums;   // flat [entity][metric]
    std::vector<double> metric_min;           // [metric]
    std::vector<double> metric_max;           // [metric]
    std::vector<double> roster_metric_sums;   // [metric] running
    std::vector<double> objective_weights;    // [metric] session
    int roster_provider_count = 0;            // total providers in roster
    double distance_weight = 0.0;

    static int num_words(int n) { return (n + 63) / 64; }

    double normalize_metric(double v, int c) const {
        if (metric_max[c] == metric_min[c]) return 50.0;
        return (v - metric_min[c]) / (metric_max[c] - metric_min[c]) * 100.0;
    }

    double metric_weight_sum() const {
        double s = 0.0;
        for (int c = 0; c < metric_count; ++c) s += objective_weights[c];
        return s;
    }

    // Add entity to the running roster metric totals (O(metric_count)).
    void roster_add_metric(int entity_idx) {
        int pc = entity_provider_count[entity_idx];
        roster_provider_count += pc;
        if (metric_count == 0) return;
        const double* sums = &entity_metric_sums[entity_idx * metric_count];
        for (int c = 0; c < metric_count; ++c) roster_metric_sums[c] += sums[c];
    }

    void roster_remove_metric(int entity_idx) {
        int pc = entity_provider_count[entity_idx];
        roster_provider_count -= pc;
        if (metric_count == 0) return;
        const double* sums = &entity_metric_sums[entity_idx * metric_count];
        for (int c = 0; c < metric_count; ++c) roster_metric_sums[c] -= sums[c];
    }

    void roster_reset_metric() {
        std::fill(roster_metric_sums.begin(), roster_metric_sums.end(), 0.0);
        roster_provider_count = 0;
    }

    // Full weighted score for the roster (or roster+candidate). Mirrors the
    // numpy reference: empty roster → 0.0; if non-access weight is 0 → access.
    double score_weighted_impl(int candidate_idx) const {
        const bool is_candidate =
            candidate_idx >= 0 && candidate_idx < entity_count &&
            !aside[candidate_idx] && !in_roster[candidate_idx];
        const int total_provider_count =
            roster_provider_count + (is_candidate ? entity_provider_count[candidate_idx] : 0);
        if (total_provider_count == 0) return 0.0;

        std::vector<int> extra;
        double access, distance;
        if (is_candidate) {
            extra = {candidate_idx};
            access = score_with_extra(extra);
            distance = normalize_distance(raw_distance_with(candidate_idx));
        } else {
            access = score_with_extra(extra);  // empty extra
            distance = score_distance();
        }

        const double non_access_w = distance_weight + metric_weight_sum();
        if (non_access_w <= 0.0) return access;
        const double access_w = std::max(0.0, 1.0 - non_access_w);

        double score = access_w * access;
        if (distance_weight > 0.0) score += distance_weight * distance;

        const double* cand_sums = (is_candidate && metric_count > 0)
                                 ? &entity_metric_sums[candidate_idx * metric_count] : nullptr;
        for (int c = 0; c < metric_count; ++c) {
            const double w = objective_weights[c];
            if (w == 0.0) continue;
            double v = roster_metric_sums[c];
            if (cand_sums) v += cand_sums[c];
            const double mean = v / double(total_provider_count);
            score += w * normalize_metric(mean, c);
        }
        return score;
    }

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
            if (!in_roster[e]) continue;
            const std::vector<uint64_t>& m = entity_cell_mask[e][c];
            for (int w = 0; w < words; ++w) or_mask[w] |= m[w];
        }
        if (extra_entity && !extra_entity->empty()) {
            const int extra = (*extra_entity)[0];
            if (!in_roster[extra] && !aside[extra]) {
                const std::vector<uint64_t>& m = entity_cell_mask[extra][c];
                for (int w = 0; w < words; ++w) or_mask[w] |= m[w];
            }
        }

        int count = 0;
        for (int w = 0; w < words; ++w) count += __builtin_popcountll(or_mask[w]);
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

    // ── distance objective ──

    bool cell_has_members(int c) const {
        return members_in_county(c) > 0;
    }

    int m1n_index(int m, int specialty) const {
        return m * specialty_count + specialty;
    }

    // Recompute per-member min distance per specialty from the in-roster set.
    void recompute_m1n() {
        const double INF = max_distance;
        std::fill(m1n.begin(), m1n.end(), INF);
        for (int e = 0; e < entity_count; ++e) {
            if (!in_roster[e]) continue;
            // Specialties of this entity
            std::set<int> specs;
            for (int p = 0; p < provider_count; ++p) {
                if (provider_entity[p] != e) continue;
                specs.insert(provider_specialty[p]);
            }
            for (int s : specs) {
                const double* dist = &entity_member_dist[e * member_count];
                for (int m = 0; m < member_count; ++m) {
                    int idx = m1n_index(m, s);
                    if (dist[m] < m1n[idx]) m1n[idx] = dist[m];
                }
            }
        }
    }

    // Recompute cell_distance for one cell (mean over members of m1n[m][S]).
    void recompute_cell_distance(int c) {
        if (!cell_has_members(c)) return;
        const int from = county_start[cell_county[c]];
        const int to = county_start[cell_county[c] + 1];
        const int specialty = cell_specialty[c];
        if (specialty < 0) {
            cell_distance[c] = max_distance;  // no provider of this specialty can exist
            return;
        }
        double sum = 0.0;
        for (int i = from; i < to; ++i) {
            const int m = members_of_county[i];
            sum += m1n[m1n_index(m, specialty)];
        }
        cell_distance[c] = sum / double(to - from);
    }

    // Recompute cell_distance for every scored cell.
    void recompute_all_cell_distances() {
        for (int c = 0; c < cell_count; ++c) recompute_cell_distance(c);
    }

    void recompute_distance_state() {
        recompute_m1n();
        recompute_all_cell_distances();
    }

    double raw_distance() const {
        if (scored_cell_count == 0) return max_distance;
        double sum = 0.0;
        for (int c = 0; c < cell_count; ++c) {
            if (cell_has_members(c)) sum += cell_distance[c];
        }
        return sum / double(scored_cell_count);
    }

    double normalize_distance(double raw) const {
        if (max_norm <= min_norm) return 50.0;
        double v = (max_norm - raw) / (max_norm - min_norm) * 100.0;
        if (v < 0.0) v = 0.0;
        else if (v > 100.0) v = 100.0;
        return v;
    }

    double score_distance() const {
        return normalize_distance(raw_distance());
    }

    // Total raw distance if `extra` were added to the roster (no state change).
    double raw_distance_with(int extra) const {
        if (scored_cell_count == 0) return max_distance;
        double sum = 0.0;
        for (int c = 0; c < cell_count; ++c) {
            if (!cell_has_members(c)) continue;
            const int specialty = cell_specialty[c];
            if (specialty < 0) {
                sum += max_distance;  // no providers possible — candidate cannot help
                continue;
            }
            if (eligible[extra][c]) {
                const double* dist = &entity_member_dist[extra * member_count];
                const int from = county_start[cell_county[c]];
                const int to = county_start[cell_county[c] + 1];
                double cell_sum = 0.0;
                for (int i = from; i < to; ++i) {
                    const int m = members_of_county[i];
                    double current = m1n[m1n_index(m, specialty)];
                    if (dist[m] < current) current = dist[m];
                    cell_sum += current;
                }
                sum += cell_sum / double(to - from);
            } else {
                sum += cell_distance[c];
            }
        }
        return sum / double(scored_cell_count);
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
                     const double* cell_radius_rad,
                     int metric_count,
                     const double* entity_metric_sums,
                     const double* metric_min, const double* metric_max) {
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

    // Find max specialty and county indices to allocate vectors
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
    if (max_specialty < 0) max_specialty = 0;

    e->entity_count = max_entity + 1;
    e->entity_provider_count.assign(e->entity_count, 0);
    e->specialty_count = max_specialty + 1;

    // Members per county (members_of_county is laid out sorted by county)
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

    // Coverage bitsets
    e->words_per_cell = EngineImpl::num_words(member_count);
    e->entity_cell_mask.assign(e->entity_count,
                               std::vector<std::vector<uint64_t>>(cell_count));
    std::vector<std::vector<int>> providers_of_entity(e->entity_count);
    // Providers bucketed by (entity, specialty). A cell is a (county, specialty)
    // pair, so its coverage mask may be built ONLY from providers of that cell's
    // specialty. Gating on "the entity has at least one provider of this
    // specialty" and then testing every provider of the entity inflates
    // adequacy: the entity's other-specialty rows get counted as access for
    // this specialty. Bucketing fixes that and skips their haversine work.
    std::vector<std::vector<int>> providers_of_entity_spec(
        size_t(e->entity_count) * e->specialty_count);
    for (int p = 0; p < provider_count; ++p) {
        const int ent = e->provider_entity[p];
        const int spec = e->provider_specialty[p];
        providers_of_entity[ent].push_back(p);
        if (spec >= 0 && spec < e->specialty_count) {
            providers_of_entity_spec[size_t(ent) * e->specialty_count + spec].push_back(p);
        }
    }

    for (int ent = 0; ent < e->entity_count; ++ent) {
        e->entity_provider_count[ent] = int(providers_of_entity[ent].size());
        for (int c = 0; c < cell_count; ++c) {
            const int spec = e->cell_specialty[c];
            const std::vector<int>* prov = nullptr;
            if (spec >= 0 && spec < e->specialty_count) {
                prov = &providers_of_entity_spec[size_t(ent) * e->specialty_count + spec];
            }
            if (prov == nullptr || prov->empty()) {
                e->entity_cell_mask[ent][c].assign(e->words_per_cell, 0ULL);
                continue;
            }
            std::vector<uint64_t> mask(e->words_per_cell, 0ULL);
            const int from = e->county_start[e->cell_county[c]];
            const int to = e->county_start[e->cell_county[c] + 1];
            for (int p : *prov) {
                const double plat = e->provider_lat[p];
                const double plon = e->provider_lon[p];
                const double radius = e->cell_radius_rad[c];
                for (int i = from; i < to; ++i) {
                    const int m = e->members_of_county[i];
                    const double d = e->haversine_rad(e->member_lat[m], e->member_lon[m], plat, plon);
                    if (d <= radius) {
                        mask[m / 64] |= (1ULL << (m % 64));
                    }
                }
            }
            e->entity_cell_mask[ent][c] = mask;
        }
    }

    // ── distance objective precompute ──
    // Per-entity × member min-distance (miles): min over providers of entity.
    e->entity_member_dist.assign(e->entity_count * e->member_count, 0.0);
    e->max_distance = 0.0;
    for (int p = 0; p < provider_count; ++p) {
        // dataset-wide worst-case distance (max over member×provider pairs)
        for (int m = 0; m < member_count; ++m) {
            const double d = e->haversine_rad(e->member_lat[m], e->member_lon[m],
                                              e->provider_lat[p], e->provider_lon[p]) * EARTH_RADIUS_MI;
            if (d > e->max_distance) e->max_distance = d;
        }
    }
    for (int ent = 0; ent < e->entity_count; ++ent) {
        double* dist = &e->entity_member_dist[ent * e->member_count];
        // start from the worst case
        for (int m = 0; m < e->member_count; ++m) dist[m] = e->max_distance;
        for (int p : providers_of_entity[ent]) {
            const double plat = e->provider_lat[p];
            const double plon = e->provider_lon[p];
            for (int m = 0; m < e->member_count; ++m) {
                const double d = e->haversine_rad(e->member_lat[m], e->member_lon[m], plat, plon) * EARTH_RADIUS_MI;
                if (d < dist[m]) dist[m] = d;
            }
        }
    }
    // Eligibility: entity has >= 1 provider with cell's specialty
    e->eligible.assign(e->entity_count, std::vector<uint8_t>(e->cell_count, 0));
    for (int ent = 0; ent < e->entity_count; ++ent) {
        std::set<int> ent_specs;
        for (int p : providers_of_entity[ent]) ent_specs.insert(e->provider_specialty[p]);
        for (int c = 0; c < cell_count; ++c) {
            const int specialty = e->cell_specialty[c];
            if (specialty < 0) continue;
            if (ent_specs.find(specialty) != ent_specs.end()) e->eligible[ent][c] = 1;
        }
    }
    // Scored cells (>= 1 member)
    e->scored_cell_count = 0;
    for (int c = 0; c < cell_count; ++c) {
        if (e->members_in_county(c) > 0) e->scored_cell_count++;
    }
    // max_distance floor: if the dataset has no providers at all, use a sane
    // placeholder so zero-roster scores are well-defined.
    if (e->max_distance <= 0.0) e->max_distance = 1.0;

    // Singleton-roster raw distance per entity → normalize
    double singleton_min = std::numeric_limits<double>::max();
    double singleton_max = 0.0;
    for (int ent = 0; ent < e->entity_count; ++ent) {
        double sum = 0.0;
        int n = 0;
        for (int c = 0; c < cell_count; ++c) {
            if (!e->cell_has_members(c)) continue;
            const int specialty = e->cell_specialty[c];
            double d;
            if (specialty >= 0 && e->eligible[ent][c]) {
                const int from = e->county_start[e->cell_county[c]];
                const int to = e->county_start[e->cell_county[c] + 1];
                double cell_sum = 0.0;
                for (int i = from; i < to; ++i) {
                    const int m = e->members_of_county[i];
                    cell_sum += e->entity_member_dist[ent * e->member_count + m];
                }
                d = cell_sum / double(to - from);
            } else {
                d = e->max_distance;
            }
            sum += d;
            n++;
        }
        double raw = (n > 0) ? (sum / double(n)) : e->max_distance;
        singleton_min = std::min(singleton_min, raw);
        singleton_max = std::max(singleton_max, raw);
    }
    e->min_norm = (singleton_min == std::numeric_limits<double>::max()) ? 0.0 : singleton_min;
    e->max_norm = (singleton_max <= 0.0) ? 1.0 : singleton_max;
    if (e->max_norm <= e->min_norm) {
        e->min_norm = 0.0;
        e->max_norm = 1.0;
    }

    e->in_roster.assign(e->entity_count, false);
    e->aside.assign(e->entity_count, false);

    // Weighted-objective state
    e->metric_count = (metric_count > 0 && entity_metric_sums && metric_min && metric_max)
                      ? metric_count : 0;
    if (e->metric_count > 0) {
        e->entity_metric_sums.assign(entity_metric_sums,
                                    entity_metric_sums + e->entity_count * e->metric_count);
        e->metric_min.assign(metric_min, metric_min + e->metric_count);
        e->metric_max.assign(metric_max, metric_max + e->metric_count);
    }
    e->roster_metric_sums.assign(e->metric_count, 0.0);
    e->objective_weights.assign(e->metric_count, 0.0);
    e->roster_provider_count = 0;
    e->distance_weight = 0.0;

    // Distance state init (empty roster → all INF)
    e->m1n.assign(e->member_count * e->specialty_count, e->max_distance);
    e->cell_distance.assign(e->cell_count, e->max_distance);
    e->recompute_distance_state();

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

int engine_is_in_roster(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return 0;
    return p->in_roster[entity_idx] ? 1 : 0;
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

double engine_score_distance(Engine* e) {
    auto* p = (EngineImpl*)e;
    return p->score_distance();
}

double engine_score_distance_candidate(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return engine_score_distance(e);
    if (p->aside[entity_idx]) return engine_score_distance(e);
    if (p->in_roster[entity_idx]) return engine_score_distance(e);  // same as current
    const double raw = p->raw_distance_with(entity_idx);
    return p->normalize_distance(raw);
}

void engine_add(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return;
    if (p->aside[entity_idx]) return;
    if (p->in_roster[entity_idx]) return;  // already in roster — no-op
    p->in_roster[entity_idx] = true;
    p->roster_add_metric(entity_idx);

    // Incremental distance update
    std::set<int> specs;
    for (int i = 0; i < p->provider_count; ++i) {
        if (p->provider_entity[i] == entity_idx) specs.insert(p->provider_specialty[i]);
    }
    const double* dist = &p->entity_member_dist[entity_idx * p->member_count];
    for (int s : specs) {
        for (int m = 0; m < p->member_count; ++m) {
            int idx = p->m1n_index(m, s);
            if (dist[m] < p->m1n[idx]) p->m1n[idx] = dist[m];
        }
    }
    // Recompute cell distance for eligible cells
    for (int c = 0; c < p->cell_count; ++c) {
        if (p->eligible[entity_idx][c]) p->recompute_cell_distance(c);
    }
}

void engine_remove(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return;
    if (!p->in_roster[entity_idx]) return;
    p->in_roster[entity_idx] = false;
    p->roster_remove_metric(entity_idx);
    p->recompute_distance_state();
}

void engine_clear_roster(Engine* e) {
    auto* p = (EngineImpl*)e;
    std::fill(p->in_roster.begin(), p->in_roster.end(), false);
    p->roster_reset_metric();
    p->recompute_distance_state();
}

void engine_set_objective(Engine* e, const double* weights, double distance_weight) {
    auto* p = (EngineImpl*)e;
    if (weights && p->metric_count > 0) {
        for (int c = 0; c < p->metric_count; ++c) p->objective_weights[c] = weights[c];
    }
    p->distance_weight = distance_weight;
}

double engine_score_weighted(Engine* e) {
    auto* p = (EngineImpl*)e;
    return p->score_weighted_impl(-1);
}

double engine_score_weighted_candidate(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return engine_score_weighted(e);
    return p->score_weighted_impl(entity_idx);
}

void engine_set_aside(Engine* e, int entity_idx, int aside) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return;
    const bool was_aside = p->aside[entity_idx];
    p->aside[entity_idx] = (aside != 0);
    if (p->aside[entity_idx] && p->in_roster[entity_idx]) {
        p->in_roster[entity_idx] = false;
        p->roster_remove_metric(entity_idx);
        p->recompute_distance_state();
    } else if (!p->aside[entity_idx] && was_aside) {
        // Restored — the entity is back in the candidate pool but NOT in the
        // roster (caller adds it explicitly); nothing to recompute for
        // distance state since the roster set is unchanged.
    }
}

}  // extern "C"
