---
title: Write each WebGPU workgroup vector from one thread
author: Yoad
date: 2026-12-02
branch: fix/m5-webgpu-safe-shared
id: l-9eda48f0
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
- Use a single writer for each shared `vec4<f16>` in the custom matrix-multiply tile on Apple WebGPU. Different threads writing separate lanes of one vector can lose three lanes on Chrome/Metal, producing incorrect encoder output.
- Keep the old row-per-thread load for other vendors until measured on their GPUs: the one-writer approach changes memory access and parallelism and may affect speed there.
## Tried and ruled out
- Replacing only the q8 kernel: the short transcript remained incomplete and the GPU speaker check failed, because the f16 variant used the same unsafe partial-vector writes.
## Watch out
- A faster isolated kernel does not prove end-to-end transcription speed or accuracy; compare the whole run and a scored recording against the ggml fallback.
In the code: `shell/android/app/src/main/cpp/patches/ggml-webgpu-phones.patch` (mul_mat_mobile.wgsl SAFE_SHARED for q8/q4/f16; shader-lib vendor selection), `web/turbo/turbo.wasm`.
