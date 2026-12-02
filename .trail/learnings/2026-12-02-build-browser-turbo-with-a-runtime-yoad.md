---
title: Build browser Turbo with a runtime that reads model blobs efficiently
author: Yoad
date: 2026-12-02
branch: fix/m5-webgpu-safe-shared
id: l-c948ae2c
scope: repo
status: active
src: agent
touches:
  - scripts/build-web-turbo.sh
  - shell/android/app/src/main/cpp/patches/ggml-webgpu-phones.patch
  - shell/native/wasm/CMakeLists.txt
  - shell/native/wasm/patches/emdawnwebgpu-string.patch
  - web/turbo/turbo.mjs
  - web/turbo/turbo.wasm
---

## Decided
- Use Emscripten 7.0.1 for the browser Turbo WASM build and add the missing `<string>` include to the pinned Dawn port at build time.
## Tried and ruled out
- Emscripten 4.0.17, 5.0.6 and 5.0.7 rebuilt and passed the small encoder check but stalled on the 874 MB model even with GPU disabled. Their WASM runtime issued hundreds of thousands of approximately 2 KB synchronous WORKERFS Blob reads. Increasing `std::ifstream` buffering and browser read-ahead did not restore the original load time.
- Emscripten 7.0.1 initially failed compiling pinned Dawn due to missing `<string>`. A one-line include in the port allowed the build and brought CPU-only load back to about one second; then full GPU transcription also passed.
## Watch out
- Do not infer a GPU shader regression from a model-loading stall; compare CPU-only loading before rejecting a kernel change.
In the code: `scripts/build-web-turbo.sh`, `shell/native/wasm/patches/emdawnwebgpu-string.patch`, `shell/native/wasm/CMakeLists.txt`, `web/turbo/worker.mjs`.
