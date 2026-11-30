# The Turbo model on the iPhone: whisper.cpp with the app's patches (the Android
# app's tree, src/main/cpp/whisper.cpp, scripts/fetch-whisper.sh) on Metal, and the
# shared transcript, stable-ts and speaker code (shell/native), whose recording.h is
# what the app calls. Built by scripts/build-ios-turbo.sh into IvritTurbo.xcframework.
cmake_minimum_required(VERSION 3.22)
project(ivritturbo_ios C CXX)

set(WHISPER_DIR ${CMAKE_CURRENT_SOURCE_DIR}/../../android/app/src/main/cpp/whisper.cpp)
if(NOT EXISTS ${WHISPER_DIR})
    message(FATAL_ERROR "whisper.cpp is missing: run scripts/fetch-whisper.sh whisper")
endif()

set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
set(WHISPER_BUILD_TESTS OFF CACHE BOOL "" FORCE)
set(WHISPER_BUILD_EXAMPLES OFF CACHE BOOL "" FORCE)
set(WHISPER_BUILD_SERVER OFF CACHE BOOL "" FORCE)
set(WHISPER_ALL_WARNINGS OFF CACHE BOOL "" FORCE)
set(GGML_NATIVE OFF CACHE BOOL "" FORCE)
set(GGML_OPENMP OFF CACHE BOOL "" FORCE)
# Metal, its programs in the library (compiled when the model first loads), and
# Accelerate for the CPU's part.
set(GGML_METAL ON CACHE BOOL "" FORCE)
set(GGML_METAL_EMBED_LIBRARY ON CACHE BOOL "" FORCE)
set(GGML_BLAS ON CACHE BOOL "" FORCE)
set(GGML_ACCELERATE ON CACHE BOOL "" FORCE)

add_subdirectory(${WHISPER_DIR} whisper)
add_subdirectory(${CMAKE_CURRENT_SOURCE_DIR}/../../native native)
