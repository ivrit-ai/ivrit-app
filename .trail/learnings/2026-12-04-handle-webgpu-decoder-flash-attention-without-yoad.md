---
title: Handle WebGPU decoder flash attention without subgroups
author: Yoad
date: 2026-12-04
branch: fix/webgpu-no-subgroups-decoder-attn
id: l-a4cceaba
scope: repo
status: active
src: agent
touches:
  - shell/android/app/src/main/cpp/patches/ggml-webgpu-phones.patch
  - web/turbo/turbo.mjs
  - web/turbo/turbo.wasm
---

## Decided
- Add a non-subgroup decoder flash attention WGSL shader (`flash_attn_vec_mobile.wgsl`) under `GGML_WEBGPU_MOBILE` when `!capabilities.supports_subgroups`, handling both masked decoder self-attention and small-query decoder cross-attention (head size 64, f32 Q, f16 K/V, optional contiguous f16 mask).
- Keep the existing subgroup-based `flash_attn_vec` / `flash_attn_tile` paths untouched when `supports_subgroups` is true (Chrome/Edge).

## Tried and ruled out
- Increasing `GGML_WEBGPU_SUBMIT_BATCH` (64 or 256) on Safari/WebKit without fixing decoder attention: had no effect because ggml still split the graph around every CPU-fallback attention op.

## Watch out
- Safari/WebKit on macOS exposes WebGPU `shader-f16` and JSPI, but not `subgroups`. Without a non-subgroup decoder flash-attention path, `ggml-webgpu` returns `supports_op = false` for decoder self- and cross-attention, silently falling back to single-threaded WASM CPU (~9x more queue syncs, ~24x more `mapAsync` readbacks, plus WebKit's ~0.31 ms/call synchronous `getMappedRange()` overhead).
- In WGSL, `active` is a reserved word and `vec4<f32>(f16, ...)` is invalid (must construct `vec4<f16>` first, then cast to `vec4<f32>`).

In the code: `shell/android/app/src/main/cpp/patches/ggml-webgpu-phones.patch` (`ggml_webgpu_flash_attn_vec_mobile_ok`, `get_flash_attn_vec_mobile_pipeline`, `flash_attn_vec_mobile.wgsl`), `web/turbo/turbo.mjs`, `web/turbo/turbo.wasm`.
