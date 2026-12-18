// The Turbo model in this browser, on its GPU (WebGPU): web/turbo/worker.mjs, the
// chain the apps run, with stable-ts and speakers. "On device" uses it where the
// browser has WebGPU with f16 shaders and JSPI, and its GPU passed the programs'
// check against the CPU (once for each browser, GPU and bundle, kept here); the
// small model (local.js) elsewhere. Never on the CPU, where it is many times slower
// than speech. Not in the apps, which run Turbo themselves.

import { decode, where } from "./local.js";

export const ENGINE = "whisper-turbo-he-q8_0";
// As worker.mjs keeps them in the origin's private file system: the model and the speaker model.
const FILES = [
  { name: "turbo.bin", bytes: 874188075 },
  { name: "speakers.bin", bytes: 22626164 },
];
export const DOWNLOAD_MB = Math.round(FILES.reduce((sum, f) => sum + f.bytes, 0) / 1e6);
const OLD_CACHE = "turbo-web-q8_0-123a936e"; // where earlier Lab pages kept the model (worker.mjs)
const WORKER = "/turbo/worker.mjs";
const RATE = 16000;
const CHECKED = "turbo_web_check"; // {key, ok}
const MAX_ERROR = 0.02; // as the Lab's check
const BEAMS = 5; // as the server decodes

// The check failed, or the GPU went away: the small model instead.
export class Unavailable extends Error {}

const inShell = Boolean(self.Capacitor?.isNativePlatform?.());

let adapter = null;
let usable = null;

// Whether "on device" is Turbo here (until a check says otherwise).
export function available() {
  usable ??= (async () => {
    if (inShell || !navigator.gpu || !navigator.storage?.getDirectory) return false;
    if (typeof WebAssembly.Suspending !== "function" || typeof WebAssembly.promising !== "function") return false;
    // Turbo holds the model and the recording in the page's memory: not on small machines (Chrome says at most 8).
    if (navigator.deviceMemory && navigator.deviceMemory < 8) return false;
    adapter = await navigator.gpu.requestAdapter({ powerPreference: "high-performance" }).catch(() => null);
    if (!adapter?.features.has("shader-f16")) return false;
    return remembered((await checkKey()))?.ok !== false;
  })().catch(() => false);
  return usable;
}

// The check's verdict holds for this browser, this GPU and this bundle (its ETag).
async function checkKey() {
  const bundle = await fetch("/turbo/turbo.wasm", { method: "HEAD", cache: "no-cache" })
    .then((r) => r.headers.get("etag") || r.headers.get("last-modified") || "")
    .catch(() => "");
  const info = adapter?.info || {};
  return [navigator.userAgent, info.vendor, info.architecture, info.device, bundle].join("|");
}

function remembered(key) {
  try {
    const kept = JSON.parse(localStorage.getItem(CHECKED) || "null");
    return kept?.key === key ? kept : null;
  } catch {
    return null;
  }
}

function remember(key, ok) {
  try {
    localStorage.setItem(CHECKED, JSON.stringify({ key, ok }));
  } catch {}
  if (!ok) usable = Promise.resolve(false);
}

// Whether the models are here already (no download to ask about).
export async function downloaded() {
  try {
    if (await caches.has(OLD_CACHE)) return true;
    const dir = await navigator.storage.getDirectory();
    for (const f of FILES) {
      const file = await (await dir.getFileHandle(`${f.name}.${f.bytes}`)).getFile();
      if (file.size !== f.bytes) return false;
    }
    return true;
  } catch {
    return false;
  }
}

// One message to a fresh worker, and its answer; progress events on the way.
function ask(message, transfer, onProgress, signal) {
  const worker = new Worker(WORKER, { type: "module" });
  return new Promise((resolve, reject) => {
    signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
    worker.onerror = (e) => reject(new Error(e.message || "worker failed"));
    worker.onmessage = ({ data }) => {
      if (data.type === "progress") onProgress?.(data);
      else if (data.type === "error") reject(new Error(data.message));
      else resolve(data);
    };
    worker.postMessage(message, transfer);
  }).finally(() => worker.terminate());
}

// Each GPU program the model uses, at its sizes, against the CPU (about 20 s).
async function check(signal) {
  const key = await checkKey();
  const kept = remembered(key);
  if (kept) return kept.ok;
  const { results } = await ask({ type: "check" }, [], null, signal);
  const ok = results.length > 0 && results.every((r) => r.ms >= 0 && typeof r.error === "number" && r.error <= MAX_ERROR);
  remember(key, ok);
  return ok;
}

// The sound at 16 kHz, where the browser decoded it at its own rate.
function resampled(pcm, rate) {
  if (rate === RATE) return pcm;
  const out = new Float32Array(Math.floor((pcm.length * RATE) / rate));
  const step = rate / RATE;
  for (let i = 0; i < out.length; i++) {
    const at = i * step;
    const j = Math.floor(at);
    const k = Math.min(j + 1, pcm.length - 1);
    out[i] = pcm[j] + (pcm[k] - pcm[j]) * (at - j);
  }
  return out;
}

// One file at a time: each worker loads the model on the GPU.
let turn = Promise.resolve();

// {segments (with words and speakers), duration, engine, stages (download, load,
// transcribe: seconds; the Lab's speed test)}, as local.transcribe, with
// the stages of its onProgress: "checking" (the first time), "downloading" (the
// first time), "preparing", "transcribing", "speakers". Unavailable when the GPU
// fails its check or the run.
export function transcribe(file, options = {}) {
  const waiting = turn;
  options.onProgress?.({ stage: "queued", fraction: 0 });
  const mine = waiting.then(() => transcribeNow(file, options));
  turn = mine.catch(() => {});
  return mine;
}

const STAGES = { downloading: "downloading", loading: "preparing", transcribing: "transcribing", prints: "speakers", speakers: "speakers" };

async function transcribeNow(file, { onProgress = () => {}, signal } = {}) {
  onProgress({ stage: "decoding", fraction: 0 });
  const { pcm, sampleRate, duration } = await decode(file);
  if (signal?.aborted) throw new DOMException("aborted", "AbortError");
  onProgress({ stage: "checking", fraction: 0 });
  if (!(await check(signal))) throw new Unavailable("check");
  // 900 MB the browser should not clear to make room.
  await navigator.storage.persist?.().catch(() => false);
  const audio = resampled(pcm, sampleRate);
  try {
    const started = performance.now();
    const done = await ask({ type: "run", pcm: audio, gpu: true, beams: BEAMS }, [audio.buffer], ({ phase, fraction }) =>
      onProgress({ stage: STAGES[phase] || "preparing", fraction: fraction ?? 0 }), signal);
    const info = adapter?.info || {};
    const made = {
      ...where(),
      model: "ivrit-ai/whisper-large-v3-turbo-ggml",
      quantization: "q8_0",
      runtime: "whisper.cpp (WebAssembly)",
      processor: "gpu",
      gpu: [[info.vendor, info.architecture].filter(Boolean).join(" "), "WebGPU"].filter(Boolean).join(" · "),
      beams: BEAMS,
      speakers: done.segments.some((s) => s.speakers?.length),
      seconds: (performance.now() - started) / 1000,
    };
    return { segments: done.segments, duration, engine: ENGINE, stages: done.stages, made };
  } catch (err) {
    if (err?.name === "AbortError" || /download/.test(err?.message || "")) throw err;
    // The GPU failed it: the small model from now on, here.
    remember(await checkKey(), false);
    throw new Unavailable(err?.message || "failed");
  }
}
