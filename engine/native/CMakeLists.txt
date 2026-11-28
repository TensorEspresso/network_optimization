cmake_minimum_required(VERSION 3.13)
project(network_optimizer_native LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

add_library(engine SHARED engine.cpp)
target_include_directories(engine PUBLIC .)

if(NOT MSVC)
    target_compile_options(engine PRIVATE -O3 -Wall -Wextra)
endif()

set_target_properties(engine PROPERTIES OUTPUT_NAME "engine")
