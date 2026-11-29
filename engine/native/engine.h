// Native scoring engine — C ABI.
//
// Design: one-time precomputation of per-entity, per-(county, specialty) cell
// coverage bitsets (coverage) plus a per-entity × member min-distance matrix
// (distance). Scoring = OR of in-roster entity bitsets per cell + popcount
// (coverage) or OR/running-min + mean (distance).
// Candidate scoring = same with candidate OR'd / min'd in.
// Set-aside entities are skipped.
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
//   cell_specialty:         [cell_count] ints (specialty index; -1 = unknown)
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

int engine_is_in_roster(Engine* e, int entity_idx);
int engine_is_aside(Engine* e, int entity_idx);

// Mean coverage % across all cells (0–100).
double engine_score(Engine* e);

// Score if `entity_idx` were added (ignores set-aside and already-in-roster:
// returns current score).
double engine_score_candidate(Engine* e, int entity_idx);

// County-scoped mean-distance objective (0–100, higher = closer/better).
// Per cell (state, county, specialty): mean over county members of the min
// haversine distance to any roster provider of the cell's specialty.
// Scalar raw = mean over cells with members of per-cell means.
// Normalized across all singleton rosters (computed once at build), inverted:
// lower raw distance → higher score.
double engine_score_distance(Engine* e);

// Distance score if `entity_idx` were added (ignores set-aside and
// already-in-roster: returns current distance score).
double engine_score_distance_candidate(Engine* e, int entity_idx);

void engine_add(Engine* e, int entity_idx);
void engine_remove(Engine* e, int entity_idx);
void engine_clear_roster(Engine* e);
void engine_set_aside(Engine* e, int entity_idx, int aside);

#ifdef __cplusplus
}
#endif
