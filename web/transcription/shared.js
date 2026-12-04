// Files shared with ivrit.ai (server/shared_files.py): recordings anyone gave to its
// dataset, with a link for volunteers to correct them by, kept in ivrit.ai's storage
// rather than anyone's Drive.
//
// A shared file opens by its link (/s/<code>, which the app turns into #s/<code>) in
// the same transcript screen as the user's own files (reader.js), from a source of its
// own: read through the server with the app's session, saved in versions. A save says
// which version it started from, and the server merges it with what others saved
// since; only when two people changed the same sentence does the conflict sheet ask
// whose to keep. Before the first save on any shared file, the dataset license is
// accepted, once; it is asked as the file opens, not at the end of the work.
//
// Here too: sharing - when uploading (the upload sheet's switch and the rights it
// confirms), or a transcript one has, from the transcript screen - and "Shared by
// me", where each file's link is copied.

import * as api from "./api.js";
import * as device from "./device.js";
import * as reader from "./reader.js";
import { language, serverError, tr } from "./strings.js";
import { backToList, showScreen } from "./view.js";

const LICENSE_URL = { he: "https://www.ivrit.ai/license/", yi: "https://www.ivrit.ai/license/", en: "https://www.ivrit.ai/en/license/" };

let host = null;
let me = null; // /shared/whoami, once asked

export function init(hostApi) {
  host = hostApi;
}

// The address a link to a shared file opens at.
export const address = (code) => `#s/${encodeURIComponent(code)}`;
export const linkTo = (code) => `${location.origin}/s/${encodeURIComponent(code)}`;
export const licenseUrl = () => LICENSE_URL[language()] || LICENSE_URL.he;

// Who the user is to shared files: {email, admin, licenseAccepted, maxHours, ...};
// nothing at all when the server has no shared files, or cannot be asked.
export async function whoami(fresh = false) {
  if (!me || fresh) me = await host.server("/shared/whoami").catch(() => null);
  return me?.enabled ? me : null;
}

// ------------------------------------------------------------------ opening a link

export async function open(code) {
  const { el } = host;
  showScreen(el("div", { class: "tr-reader", id: "tr-reader" }, [backButton(), el("p", { class: "muted tr-loading", text: tr("loadingFile") })]));
  let info;
  try {
    info = await host.server(`/shared/${encodeURIComponent(code)}`);
  } catch (err) {
    if (err.status === 401) return host.signedOut();
    const key = err.status === 410 ? "sharedLinkOff" : err.status === 404 ? "sharedNotFound" : null;
    return notice(key ? tr(key) : serverError(err.data, "fileLoadError"), key ? tr(`${key}Body`) : null);
  }
  if (info.failed) return notice(tr("sharedFailed"), serverError({ i18n_key: info.failed }, "errorTranscriptionFailed"));
  if (!info.ready) return notice(tr("sharedNotReady"), tr("sharedNotReadyBody"));
  if (!info.licenseAccepted && !(await acceptLicense(info.licenseVersion))) return back();
  reader.open(code, {
    results_id: code,
    source_filename: info.source_filename,
    duration_seconds: info.duration_seconds,
    completed_at: info.completed_at ? info.completed_at * 1000 : null,
    language: info.language,
  }, null, null, source(code, info));
}

const back = () => backToList();

function backButton() {
  const { el, icon } = host;
  return el("button", { class: "btn quiet small tr-back", type: "button", onclick: back }, [icon("back"), el("span", { text: tr("back") })]);
}

// A link that leads nowhere (turned off, unknown) or not yet (still transcribing).
function notice(title, body) {
  const { el } = host;
  showScreen(el("div", { class: "tr-reader", id: "tr-reader" }, [
    backButton(),
    el("div", { class: "card stack tr-notice" }, [el("h2", { class: "title", text: title }), body ? el("p", { class: "muted", text: body }) : null]),
  ]));
}

// The dataset license, accepted once for every shared file (per its version).
function acceptLicense(version) {
  const { el } = host;
  return new Promise((resolve) => {
    let answered = false;
    const answer = (value) => {
      answered = true;
      host.sheet.close();
      resolve(value);
    };
    const agree = el("button", { class: "btn primary", type: "button", text: tr("licenseAgree"), onclick: async () => {
      agree.disabled = true;
      try {
        await host.server("/consents/dataset-license", { method: "POST", body: { version } });
        if (me) me.licenseAccepted = true;
        answer(true);
      } catch (err) {
        agree.disabled = false;
        host.toast(serverError(err.data, "licenseError"));
      }
    } });
    host.sheet.open(tr("licenseTitle"), el("div", { class: "stack" }, [
      el("p", { text: tr("licenseText") }),
      el("a", { href: licenseUrl(), target: "_blank", rel: "noopener", text: tr("licenseLink") }),
      el("div", { class: "row end" }, [el("button", { class: "btn quiet", type: "button", text: tr("cancel"), onclick: () => answer(false) }), agree]),
    ]), () => answered || resolve(false));
  });
}

// ------------------------------------------------------------------ the reader's source

async function gunzipped(res) {
  const stream = res.body.pipeThrough(new DecompressionStream("gzip"));
  return JSON.parse(await new Response(stream).text());
}

function source(code, info) {
  const path = `/shared/${encodeURIComponent(code)}`;
  let base = info.version; // the version the edits on screen started from
  let audioUrl = info.audioUrl;

  async function save(state, resolve) {
    let answer;
    try {
      answer = await host.server(`${path}/versions`, { method: "POST", body: { base, ...state, resolve } });
    } catch (err) {
      if (err.status === 409 && err.data?.conflicts) {
        const choice = await settle(err.data.conflicts);
        if (!choice) throw Object.assign(new Error("cancelled"), { cancelled: true });
        return save(state, choice);
      }
      if (err.status === 403 && err.data?.i18n_key === "licenseRequired" && (await acceptLicense(info.licenseVersion))) {
        return save(state, resolve);
      }
      throw err;
    }
    base = answer.version;
    const note = answer.unchanged ? "sharedSavedUnchanged" : answer.mergedOthers ? "sharedSavedMerged" : "editsSaved";
    return { saved: answer.overlay, note };
  }

  return {
    kind: "shared",
    results: async () => gunzipped(await host.serverFetch(`${path}/results`)),
    edits: async () => {
      const latest = await host.server(`${path}/edits`);
      base = latest.version;
      return latest;
    },
    hasAudio: async () => Boolean(audioUrl),
    audioUrl: () => audioUrl,
    freshAudioUrl: async () => {
      audioUrl = (await host.server(path)).audioUrl;
      return audioUrl;
    },
    saveEdits: (id, state) => save(state, null),
    draftKey: () => `editDraft:s:${code}`,
    // A draft remembers the version it started from: saved later, it merges with
    // whatever others saved meanwhile, as if it had been saved then.
    draftOf: (state) => ({ base, edits: state }),
    fromDraft: (stored) => ({
      edits: stored.edits,
      note: stored.base < base ? "sharedDraftOlder" : null,
      accept: () => (base = stored.base),
    }),
    address: () => address(code),
    canDelete: false,
    canShare: false,
  };
}

// Two people changed the same sentences: theirs and mine, side by side, and whose to keep.
function settle(conflicts) {
  const { el } = host;
  const what = (c) => c.map === "edits" ? tr("sharedSentence", { n: Number(c.key) + 1 })
    : c.map === "speakerNames" ? tr("sharedSpeakerName", { id: c.key.replace("SPEAKER_", "") })
    : tr("sharedSentenceSpeaker", { n: Number(c.key) + 1 });
  const shown = (value) => value ?? tr("sharedAsTranscribed");
  return new Promise((resolve) => {
    let answered = false;
    const answer = (value) => {
      answered = true;
      host.sheet.close();
      resolve(value);
    };
    host.sheet.open(tr("sharedConflictTitle"), el("div", { class: "stack" }, [
      el("p", { text: tr("sharedConflictText") }),
      el("div", { class: "list" }, conflicts.map((c) => el("div", { class: "list-row tr-conflict" }, [
        el("div", { class: "grow stack" }, [
          el("strong", { text: what(c) }),
          el("div", {}, [el("span", { class: "muted", text: `${tr("sharedTheirs")}: ` }), el("span", { dir: "auto", text: shown(c.theirs) })]),
          el("div", {}, [el("span", { class: "muted", text: `${tr("sharedMine")}: ` }), el("span", { dir: "auto", text: shown(c.mine) })]),
        ]),
      ]))),
      el("div", { class: "row end" }, [
        el("button", { class: "btn quiet", type: "button", text: tr("sharedKeepTheirs"), onclick: () => answer("theirs") }),
        el("button", { class: "btn primary", type: "button", text: tr("sharedKeepMine"), onclick: () => answer("mine") }),
      ]),
    ]), () => answered || resolve(null));
  });
}

// ------------------------------------------------------------------ uploading

// The rights a sharer confirms, with the license they point at.
function rightsText() {
  const { el } = host;
  return el("span", {}, [
    el("span", { text: tr("sharedRights") }),
    el("a", { class: "sub", href: licenseUrl(), target: "_blank", rel: "noopener", text: tr("licenseLink") }),
  ]);
}

// The upload sheet's part: a switch to share the files with ivrit.ai, and, when on,
// the rights confirmed: {node, shared(), rightsConfirmed()}. onChange(on) lets the
// sheet hide what applies to the user's own files only.
export function uploadChoice(onChange) {
  const { el } = host;
  const on = el("input", { type: "checkbox" });
  // Required only while sharing: the form checks it then, and only then.
  const rights = el("input", { type: "checkbox" });
  const rightsRow = el("label", { class: "tr-check", hidden: true }, [rights, rightsText()]);
  on.addEventListener("change", () => {
    rightsRow.hidden = !on.checked;
    rights.required = on.checked;
    onChange(on.checked);
  });
  const node = el("div", { class: "stack tr-shared-choice" }, [
    el("label", { class: "tr-check" }, [on, el("span", {}, [
      el("span", { text: tr("sharedUpload") }),
      el("span", { class: "sub", text: tr("sharedUploadSub", { max: (me?.maxHours ?? 0).toFixed(1) }) }),
    ])]),
    rightsRow,
  ]);
  return { node, shared: () => on.checked, rightsConfirmed: () => rights.checked };
}

// ------------------------------------------------------------------ sharing a transcript one has

// A transcript of the user's own (in Drive, or on this device), shared as it is, its
// edits so far its first version; then its link, to copy. done() once it is shared.
export function shareSheet(id, folder, entry, done) {
  const { el } = host;
  const rights = el("input", { type: "checkbox" });
  const send = el("button", { class: "btn primary", type: "button", disabled: true, text: tr("share") });
  rights.addEventListener("change", () => (send.disabled = !rights.checked));
  send.addEventListener("click", async () => {
    send.disabled = true;
    try {
      const { code } = api.isDevice() ? await fromDevice(id, entry) : await api.share(id, folder);
      entry.shared_code = code;
      host.sheet.close();
      done();
      shared(code);
    } catch (err) {
      host.toast(serverError(err.data, "sharedShareError"));
      send.disabled = false;
    }
  });
  host.sheet.open(tr("shareTitle"), el("div", { class: "stack" }, [
    el("p", { text: tr("shareText") }),
    el("label", { class: "tr-check" }, [rights, rightsText()]),
    el("div", { class: "row end" }, [send]),
  ]));
}

// What this device keeps of a transcript, to the server: as moving it to Drive sends it
// (view.js), with its edits; signed in by the app's session, since there is no Drive.
async function fromDevice(id, entry) {
  const [doc, edits, audio] = await Promise.all([device.results(id), device.edits(id), device.audioBlob(id)]);
  const form = new FormData();
  form.append("meta", JSON.stringify({
    filename: entry.source_filename, language: entry.language, duration_seconds: entry.duration_seconds,
    engine: entry.engine, rights_confirmed: true,
  }));
  const packed = await new Response(new Blob([JSON.stringify(doc?.results || [])]).stream().pipeThrough(new CompressionStream("gzip"))).blob();
  form.append("results", packed, "results.json.gz");
  if (edits) form.append("edits", new Blob([JSON.stringify(edits)], { type: "application/json" }), "edits.json");
  form.append("audio", audio, "audio");
  const answer = await (await host.serverFetch("/shared/device", { method: "POST", body: form })).json();
  await device.setSharedCode(id, answer.code);
  return answer;
}

// Shared: its link, to copy now.
function shared(code) {
  const { el } = host;
  host.sheet.open(tr("sharedDoneTitle"), el("div", { class: "stack" }, [
    el("p", { text: tr("sharedDoneText") }),
    el("p", { class: "tr-link", dir: "ltr", text: linkTo(code) }),
    el("div", { class: "row end" }, [el("button", { class: "btn primary", type: "button", text: tr("sharedCopyLink"), onclick: () => copyLink(code) })]),
  ]));
}

// ------------------------------------------------------------------ shared by me

export async function openMine() {
  const { el, icon } = host;
  const list = el("div", { class: "list" }, [el("p", { class: "muted", text: tr("loadingFile") })]);
  host.sheet.open(tr("sharedByMe"), el("div", { class: "stack" }, [list]));
  let files;
  try {
    files = (await host.server("/shared/mine")).files;
  } catch (err) {
    return list.replaceChildren(el("p", { class: "muted", text: serverError(err.data, "fileLoadError") }));
  }
  if (!files.length) return list.replaceChildren(el("p", { class: "muted", text: tr("sharedByMeEmpty") }));
  list.replaceChildren(...files.map((f) => el("div", { class: "list-row" }, [
    el("div", { class: "grow" }, [
      el("div", { dir: "auto", text: f.source_filename }),
      el("div", { class: "sub", text: state(f) }),
    ]),
    f.ready && f.link_enabled ? el("button", { class: "icon-btn", type: "button", "aria-label": tr("sharedCopyLink"), title: tr("sharedCopyLink"), onclick: () => copyLink(f.code) }, [icon("copy")]) : null,
    f.ready && f.link_enabled ? el("button", { class: "icon-btn", type: "button", "aria-label": tr("open"), title: tr("open"), onclick: () => {
      host.sheet.close();
      location.hash = address(f.code);
    } }, [icon("chevron")]) : null,
  ])));
}

function state(f) {
  if (f.failed) return `${tr("statusFailed")} · ${serverError({ i18n_key: f.failed }, "errorTranscriptionFailed")}`;
  if (!f.ready) return tr("sharedWaiting");
  if (!f.link_enabled) return tr("sharedLinkOff");
  return f.version ? tr("sharedVersions", { count: f.version }) : tr("sharedReady");
}

export async function copyLink(code) {
  try {
    await navigator.clipboard.writeText(linkTo(code));
    host.toast(tr("sharedLinkCopied"));
  } catch {
    host.toast(tr("copyError"));
  }
}
