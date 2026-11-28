# AGENTS.md — Coding Agent Rules (GPU track)

> Scoped to `gpu/` and `engine/phase1/` (all GPU-track work). The app's rules live in the root `AGENTS.md`.

This file pins the build and test rules for the Distributed GPU-Accelerated Healthcare Provider Access Engine. Read this file before you change or compile any code.

## Build Rules

1. Compile every `.cu` file with `-arch=sm_89` (NVIDIA RTX 4080 Super, Ada Lovelace).
2. DO NOT target any other architecture. DO NOT compile or run CUDA code on the Office RTX 5090. The 5090 hosts model inference only.
3. Build and run all GPU code natively on Windows on the Basement PC (RTX 4080 Super) over SSH. DO NOT set up WSL2 for this project.
4. Use the native Windows toolchain: CUDA Toolkit 12.8+ for Windows, Visual Studio 2022 Build Tools with the "Desktop development with C++" workload as the nvcc host compiler, and CMake + Ninja for all builds. The existing NVIDIA display driver is sufficient. DO NOT install WSL2 drivers or toolchains.
5. Keep every build behind CMake so the same targets work from PowerShell and any future shell. DO NOT write raw shell-specific build scripts.
6. Run `ncu` (Nsight Compute) from an elevated (Administrator) PowerShell so GPU performance counters are available. `nsys` (Nsight Systems) does not require elevation.
7. Wrap every CUDA API call and kernel launch with error checks (`cudaGetLastError`, `cudaDeviceSynchronize`).

## Test Harness Rules

1. Keep the single-threaded C++ reference implementation as the ground truth. Every GPU result must match it.
2. Output parity rule: the three implementations (CPU C++, PyTorch, custom CUDA) must produce identical `member_has_access[]` results on every shared test dataset. Any change to one implementation must keep parity with the other two.
3. Benchmark fairness: follow Section 6 (Comparison Methodology) of PROJECT_PLAN.md. Same machine, same dataset files, same seeds, float32, 1 warm-up run, median of 5 runs, pinned torch/CUDA versions.
4. Allow a floating-point mismatch only with a documented tolerance. State the tolerance in the test output.
5. Test these edge cases in every run:
   - Points exactly on the D_max boundary.
   - Points filtered out by heuristic rules.
   - Small, medium, and large synthetic datasets (from 1K×200 up to 1M×50K).
6. Log exact reference counts and wall-clock runtime for every implementation (CPU, PyTorch, CUDA).
7. Report H2D/D2H transfer time and kernel time separately in every benchmark. Log peak VRAM for both GPU implementations.

## Data Layout Rules

1. Use Structure of Arrays (SoA) in the C++ and CUDA implementations. DO NOT use Array of Structures (AoS).
2. Exception: the PyTorch baseline intentionally uses a row-major `[N, 2]` tensor. This is the deliberate AoS-vs-SoA contrast for the comparison report. DO NOT "optimize" it into separate arrays.
3. Initialize `member_has_access[]` to 0 before every run.

## Verification Checklist (before you mark work as done)

- [ ] `nvcc` build uses `-arch=sm_89` and runs on the 4080 Super (native Windows, via CMake).
- [ ] CPU, PyTorch, and CUDA outputs match on all test sizes.
- [ ] Float vs. double precision delta is measured and reported.
- [ ] Benchmark table includes CPU time, PyTorch wall time, CUDA kernel time, CUDA transfer time, and peak VRAM.
