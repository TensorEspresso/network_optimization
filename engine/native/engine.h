// Native scoring engine — C ABI.
//
// Design: one-time precomputation of per-entity, per-(county, specialty) cell
// coverage bitsets. Scoring = OR of in-network entity bitsets per cell + popcount.
// Candidate scoring = same with candidate OR'd in. Set-aside entities are skipped.
//
// Distances: haversine, Earth radius 3958.8 mi (matches the Python reference).

#pragma once

#ifdef __cplusplus
extern "C" {
#endif

typedef struct Engine Engine;

// Build an engine.
//   member_lat, member_lon: [member_count] doubles
//   member_county:          [member_count] ints (0..n_county-1)
//   provider_lat/lon:       [provider_count] doubles
//   provider_entity:        [provider_count] ints (0..entity_count-1)
//   provider_specialty:     [provider_count] ints (0..specialty_count-1)
//   cell_county:            [cell_count] ints (county index)
//   cell_specialty:         [cell_count] ints (specialty index)
//   cell_radius_rad:        [cell_count] doubles (radius in radians)
// Returns nullptr on error.
Engine* engine_build(int member_count, int provider_count, int cell_count,
                     const double* member_lat, const double* member_lon,
                     const int* member_county,
                     const double* provider_lat, const double* provider_lon,
                     const int* provider_entity, const int* provider_specialty,
                     const int* cell_county, const int* cell_specialty,
                     const double* cell_radius_rad);

void engine_free(Engine* e);

int engine_entity_count(Engine* e);
int engine_cell_count(Engine* e);

int engine_is_in_network(Engine* e, int entity_idx);
int engine_is_aside(Engine* e, int entity_idx);

// Mean coverage % across all cells (0–100).
double engine_score(Engine* e);

// Score if `entity_idx` were added (ignores set-aside and already-in-network:
// returns current score).
double engine_score_candidate(Engine* e, int entity_idx);

void engine_add(Engine* e, int entity_idx);
void engine_remove(Engine* e, int entity_idx);
void engine_clear_network(Engine* e);
void engine_set_aside(Engine* e, int entity_idx, int aside);

#ifdef __cplusplus
}
#endif
