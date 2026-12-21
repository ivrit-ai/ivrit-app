// Transcribing's settings, in the app's Settings: where to transcribe from this
// browser or phone (ivrit.ai's servers, or here for Hebrew), transcribing on the
// user's devices only, the model the phone does it with (where it can run ivrit.ai's Turbo
// model), the user's own RunPod key (no weekly limit, more languages; kept
// encrypted in their Drive, never shown again), its balance, a check of what works
// with it and what does not, and Stats for Nerds.

import * as api from "./api.js";
import * as local from "./local/local.js";
import { serverError, setLanguage, tr } from "./strings.js";

// Settings opened at the RunPod key (a failed file's button, a notification's link):
// scrolled to it once drawn, and checked at once when asked.
let focusRunpod = null; // null, or {check}
export function focus(section, check) {
  focusRunpod = section === "runpod" ? { check: Boolean(check) } : null;
}

export async function render(box, host, onChange) {
  const { el } = host;
  setLanguage(host.locale());
  let boot;
  try {
    boot = await api.boot();
  } catch {
    boot = null;
  }
  if (!boot?.signedIn) {
    box.replaceChildren(el("p", { class: "muted", text: tr("runpodHelpText") }));
    return;
  }
  // Where new files are transcribed, here (localStorage, read by the new-file sheet):
  // ivrit.ai's servers, with speakers (the default), or this device, Hebrew only.
  // Only where this browser or phone can transcribe, and not when it is the user's
  // devices only, which decides for every device.
  const canHere = local.supported() || (!boot.device && Boolean(host.canTranscribeOnPhone?.()));
  const whereBox = el("div", { class: "tr-field", hidden: boot.localOnly || !canHere });
  const drawWhere = () => {
    const where = localStorage.getItem("tr_where") === "device" ? "device" : "server";
    const option = (value, label, sub) => el("button", {
      class: "tr-choice-row", type: "button", "aria-pressed": String(where === value),
      onclick: () => {
        localStorage.setItem("tr_where", value);
        drawWhere();
      },
    }, [el("span", { text: label }), el("span", { class: "sub", text: sub })]);
    whereBox.replaceChildren(
      el("span", { class: "muted", text: tr("whereTitle") }),
      el("div", { class: "seg wide tr-where", role: "group" }, [
        option("server", tr("whereServer"), tr("whereServerSub")),
        option("device", tr("whereDevice"), tr(host.deviceSpeakers?.() ? "whereDeviceSubSpeakers" : "whereDeviceSub")),
      ]),
    );
  };
  drawWhere();
  // On the user's devices only: their audio is never transcribed on a server
  // (and the server refuses it).
  const onDevice = el("input", { type: "checkbox", checked: Boolean(boot.localOnly), disabled: !local.supported() && !boot.localOnly });
  onDevice.addEventListener("change", async () => {
    onDevice.disabled = true;
    try {
      const saved = await api.setLocalOnly(onDevice.checked);
      onChange?.({ ...boot, localOnly: Boolean(saved.localOnly) });
      render(box, host, onChange);
    } catch (err) {
      onDevice.checked = !onDevice.checked;
      onDevice.disabled = false;
      host.toast(serverError(err.data, "errorInternalServer"));
    }
  });
  // What transcribing here gives, speakers or not, as the phone's model has it.
  const onDeviceSub = el("span", { class: "sub" });
  const describeOnDevice = () => {
    onDeviceSub.textContent = !local.supported() ? tr("localOnlyUnsupported")
      : tr(host.deviceSpeakers?.() ? "localOnlyBodySpeakers" : "localOnlyBody");
  };
  describeOnDevice();
  const onDeviceBox = el("label", { class: "tr-check" }, [onDevice, el("span", {}, [
    el("span", { text: tr("localOnlyTitle") }),
    onDeviceSub,
  ])]);
  const phoneModelBox = await phoneModel(host, describeOnDevice);
  const status = boot.runpodKeyStatus || {};
  const balance = el("span", { class: "sub" });
  const input = el("input", { class: "tr-input", type: "password", autocomplete: "off", placeholder: tr("runpodKeyPlaceholder"), dir: "ltr" });
  const save = el("button", { class: "btn primary small", type: "submit", text: tr("save") });
  const checked = el("div", { class: "tr-key-check", "aria-live": "polite" });
  const check = el("button", { class: "btn small", type: "button", text: tr("runpodCheck"), hidden: !status.has_key, onclick: () => checkKey(host, input.value.trim(), checked) });
  input.addEventListener("input", () => (check.hidden = !status.has_key && !input.value.trim()));
  const runpodBox = el("div", { class: "stack", id: "tr-runpod" }, [
    el("p", { class: "muted", text: tr("runpodHelpText") }),
    status.has_key
      ? el("div", { class: "row spread" }, [
          el("span", {}, [el("span", { text: tr("runpodKeySavedHint", { hint: status.hint }) }), balance]),
          el("button", { class: "btn danger small", type: "button", text: tr("removeRunpodKey"), onclick: async () => {
            try {
              const next = await api.removeRunpodKey();
              host.toast(tr("runpodKeyRemoved"));
              onChange?.({ ...boot, runpodKeyStatus: next });
              render(box, host, onChange);
            } catch (err) {
              host.toast(serverError(err.data, "errorRunpodKeyRemoveFailed"));
            }
          } }),
        ])
      : null,
    status.load_failed ? el("p", { class: "muted", text: tr("runpodKeyLoadFailed") }) : null,
    keyGuide(host, !status.has_key),
    el("div", { class: "row" }, [input, save]),
    el("div", { class: "row" }, [check]),
    checked,
  ]);
  const form = el("form", { class: "stack" }, [
    whereBox,
    onDeviceBox,
    phoneModelBox,
    runpodBox,
    el("div", { class: "row" }, [el("a", { class: "btn quiet small", href: "#t/stats", text: "Stats for Nerds" })]),
  ]);
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const key = input.value.trim();
    if (!key) return;
    save.disabled = true;
    try {
      const next = await api.saveRunpodKey(key);
      host.toast(tr("runpodSettingsSaved") + (next.needs_wait ? ` ${tr("runpodEndpointWait")}` : ""));
      onChange?.({ ...boot, runpodKeyStatus: next });
      // Saved is not yet working: checked at once, as drawn again.
      focus("runpod", true);
      render(box, host, onChange);
    } catch (err) {
      host.toast(serverError(err.data, "errorRunpodKeySaveFailed"));
      save.disabled = false;
      // Refused for a permission the endpoint's setting up needs, which the check (reads
      // only) cannot see: its box drawn. Refused otherwise: the check says what is missing.
      if (err.data?.i18n_key === "errorRunpodKeyScope") {
        checked.replaceChildren(el("p", { class: "notice" }, runpodText(el, tr("runpodCheck_editKey"))),
          permRow(el, permFix({ reason: "scope", scope: err.data.scope, access: err.data.access })));
      } else if (["errorRunpodKeyVerifyFailed", "errorEndpointCheckFailed"].includes(err.data?.i18n_key)) checkKey(host, key, checked);
    }
  });
  box.replaceChildren(form);
  if (focusRunpod) {
    const { check: now } = focusRunpod;
    focusRunpod = null;
    runpodBox.scrollIntoView({ block: "start", behavior: "smooth" });
    runpodBox.classList.add("flash");
    if (now && status.has_key) checkKey(host, "", checked);
  }
  if (status.has_key) {
    api.balance().then((b) => {
      // null: an organization's key, billed through it with no balance of its own.
      balance.textContent = typeof b.clientBalance === "number" ? tr("balanceLine", { amount: `$${b.clientBalance.toFixed(2)}` })
        : b.clientBalance === null ? "" : tr("balanceLoadingError");
    }, () => (balance.textContent = tr("balanceLoadingError")));
  }
}

// How to make a key that works, step by step in RunPod's console (as of December 2026):
// open while no key is saved; "perms" is the permissions to tick, drawn.
const RUNPOD_GUIDE = ["runpodGuide1", "runpodGuide2", "runpodGuide3", "runpodGuide4", "perms", "runpodGuide5"];
// The permissions a key needs, drawn as RunPod's boxes ticked: its Developer API section
// (setting the endpoint up) and its Serverless endpoints section (sending it jobs, the one
// most often missed: set apart).
const RUNPOD_PERMS = [
  { section: "Developer API", row: "All resources", ticks: ["Read", "Write"] },
  { section: "Serverless endpoints", ticks: ["Read", "Write"], key: true },
];
// The Developer API section's rows, by the scope RunPod's refusal names.
const RUNPOD_SCOPES = { billing: "Billing", account: "Account", serverless: "Serverless", templates: "Templates" };
// The checks whose finding is shown when they pass: an amount, not just "it works".
const RUNPOD_CHECKS_TOLD = ["balance", "limits", "workers", "health"];
// RunPod's pages, by the names the strings link them with.
const RUNPOD_PAGES = {
  console: "https://console.runpod.io/",
  billing: "https://console.runpod.io/user/billing",
  credentials: "https://console.runpod.io/user/credentials",
};

// A guide or check string as nodes: "[Billing](billing)" is a link on the word to that
// RunPod page, "*Create API Key*" a button or option as RunPod's console names it.
function runpodText(el, text) {
  const nodes = [];
  let at = 0;
  for (const m of text.matchAll(/\[([^\]]+)\]\((\w+)\)|\*([^*]+)\*/g)) {
    nodes.push(text.slice(at, m.index));
    nodes.push(m[1]
      ? el("a", { href: RUNPOD_PAGES[m[2]], target: "_blank", rel: "noopener", dir: "ltr", text: m[1] })
      : el("span", { class: "tr-ui", dir: "ltr", text: m[3] }));
    at = m.index + m[0].length;
  }
  nodes.push(text.slice(at));
  return nodes;
}

// One permission as RunPod shows it: the section (and row), its boxes ticked.
function permRow(el, { section, row, ticks, key }) {
  return el("div", { class: key ? "tr-perm key" : "tr-perm", dir: "ltr" }, [
    el("span", { class: "tr-perm-name" }, [el("span", { text: section }), row ? el("span", { class: "tr-perm-row", text: row }) : null]),
    el("span", { class: "tr-perm-ticks" }, ticks.map((t) => el("span", { class: "tr-perm-tick", text: t }))),
  ]);
}

function keyGuide({ el }, open) {
  return el("details", { class: "tr-key-guide", open }, [
    el("summary", { text: tr("runpodGuideTitle") }),
    el("ol", {}, RUNPOD_GUIDE.map((step) => step === "perms"
      ? el("li", {}, [
          el("span", { text: tr("runpodGuidePerms") }),
          el("div", { class: "tr-perms" }, RUNPOD_PERMS.map((p) => permRow(el, p))),
          el("span", { class: "sub", text: tr("runpodGuidePermsNote") }),
        ])
      : el("li", {}, runpodText(el, tr(step))))),
  ]);
}

// The boxes a refused check asks to tick, as the guide draws them.
function permFix(c) {
  if (c.reason === "scope") return { section: "Developer API", row: RUNPOD_SCOPES[c.scope] || c.scope, ticks: [c.access === "write" ? "Write" : "Read"] };
  if (c.reason === "forbidden" && ["submit", "health"].includes(c.check)) return { section: "Serverless endpoints", ticks: ["Read", "Write"] };
  if (c.reason === "forbidden" && c.check === "endpoints") return { section: "Developer API", row: "Serverless", ticks: ["Read"] };
  if (c.reason === "forbidden" && c.check === "balance") return { section: "Developer API", row: "Billing", ticks: ["Read"] };
  return null;
}

// What works with the key and what does not (server: diagnose_runpod_key): the key
// typed in, if any, else the saved one; a line a check, each with what to do.
async function checkKey(host, typed, box) {
  const { el } = host;
  box.replaceChildren(el("p", { class: "muted", text: tr("runpodChecking") }));
  let checks;
  try {
    ({ checks } = await api.checkRunpodKey(typed || null));
  } catch (err) {
    box.replaceChildren(el("p", { class: "notice", text: serverError(err.data, "runpodCheckFailed") }));
    return;
  }
  const problems = checks.some((c) => c.state === "problem");
  const line = (c) => {
    const money = (amount) => (typeof amount === "number" ? `$${amount.toFixed(2)}` : "");
    const vars = { ...c, balance: money(c.balance), current: money(c.current), limit: money(c.limit) };
    if (permFix(c)) return tr("runpodCheck_editKey");
    return tr(c.reason ? `runpodCheck_${c.check}_${c.reason}` : `runpodCheck_${c.check}_${c.state}`, vars);
  };
  // A check that passed is its name alone, unless what it found is worth reading.
  const quiet = (c) => c.state === "skipped" || (c.state === "ok" && !RUNPOD_CHECKS_TOLD.includes(c.check));
  box.replaceChildren(...[
    typed ? el("p", { class: "muted", text: tr("runpodCheckTyped") }) : null,
    el("p", { class: problems ? "notice" : "muted", text: tr(problems ? "runpodCheckProblems" : "runpodCheckAllGood") }),
    el("ul", { class: "tr-key-check-list" }, checks.map((c) => el("li", { "data-state": c.state }, [
      el("span", { class: "mark", "aria-hidden": "true" }),
      el("span", {}, [
        el("span", { text: tr(`runpodCheck_${c.check}`) }),
        quiet(c) ? null : el("span", { class: "sub" }, runpodText(el, line(c))),
        permFix(c) ? permRow(el, permFix(c)) : null,
      ]),
    ]))),
  ].filter(Boolean));
}

// The Turbo model the phone transcribes recordings with, in the background (the small
// one is live transcription's only), a large download the first time (sizes:
// scripts/turbo_model.py's files). Only on phones that can run it. Then where it runs:
// the GPU once it passed its check on the phone (automatic), the CPU, or the GPU
// whenever it gives the right words; and what that check found. Its size goes by the
// phone's memory (q4_0 below 8 GB; Turbo.variant): shown, not chosen. Then
// accuracy or speed: beam search where the GPU runs, or greedy (builds that don't
// say which: not shown).
const PHONE_MODELS = { q8_0: 875, q4_0: 474 };
const PROCESSORS = ["auto", "cpu", "gpu"];
const DECODINGS = ["accurate", "fast"];

async function phoneModel(host, onModel) {
  const { el } = host;
  let current;
  try {
    current = await host.onDeviceModel?.();
  } catch {
    current = null;
  }
  if (!current) return host.canBenchmark?.() ? benchmarkLinks(host) : null;
  const shown = PHONE_MODELS[current.model] ? current.model : "q8_0";
  const model = el("span", { text: tr(`phoneModel_${shown}`, { megabytes: PHONE_MODELS[shown] }) });
  const processor = el("select", { class: "tr-select", "aria-label": tr("phoneProcessorTitle") },
    PROCESSORS.map((value) => el("option", { value, text: tr(`phoneProcessor_${value}`) })));
  const note = el("span", { class: "sub" });
  const gpuNote = el("span", { class: "sub" });
  const processorField = el("label", { class: "tr-field" }, [el("span", { text: tr("phoneProcessorTitle") }), processor, gpuNote]);
  const decoding = el("select", { class: "tr-select", "aria-label": tr("phoneDecodingTitle") },
    DECODINGS.map((value) => el("option", { value, text: tr(`phoneDecoding_${value}`) })));
  const decodingField = current.decoding
    ? el("label", { class: "tr-field" }, [el("span", { text: tr("phoneDecodingTitle") }), decoding, el("span", { class: "sub", text: tr("phoneDecodingNote") })])
    : null;
  const show = () => {
    processor.value = current.processor || "auto";
    decoding.value = current.decoding || "accurate";
    // Given up on here (too slow, or failing again and again): the small model transcribes.
    note.textContent = tr(current.off ? `phoneTurboOff_${current.off === "slow" ? "slow" : "failing"}`
      : current.ready ? "phoneModelTurboBody" : "phoneModelTurboDownload");
    const gpu = current.gpu;
    gpuNote.textContent = !gpu
      ? tr("phoneGpuUnchecked")
      : tr(`phoneGpu_${gpu.state}`, { name: gpu.name ? `(${gpu.name})` : "", cpu: gpu.cpuSeconds?.toFixed(1), gpu: gpu.gpuSeconds?.toFixed(1) });
  };
  const choose = (options) => async () => {
    processor.disabled = decoding.disabled = true;
    try {
      current = await host.onDeviceModel(options());
    } catch {
      host.toast(tr("errorInternalServer"));
    } finally {
      processor.disabled = decoding.disabled = false;
      show();
      onModel?.();
    }
  };
  processor.addEventListener("change", choose(() => ({ processor: processor.value })));
  decoding.addEventListener("change", choose(() => ({ decoding: decoding.value })));
  show();
  return el("div", { class: "stack" }, [
    el("label", { class: "tr-field" }, [el("span", { text: tr("phoneModelTitle") }), model, note]),
    processorField,
    ...(decodingField ? [decodingField] : []),
    benchmarkLinks(host),
  ]);
}

// How fast this phone (or computer, in its browser) transcribes, and how it does
// among others: on phones that run Turbo for the speed test only too (not one it is
// known on: a Galaxy S23 or later, or a phone with their processors), and in a
// browser that runs Turbo on its GPU.
function benchmarkLinks({ el }) {
  const computer = !self.Capacitor?.isNativePlatform?.();
  return el("div", { class: "row" }, [
    el("a", { class: "btn", href: computer ? "/lab/#computer-bench" : "/lab/#phone-bench", text: tr(computer ? "computerBenchmark" : "phoneBenchmark") }),
    el("a", { class: "btn quiet", href: "/bench/", text: tr("devicesLeaderboard") }),
  ]);
}
