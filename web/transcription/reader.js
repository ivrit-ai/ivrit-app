// A transcript, as a screen of its own: its audio, the text by speaker (a sentence
// plays from where it is), and what can be done with it - edit, copy, export, change
// how it reads, its statistics, share it with ivrit.ai, delete it.
//
// Editing is in place: each sentence (segment) is edited where it stands, a speaker's
// name or a passage's speaker through a sheet. Saved as transcribe.ivrit.ai saves it
// (transcript.js), so the two read each other's edits; an unsaved draft is kept on the
// device (editDraft:<id>, as transcribe.ivrit.ai keeps it) and offered back.
//
// Where a transcript comes from and goes back to is its source: the user's own files
// (FILES: Drive, or this device, through api.js), or a file shared with ivrit.ai
// (shared.js), which saves in versions and keeps its own draft. The screen is the same.

import * as api from "./api.js";
import * as shared from "./shared.js";
import { language, serverError, tr } from "./strings.js";
import { showScreen } from "./view.js";
import {
  RTL, clock, docxHtml, effective, emptyEdits, hasEdits, json, layout, normalizeEdits, plainText,
  speakerId, speakerLabel, speakerNumber, speakerOf, speakersIn, srt, statistics, vtt,
} from "./transcript.js";

const DISPLAY_KEY = "displaySettings";
const DEFAULT_DISPLAY = { textFormat: "continuous", timestampFormat: "none", diarizationDisplay: "enabled" };
const LANGUAGE_NAMES = { he: "עברית", en: "English", fr: "Français", es: "Español", de: "Deutsch", zh: "中文", yi: "ייִדיש" };

let host = null;
let hooks = null;
let doc = null; // {id, folder, entry, results, language, saved, audio, source}
let working = null; // the edits as they stand in edit mode
let mode = "new"; // new | original | compared
let editing = false;
// Choosing sentences to give to one speaker, while editing: their indices, and the
// last one tapped (Shift extends a run from it).
let picking = null; // {picked: Set, last}

// The user's own files. A source: how to read a transcript and its edits, save the
// edits (the edits as saved, and a note to show), keep a draft, and which of the
// file's own actions apply.
const FILES = {
  kind: "files",
  results: api.results,
  edits: api.edits,
  hasAudio: api.hasAudio,
  audioUrl: api.audioUrl,
  freshAudioUrl: null,
  async saveEdits(id, state, folder) {
    await api.saveEdits(id, state, folder);
    return { saved: state, note: "editsSaved" };
  },
  draftKey: (id) => `editDraft:${id}`,
  draftOf: (state) => state,
  fromDraft: (stored) => ({ edits: stored, note: null, accept: null }),
  address: (id, folder) => address(id, folder),
  canDelete: true,
  canShare: true,
};

export function init(hostApi, viewHooks) {
  host = hostApi;
  hooks = viewHooks;
  addEventListener("visibilitychange", () => document.visibilityState === "hidden" && keepDraft());
  addEventListener("pagehide", keepDraft);
  addEventListener("beforeunload", (e) => {
    if (dirty()) {
      e.preventDefault();
      e.returnValue = "";
    }
  });
}

// A transcript's address: #t/<id>, with ?f=<folder> when it is in one (and &t=<seconds>
// to open at the sentence then, as a search result does).
export function address(id, folder, at) {
  const query = new URLSearchParams();
  if (folder) query.set("f", folder);
  if (at != null) query.set("t", String(at));
  const rest = query.toString();
  return `#t/${encodeURIComponent(id)}${rest ? `?${rest}` : ""}`;
}

export const navigate = (id, folder, at) => (location.hash = address(id, folder, at));
export const busy = () => dirty();

export function relocalize() {
  if (doc) render();
}

function display() {
  try {
    return { ...DEFAULT_DISPLAY, ...JSON.parse(localStorage.getItem(DISPLAY_KEY) || "{}") };
  } catch {
    return { ...DEFAULT_DISPLAY };
  }
}

function setDisplay(change) {
  localStorage.setItem(DISPLAY_KEY, JSON.stringify({ ...display(), ...change }));
  render();
}

const dirty = () => editing && doc && JSON.stringify(working) !== JSON.stringify(doc.saved);

function keepDraft() {
  if (!doc) return;
  const key = doc.source.draftKey(doc.id);
  if (dirty()) localStorage.setItem(key, JSON.stringify(doc.source.draftOf(working)));
  else if (!editing) return;
  else localStorage.removeItem(key);
}

// ------------------------------------------------------------------ opening

export async function open(id, entry, folder = null, at = null, source = FILES) {
  // The same transcript again: as it was left (back to the list hides it, keeping it).
  const shown = document.getElementById("tr-reader");
  if (doc?.id === id && doc.folder === folder && doc.source.kind === source.kind && shown) {
    if (shown.closest("[hidden]")) showScreen(shown);
    return showAt(at);
  }
  const { el } = host;
  editing = false;
  mode = "new";
  doc = null;
  showScreen(el("div", { class: "tr-reader", id: "tr-reader" }, [backButton(), el("p", { class: "muted tr-loading", text: tr("loadingFile") })]));
  try {
    const [results, edits, audio] = await Promise.all([source.results(id, folder), source.edits(id, folder), source.hasAudio(id, folder)]);
    doc = {
      source,
      id,
      folder,
      entry: entry || { results_id: id, source_filename: results.source_filename, duration_seconds: results.duration_seconds, completed_at: results.completed_at, language: results.language, engine: results.engine },
      results: results.results || [],
      language: results.language || entry?.language || "he",
      // How it was made (madeSheet): with the transcript since December 2026; before, the engine alone.
      made: results.made || entry?.made || null,
      engine: results.engine || entry?.engine || null,
      saved: normalizeEdits(edits || emptyEdits()),
      audio,
    };
  } catch (err) {
    if (err.status === 404) host.toast(tr("gone"));
    else if (err.status !== 401) host.toast(serverError(err.data, "fileLoadError"));
    return leave();
  }
  render();
  showAt(at);
  offerDraft();
}

// The sentence at a moment (a search result's), brought into view and marked, with
// the audio there too.
function showAt(at) {
  if (at == null || !doc) return;
  const index = doc.results.findIndex((s) => Math.abs((s.start || 0) - at) < 0.05);
  const found = index >= 0 ? index : doc.results.findIndex((s) => s.start <= at && at <= s.end);
  const node = found >= 0 ? document.querySelector(`#tr-text .tr-seg[data-i="${found}"]`) : null;
  if (!node) return;
  document.querySelector("#tr-text .tr-seg.found")?.classList.remove("found");
  node.classList.add("found");
  node.scrollIntoView({ block: "center" });
  const audio = document.getElementById("tr-audio");
  if (audio) audio.currentTime = doc.results[found].start || 0;
}

async function offerDraft() {
  const key = doc.source.draftKey(doc.id);
  const raw = localStorage.getItem(key);
  if (!raw) return;
  let draft;
  try {
    draft = doc.source.fromDraft(JSON.parse(raw));
    draft.edits = normalizeEdits(draft.edits);
  } catch {
    return localStorage.removeItem(key);
  }
  if (JSON.stringify(draft.edits) === JSON.stringify(doc.saved)) return localStorage.removeItem(key);
  if (await host.ask(tr("restoreEditDraftConfirm"), { ok: tr("edit") })) {
    draft.accept?.();
    startEditing(draft.edits);
    if (draft.note) host.toast(tr(draft.note));
  } else localStorage.removeItem(key);
}

async function leave() {
  if (dirty() && !(await host.ask(tr("unsavedLeave"), { ok: tr("discardEdits"), danger: true }))) {
    // Stay: the hash already moved on; put it back.
    history.replaceState(null, "", doc.source.address(doc.id, doc.folder));
    return;
  }
  if (doc) localStorage.removeItem(doc.source.draftKey(doc.id));
  const folder = doc?.folder ?? null;
  editing = false;
  doc = null;
  hooks.back(folder);
}

function backButton() {
  const { el, icon } = host;
  return el("button", { class: "btn quiet small tr-back", type: "button", onclick: () => leave() }, [icon("back"), el("span", { text: tr("back") })]);
}

// ------------------------------------------------------------------ the screen

function render() {
  if (!doc) return;
  const { el } = host;
  const entry = doc.entry;
  const lang = doc.language;
  const meta = [
    entry.duration_seconds ? clock(entry.duration_seconds) : null,
    entry.completed_at ? new Date(entry.completed_at).toLocaleDateString(language() === "en" ? undefined : "he-IL", { day: "numeric", month: "long", year: "numeric" }) : null,
    LANGUAGE_NAMES[lang] || lang,
  ].filter(Boolean).join(" · ");
  const previous = document.getElementById("tr-audio");
  const audio = doc.audio
    ? previous || el("audio", { id: "tr-audio", controls: true, preload: "metadata", src: doc.source.audioUrl(doc.id, doc.folder) })
    : null;
  if (audio && !audio.dataset.wired) {
    audio.dataset.wired = "1";
    audio.addEventListener("timeupdate", follow);
    audio.addEventListener("error", () => renewAudio(audio));
  }
  const screen = el("div", { class: "tr-reader", id: "tr-reader" }, [
    backButton(),
    el("h2", { class: "title", dir: "auto", text: entry.source_filename || tr("untitled") }),
    el("p", { class: "lede" }, [
      document.createTextNode(meta),
      hasEdits(doc.saved) ? el("span", { class: "tag tr-edited", text: tr("edited") }) : null,
      doc.engine ? el("button", { class: "tag tr-edited tr-made-tag", type: "button", text: tr(doc.engine.startsWith("whisper-turbo") ? "madeOnDeviceTurbo" : "madeOnDevice"), onclick: madeSheet }) : null,
    ]),
    audio ? el("div", { class: "card tr-player" }, [audio]) : null,
    editing ? editBar() : toolbar(),
    !editing && hasEdits(doc.saved) ? modeSwitch() : null,
    el("article", { class: `card tr-text${editing ? " editing" : ""}`, id: "tr-text", dir: RTL(lang) ? "rtl" : "ltr", lang }, transcriptNodes()),
  ]);
  showScreen(screen);
}

// A link to the audio that has lapsed (a shared file's is signed for an hour): a fresh
// one, from where it was, once.
async function renewAudio(audio) {
  if (!doc?.source.freshAudioUrl || audio.dataset.renewed) return;
  audio.dataset.renewed = "1";
  const at = audio.currentTime;
  const url = await doc.source.freshAudioUrl(doc.id).catch(() => null);
  if (!url) return;
  audio.src = url;
  audio.currentTime = at;
  setTimeout(() => delete audio.dataset.renewed, 60_000);
}

function toolbar() {
  const { el, icon } = host;
  const act = (name, label, run, extra = {}) =>
    el("button", { class: "act", type: "button", title: label, "aria-label": label, onclick: run, ...extra }, [icon(name), el("span", { text: label })]);
  const code = doc.entry.shared_code;
  const share = !doc.source.canShare ? null
    : code ? act("share", tr("sharedCopyLink"), () => shared.copyLink(code))
    : doc.audio ? act("share", tr("share"), () => shared.shareSheet(doc.id, doc.folder, doc.entry, render))
    : null;
  return el("div", { class: "msg-actions tr-toolbar" }, [
    act("edit", tr("edit"), () => startEditing(doc.saved)),
    act("copy", tr("copy"), copyText),
    act("download", tr("export"), exportSheet),
    act("display", tr("display"), displaySheet),
    act("chart", tr("statistics"), statsSheet),
    act("info", tr("madeHow"), madeSheet),
    share,
    el("span", { class: "spacer" }),
    doc.source.canDelete ? el("button", { class: "act", type: "button", title: tr("delete"), "aria-label": tr("delete"), onclick: deleteIt }, [icon("trash")]) : null,
  ]);
}

function modeSwitch() {
  const { el } = host;
  const button = (value, label) => el("button", { type: "button", "aria-pressed": String(mode === value), text: label, onclick: () => {
    mode = value;
    render();
  } });
  return el("div", { class: "seg tr-modes", role: "group" }, [button("new", tr("viewEdited")), button("original", tr("viewOriginal")), button("compared", tr("viewCompared"))]);
}

// The text: by speaker (and by time range, if shown), each sentence its own span.
function transcriptNodes() {
  const { el } = host;
  const settings = display();
  const edits = editing ? working : doc.saved;
  // The original shows the speakers as transcribed; names still apply.
  const segments = mode === "new" || editing ? effective(doc.results, edits) : doc.results;
  const names = edits.speakerNames;
  const nodes = [];
  for (const block of layout(segments, settings)) {
    if (block.range) nodes.push(el("div", { class: "tr-range", dir: "ltr", text: `[${block.range}]` }));
    for (const turn of block.turns) {
      const parts = [];
      if (turn.speaker !== undefined) {
        const label = speakerLabel(turn.speaker, doc.language, names);
        const tone = turn.speaker ? `speaker-${((Math.max(1, speakerNumber(turn.speaker)) - 1) % 10) + 1}` : "";
        parts.push(editing
          ? el("button", { class: `tr-who ${tone}`, type: "button", text: label, onclick: () => speakerSheet(turn) })
          : el("span", { class: `tr-who ${tone}`, text: label }));
      }
      turn.indices.forEach((i, n) => {
        if (n) parts.push(settings.textFormat === "segments" ? el("br") : document.createTextNode(" "));
        parts.push(segmentNode(segments, i));
      });
      nodes.push(el("p", { class: "tr-turn" }, parts));
    }
  }
  nodes.push(el("p", { class: "tr-footer muted", text: tr("transcriptFooter") }));
  return nodes;
}

function segmentNode(segments, i) {
  const { el } = host;
  const s = segments[i];
  if (editing && picking) {
    const node = el("span", { class: `tr-seg pickable${picking.picked.has(i) ? " picked" : ""}`, "data-i": i, text: s.text.trim() });
    node.addEventListener("click", (e) => pick(i, e.shiftKey));
    return node;
  }
  if (editing) {
    const node = el("span", { class: "tr-seg", "data-i": i, contenteditable: "plaintext-only", spellcheck: "true", text: s.text.trim() });
    node.addEventListener("input", () => {
      const text = node.textContent.trim();
      if (text !== doc.results[i].text.trim()) working.edits[i] = text;
      else delete working.edits[i];
    });
    // Right-click, or a long press on a phone: whose sentence this is.
    node.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      assignSheet([i]);
    });
    let press;
    node.addEventListener("touchstart", () => (press = setTimeout(() => assignSheet([i]), 600)), { passive: true });
    node.addEventListener("touchend", () => clearTimeout(press));
    node.addEventListener("touchmove", () => clearTimeout(press), { passive: true });
    return node;
  }
  const node = el("span", { class: "tr-seg", "data-i": i, "data-start": s.start, "data-end": s.end });
  if (mode === "compared" && Object.prototype.hasOwnProperty.call(doc.saved.edits, i)) {
    node.classList.add("changed");
    drawDiff(node, doc.results[i].text.trim(), doc.saved.edits[i]);
  } else {
    node.textContent = s.text.trim();
  }
  node.addEventListener("click", () => {
    const audio = document.getElementById("tr-audio");
    if (!audio) return;
    audio.currentTime = s.start;
    audio.play().catch(() => {});
  });
  return node;
}

let diffLib = null;
async function drawDiff(node, before, after) {
  node.textContent = after;
  diffLib ??= loadScript("https://cdn.jsdelivr.net/npm/diff@5.1.0/dist/diff.min.js").then(() => window.Diff);
  const Diff = await diffLib.catch(() => null);
  if (!Diff) return;
  node.replaceChildren(...Diff.diffWords(before, after).map((part) =>
    part.added ? host.el("ins", { text: part.value }) : part.removed ? host.el("del", { text: part.value }) : document.createTextNode(part.value)));
}

// The sentence being heard, marked and kept in view.
function follow() {
  const audio = document.getElementById("tr-audio");
  const text = document.getElementById("tr-text");
  if (!audio || !text || editing) return;
  const t = audio.currentTime;
  const index = doc.results.findIndex((s) => s.start <= t && t <= s.end);
  const current = text.querySelector(".tr-seg.playing");
  const next = index >= 0 ? text.querySelector(`.tr-seg[data-i="${index}"]`) : null;
  if (current === next) return;
  current?.classList.remove("playing");
  if (!next) return;
  next.classList.add("playing");
  const box = next.getBoundingClientRect();
  if (box.top < 120 || box.bottom > innerHeight - 90) next.scrollIntoView({ block: "center", behavior: "smooth" });
}

// ------------------------------------------------------------------ actions

function footer() {
  return tr("transcriptFooter");
}

function baseName() {
  return (doc.entry.source_filename || "transcript").replace(/\.[^/.]+$/, "");
}

function current() {
  return effective(doc.results, doc.saved);
}

async function copyText() {
  try {
    await navigator.clipboard.writeText(plainText(current(), display(), doc.language, doc.saved.speakerNames, footer()));
    host.toast(tr("copySuccess"));
  } catch {
    host.toast(tr("copyError"));
  }
}

// A download in a browser; in the app, the phone saves it (host.saveFile).
async function save(blob, name) {
  if ((await host.saveFile(blob, name)) === "downloaded") host.toast(tr("filesDownloadSuccess"));
}

function loadScript(src) {
  return new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = src;
    s.onload = resolve;
    s.onerror = reject;
    document.head.append(s);
  });
}

let docxLib = null;
async function exportAs(format) {
  const segments = current();
  const settings = display();
  host.sheet.close();
  if (format === "docx") {
    docxLib ??= loadScript("https://cdn.jsdelivr.net/npm/html-docx-js@0.3.1/dist/html-docx.js").then(() => window.htmlDocx);
    const lib = await docxLib.catch(() => null);
    if (!lib) return host.toast(tr("docxLibMissing"));
    return save(lib.asBlob(docxHtml(segments, settings, doc.language, doc.saved.speakerNames, footer())), `${baseName()}.docx`);
  }
  if (format === "srt") return save(new Blob([srt(segments)], { type: "text/plain" }), `${baseName()}.srt`);
  if (format === "vtt") return save(new Blob([vtt(segments)], { type: "text/vtt" }), `${baseName()}.vtt`);
  if (format === "json") return save(new Blob([json(segments)], { type: "application/json" }), `${baseName()}.json`);
  if (format === "txt") return save(new Blob([plainText(segments, settings, doc.language, doc.saved.speakerNames, footer())], { type: "text/plain" }), `${baseName()}.txt`);
}

function exportSheet() {
  const { el, icon } = host;
  const row = (format, title, sub) => el("button", { class: "list-row tr-choice", type: "button", onclick: () => exportAs(format) }, [
    el("div", { class: "grow" }, [el("div", { text: title }), el("div", { class: "sub", text: sub })]),
    icon("download"),
  ]);
  host.sheet.open(tr("export"), el("div", { class: "list" }, [
    row("docx", "Word", ".docx"),
    row("txt", tr("textFile"), ".txt"),
    row("srt", "SRT", tr("subtitles")),
    row("vtt", "WebVTT", tr("subtitles")),
    row("json", "JSON", tr("jsonWithTimes")),
  ]));
}

function displaySheet() {
  const { el } = host;
  const settings = display();
  const seg = (label, key, options) => el("div", { class: "tr-field" }, [
    el("span", { class: "muted", text: label }),
    el("div", { class: "seg wide", role: "group" }, options.map(([value, text]) => el("button", {
      type: "button", "aria-pressed": String(settings[key] === value), text, onclick: () => {
        setDisplay({ [key]: value });
        displaySheet();
      },
    }))),
  ]);
  host.sheet.open(tr("display"), el("div", { class: "stack" }, [
    seg(tr("layoutWords"), "textFormat", [["continuous", tr("layoutContinuous")], ["segments", tr("layoutSegments")]]),
    seg(tr("showSpeakers"), "diarizationDisplay", [["enabled", tr("diarizationEnabled")], ["disabled", tr("diarizationDisabled")]]),
    seg(tr("showTimestamps"), "timestampFormat", [["none", tr("timestampsNone")], ["segments", tr("timestampsSegments")]]),
  ]));
}

function statsSheet() {
  const { el } = host;
  const s = statistics(current());
  if (!s) return;
  const figure = (label, value) => el("div", { class: "tr-figure" }, [el("b", { text: value }), el("span", { class: "muted", text: label })]);
  const names = doc.saved.speakerNames;
  const bars = s.speakers.map(({ id, seconds, share }) => {
    const tone = id === "UNKNOWN" ? "" : `speaker-${((Math.max(1, speakerNumber(id)) - 1) % 10) + 1}`;
    return el("div", { class: "tr-share" }, [
      el("div", { class: "row spread" }, [
        el("span", { class: `tr-who ${tone}`, text: speakerLabel(id === "UNKNOWN" ? null : id, doc.language, names) }),
        el("span", { class: "muted", dir: "ltr", text: `${clock(seconds)} · ${(share * 100).toFixed(1)}%` }),
      ]),
      el("div", { class: "tr-progress" }, [el("span", { class: tone, style: `width:${Math.max(1, share * 100)}%` })]),
    ]);
  });
  host.sheet.open(tr("statistics"), el("div", { class: "stack" }, [
    el("div", { class: "tr-figures" }, [
      figure(tr("totalTime"), clock(s.total)),
      figure(tr("totalWords"), String(s.words)),
      figure(tr("totalLetters"), String(s.letters)),
      figure(tr("wordsPerMinute"), String(s.wpm)),
      figure(tr("lettersPerMinute"), String(s.lpm)),
      s.gap != null ? figure(tr("avgGap"), tr("seconds", { value: s.gap.toFixed(2) })) : null,
    ]),
    s.speakers.length > 1 || s.speakers[0]?.id !== "UNKNOWN" ? el("h3", { text: tr("speakerTime") }) : null,
    ...bars,
  ]));
}

// How it was made: the model, where it ran (which phone, browser or service) and on
// what, how it decoded, whether it told speakers apart, and how long it took. From
// the transcript's "made" (phone: LocalTranscribeWorker; browser: local/; server:
// app.py's made_on_server), or, for one made before that was kept, its engine alone.
const MODELS = {
  "zipformer2-66m-he": "ivrit-ai/zipformer2-66m-streaming-he",
  "whisper-turbo-he": "ivrit-ai/whisper-large-v3-turbo-ggml",
};

function madeRows(made, engine) {
  const rows = [];
  const add = (key, value) => value && rows.push([tr(key), value]);
  const turbo = /^whisper-turbo-he-(.+)$/.exec(engine || "");
  const model = made?.model || (turbo ? MODELS["whisper-turbo-he"] : MODELS[engine]);
  const quantization = made?.quantization || turbo?.[1];
  add("madeModel", model ? [model, quantization].filter(Boolean).join(" · ") : tr("madeUnknown"));
  const where = made?.where || (engine ? "device" : "server");
  const service = made?.service ? tr(`madeService_${made.service}`) : null;
  add("madeWhere", [tr(`madeWhere_${where}`), service].filter(Boolean).join(" · "));
  add("madeDevice", [made?.device, made?.system].filter(Boolean).join(" · "));
  if (made?.processor) add("madeProcessor", made.processor === "gpu" ? [tr("madeGpu"), made.gpu].filter(Boolean).join(" · ") : made.threads ? tr("madeCpuThreads", { threads: made.threads }) : tr("madeCpu"));
  if (made?.decoderCpu) add("madeDecoder", tr("madeDecoderCpu"));
  add("madeRuntime", made?.runtime);
  if (made?.beams) add("madeDecoding", made.beams > 1 ? tr("madeBeams", { beams: made.beams }) : tr("madeGreedy"));
  const speakers = made?.speakers ?? (engine ? Boolean(turbo) : null);
  if (speakers !== null) add("madeSpeakers", tr(speakers ? "madeYes" : "madeNo"));
  if (made?.seconds > 0) {
    const pace = doc.entry.duration_seconds > 0 ? tr("madePace", { pace: (doc.entry.duration_seconds / made.seconds).toFixed(1) }) : null;
    add("madeTook", [clock(made.seconds), pace].filter(Boolean).join(" · "));
  }
  // A short recording the phone transcribed with the small model too (server/compare.py).
  if (typeof made?.compareWer === "number") add("madeCompared", tr("madeComparedWer", { percent: Math.round(100 * made.compareWer) }));
  add("madeApp", made?.app);
  return rows;
}

function madeSheet() {
  const { el } = host;
  const rows = madeRows(doc.made, doc.engine);
  host.sheet.open(tr("madeHow"), el("div", { class: "stack" }, [
    el("dl", { class: "tr-made", dir: "auto" }, rows.flatMap(([term, value]) => [el("dt", { text: term }), el("dd", { dir: "ltr", text: value })])),
    doc.made ? null : el("p", { class: "muted", text: tr("madeOlder") }),
  ]));
}

async function deleteIt() {
  if (!(await host.ask(tr("deleteConfirm", { filename: doc.entry.source_filename || "" }), { ok: tr("delete"), danger: true }))) return;
  try {
    await api.remove(doc.id, doc.folder);
    localStorage.removeItem(doc.source.draftKey(doc.id));
    const folder = doc.folder;
    doc = null;
    hooks.back(folder);
  } catch (err) {
    host.toast(serverError(err.data, "deleteError"));
  }
}

// ------------------------------------------------------------------ editing

function startEditing(from) {
  working = normalizeEdits(from);
  editing = true;
  picking = null;
  mode = "new";
  document.getElementById("tr-audio")?.pause();
  render();
}

async function stopEditing() {
  if (dirty() && !(await host.ask(tr("discardEditsConfirm"), { ok: tr("discardEdits"), danger: true }))) return;
  editing = false;
  working = null;
  picking = null;
  localStorage.removeItem(doc.source.draftKey(doc.id));
  render();
}

async function saveEditing(button) {
  button.disabled = true;
  try {
    const { saved, note } = await doc.source.saveEdits(doc.id, working, doc.folder);
    doc.saved = normalizeEdits(saved);
    editing = false;
    working = null;
    picking = null;
    localStorage.removeItem(doc.source.draftKey(doc.id));
    host.toast(tr(note));
    render();
  } catch (err) {
    button.disabled = false;
    // Put off by the user (a conflict they chose not to settle now): nothing to say.
    if (err.cancelled) return;
    host.toast(serverError(err.data, "editsSaveError"));
  }
}

function editBar() {
  const { el } = host;
  if (picking) {
    const count = picking.picked.size;
    return el("div", { class: "banner tr-editbar" }, [
      el("div", {}, [el("strong", { text: tr("pickedCount", { count }) }), el("span", { text: tr("pickHint") })]),
      el("div", { class: "row" }, [
        el("button", { class: "btn quiet small", type: "button", text: tr("done"), onclick: () => stopPicking() }),
        el("button", {
          class: "btn primary small",
          type: "button",
          text: tr("assignPicked"),
          disabled: !count,
          onclick: () => assignSheet([...picking.picked].sort((a, b) => a - b), stopPicking),
        }),
      ]),
    ]);
  }
  const save = el("button", { class: "btn primary small", type: "button", text: tr("save"), onclick: () => saveEditing(save) });
  return el("div", { class: "banner tr-editbar" }, [
    el("div", {}, [el("strong", { text: tr("editing") }), el("span", { text: tr("editHint") })]),
    el("div", { class: "row" }, [
      el("button", { class: "btn quiet small", type: "button", text: tr("pickSentences"), onclick: () => startPicking() }),
      el("button", { class: "btn quiet small", type: "button", text: tr("cancel"), onclick: () => stopEditing() }),
      save,
    ]),
  ]);
}

function startPicking() {
  picking = { picked: new Set(), last: null };
  render();
}

function stopPicking() {
  picking = null;
  render();
}

// A tap toggles one sentence; Shift-click takes the whole run from the last one.
function pick(i, run) {
  const { picked, last } = picking;
  if (run && last !== null) {
    for (let n = Math.min(last, i); n <= Math.max(last, i); n++) picked.add(n);
  } else if (picked.has(i)) {
    picked.delete(i);
  } else {
    picked.add(i);
  }
  picking.last = i;
  render();
}

// The speakers to choose from: those in the transcript, and one more.
function speakerChoices() {
  const ids = speakersIn(effective(doc.results, working));
  const next = speakerId(Math.max(0, ...ids.map(speakerNumber)) + 1);
  return [...ids, next];
}

function speakerSheet(turn) {
  const { el } = host;
  const id = turn.speaker;
  const nodes = [];
  if (id) {
    const input = el("input", { class: "tr-input", value: working.speakerNames[id] || "", placeholder: speakerLabel(id, doc.language, {}), dir: "auto" });
    const apply = el("button", { class: "btn primary small", type: "submit", text: tr("save") });
    const form = el("form", { class: "stack" }, [
      el("label", { class: "tr-field" }, [el("span", { class: "muted", text: tr("renameSpeaker") }), input]),
      el("div", { class: "row end" }, [apply]),
    ]);
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const name = input.value.trim();
      const taken = name && Object.entries(working.speakerNames).some(([other, n]) => other !== id && n === name);
      if (taken) return host.toast(tr("nameTaken"));
      if (name) working.speakerNames[id] = name;
      else delete working.speakerNames[id];
      host.sheet.close();
      render();
    });
    nodes.push(form);
  }
  nodes.push(choices(tr("assignBlock"), (to) => assign(turn.indices, to)));
  host.sheet.open(speakerLabel(id, doc.language, working.speakerNames), el("div", { class: "stack" }, nodes));
}

function assignSheet(indices, then) {
  host.sheet.open(tr("assignSpeaker"), choices(tr("assignSpeaker"), (to) => {
    assign(indices, to);
    then?.();
  }));
}

function choices(title, pick) {
  const { el } = host;
  return el("div", { class: "tr-field" }, [
    el("span", { class: "muted", text: title }),
    el("div", { class: "row" }, speakerChoices().map((option) => el("button", {
      class: `btn small tr-who speaker-${((Math.max(1, speakerNumber(option)) - 1) % 10) + 1}`,
      type: "button",
      text: speakerLabel(option, doc.language, working.speakerNames),
      onclick: () => {
        pick(option);
        host.sheet.close();
        render();
      },
    }))),
  ]);
}

// These sentences are now this speaker's; back to their own speaker, no swap is kept.
function assign(indices, to) {
  for (const i of indices) {
    const original = speakerOf(doc.results[i]);
    if (!original) continue;
    if (to === original) delete working.speakerSwaps[i];
    else working.speakerSwaps[i] = to;
  }
}
