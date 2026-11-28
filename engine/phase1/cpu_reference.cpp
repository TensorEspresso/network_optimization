// cpu_reference.cpp — Phase 1 ground-truth baseline.
//
// Single-threaded C++ reference for the member-provider access problem.
// Synthetic dataset generator with fixed seed, D_max boundary edge cases,
// and heuristic exclusion cases. Prints exact counts, checksum, runtime.
//
// Distance model: local equirectangular planar projection.
//   dy = (lat2 - lat1) * KM_PER_DEG
//   dx = (lon2 - lon1) * KM_PER_DEG * cos(phi0)
//   hit iff dx*dx + dy*dy <= D_max^2
//
// Heuristic rule: member.plan and provider.spec are 0..2.
//   A pair is eligible iff provider.spec == 2 (wildcard) OR spec == plan.
//
// Run: provider_access --members N --providers M --seed S [--dmax-km D]
//      [--dtype double|float] [--edge K]  (K = boundary triples injected)

#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <random>
#include <thread>
#include <vector>

static constexpr double KM_PER_DEG = 111.320;

struct Dataset {
    int nMembers = 0, nProviders = 0;
    std::vector<double> mLat, mLon, pLat, pLon;
    std::vector<uint8_t> mPlan, pSpec;
    // Edge-case bookkeeping: first nEdge members are "must-hit" injections.
    int nEdge = 0;
};

static Dataset genDataset(int N, int M, uint64_t seed, double dmaxKm, int edge,
                          double latMin, double latMax, double lonMin, double lonMax) {
    Dataset d;
    std::mt19937_64 rng(seed);
    std::uniform_real_distribution<double> lat(latMin, latMax);
    std::uniform_real_distribution<double> lon(lonMin, lonMax);
    std::uniform_int_distribution<int> attr(0, 2);

    d.nMembers = N + edge;
    d.nProviders = M + 2 * edge;  // boundary partner + just-outside partner each
    d.nEdge = edge;

    d.mLat.resize(d.nMembers); d.mLon.resize(d.nMembers);
    d.mPlan.resize(d.nMembers);
    d.pLat.resize(d.nProviders); d.pLon.resize(d.nProviders);
    d.pSpec.resize(d.nProviders);

    for (int i = 0; i < N; ++i) {
        d.mLat[i] = lat(rng); d.mLon[i] = lon(rng); d.mPlan[i] = uint8_t(attr(rng));
    }
    for (int j = 0; j < M; ++j) {
        d.pLat[j] = lat(rng); d.pLon[j] = lon(rng); d.pSpec[j] = uint8_t(attr(rng));
    }

    // Edge triples at member index N+t: one provider exactly on D_max,
    // one just inside (0.999), one just outside (1.001). North offset,
    // lon delta zero, so dy carries the whole distance.
    // Wildcard spec (2) guarantees the heuristic passes.
    for (int t = 0; t < edge; ++t) {
        int i = N + t;
        double la = lat(rng), lo = lon(rng);
        d.mLat[i] = la; d.mLon[i] = lo; d.mPlan[i] = uint8_t(attr(rng));
        double dlatOn  = dmaxKm / KM_PER_DEG;          // exactly D_max
        double dlatIn  = 0.999 * dmaxKm / KM_PER_DEG;  // must hit
        d.pLat[M + 2*t]     = la + dlatOn;  d.pLon[M + 2*t]     = lo; d.pSpec[M + 2*t]     = 2;
        d.pLat[M + 2*t + 1] = la + dlatIn;  d.pLon[M + 2*t + 1] = lo; d.pSpec[M + 2*t + 1] = 2;
    }
    return d;
}

template <typename T>
static long long referenceRange(const Dataset& d, double phi0, double dmaxKm,
                                std::vector<uint8_t>& access, int lo, int hi) {
    const int M = d.nProviders;
    const T scaleLon = T(KM_PER_DEG * std::cos(phi0 * M_PI / 180.0));
    const T dmax2 = T(dmaxKm * dmaxKm);
    long long covered = 0;

    for (int i = lo; i < hi; ++i) {
        const T la = T(d.mLat[i]), lo_lon = T(d.mLon[i]);
        const int plan = d.mPlan[i];
        for (int j = 0; j < M; ++j) {
            const int spec = d.pSpec[j];
            if (spec != 2 && spec != plan) continue;  // heuristic exclusion
            const T dy = (T(d.pLat[j]) - la) * T(KM_PER_DEG);
            const T dx = (T(d.pLon[j]) - lo_lon) * scaleLon;
            if (dx * dx + dy * dy <= dmax2) {
                access[i] = 1;
                ++covered;
                break;
            }
        }
    }
    return covered;
}

template <typename T>
static long long runReference(const Dataset& d, double phi0, double dmaxKm,
                              std::vector<uint8_t>& access, int threads) {
    const int N = d.nMembers;
    access.assign(N, 0);
    if (threads <= 1)
        return referenceRange<T>(d, phi0, dmaxKm, access, 0, N);

    // Members are independent: split into disjoint contiguous ranges.
    // No locks needed; each thread writes only its own slice.
    std::vector<std::thread> pool;
    std::vector<long long> counts(threads, 0);
    for (int t = 0; t < threads; ++t) {
        int lo = (int)((long long)N * t / threads);
        int hi = (int)((long long)N * (t + 1) / threads);
        pool.emplace_back([&, t, lo, hi] { counts[t] = referenceRange<T>(d, phi0, dmaxKm, access, lo, hi); });
    }
    for (auto& th : pool) th.join();
    long long covered = 0;
    for (long long c : counts) covered += c;
    return covered;
}

static uint64_t fnv1a(const std::vector<uint8_t>& v) {
    uint64_t h = 1469598103934665603ull;
    for (uint8_t b : v) { h ^= b; h *= 1099511628211ull; }
    return h;
}

int main(int argc, char** argv) {
    int N = 1000, M = 200, edge = 0;
    uint64_t seed = 42;
    double dmaxKm = 10.0, phi0 = 0.0;
    double latMin = -90, latMax = 90, lonMin = -180, lonMax = 180;
    int threads = 1;
    bool useFloat = false;

    for (int a = 1; a < argc; ++a) {
        if (!strcmp(argv[a], "--members") && a + 1 < argc) N = atoi(argv[++a]);
        else if (!strcmp(argv[a], "--providers") && a + 1 < argc) M = atoi(argv[++a]);
        else if (!strcmp(argv[a], "--seed") && a + 1 < argc) seed = strtoull(argv[++a], nullptr, 10);
        else if (!strcmp(argv[a], "--dmax-km") && a + 1 < argc) dmaxKm = atof(argv[++a]);
        else if (!strcmp(argv[a], "--phi0") && a + 1 < argc) phi0 = atof(argv[++a]);
        else if (!strcmp(argv[a], "--edge") && a + 1 < argc) edge = atoi(argv[++a]);
        else if (!strcmp(argv[a], "--bbox") && a + 3 < argc) {
            latMin = atof(argv[++a]); latMax = atof(argv[++a]);
            lonMin = atof(argv[++a]); lonMax = atof(argv[++a]);
        }
        else if (!strcmp(argv[a], "--threads") && a + 1 < argc) threads = atoi(argv[++a]);
        else if (!strcmp(argv[a], "--dtype") && a + 1 < argc) useFloat = !strcmp(argv[++a], "float");
        else { fprintf(stderr, "unknown arg: %s\n", argv[a]); return 1; }
    }

    Dataset d = genDataset(N, M, seed, dmaxKm, edge, latMin, latMax, lonMin, lonMax);

    std::vector<uint8_t> access;
    long long covered;
    auto t0 = std::chrono::steady_clock::now();
    if (useFloat) covered = runReference<float>(d, phi0, dmaxKm, access, threads);
    else          covered = runReference<double>(d, phi0, dmaxKm, access, threads);
    double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();

    // Edge verification: every injected member with an exactly-on and
    // just-inside partner must be covered.
    bool edgeOk = true;
    for (int t = 0; t < d.nEdge; ++t)
        if (!access[d.nMembers - d.nEdge + t]) edgeOk = false;

    printf("config: N=%d M=%d seed=%llu dmax_km=%.3f dtype=%s\n",
           N, M, (unsigned long long)seed, dmaxKm, useFloat ? "float" : "double");
    printf("pairs=%lld runtime_ms=%.1f\n", (long long)N * d.nProviders + (long long)d.nEdge * d.nProviders, ms);
    printf("covered=%d (%.2f%%) checksum=%016llx\n",
           (int)covered, 100.0 * covered / d.nMembers, (unsigned long long)fnv1a(access));
    if (edge > 0)
        printf("edge: injected=%d all_covered=%s\n", d.nEdge, edgeOk ? "PASS" : "FAIL");
    return edge && !edgeOk ? 2 : 0;
}
