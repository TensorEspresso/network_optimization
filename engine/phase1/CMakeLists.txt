# Phase 1: CPU reference (ground truth). GPU targets added in Phase 3.
cmake_minimum_required(VERSION 3.20)
project(provider_access LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

add_executable(provider_access cpu_reference.cpp)
target_compile_options(provider_access PRIVATE -O2)
find_package(Threads REQUIRED)
target_link_libraries(provider_access PRIVATE Threads::Threads)
