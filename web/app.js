import { LOCALES, detectLocale, hebrewScript, localized, locale, setLocale, t } from "./i18n.js";
import { ApiError, createCommunicator, pushSupported } from "./client/communicator.js";
import * as transcribeApi from "./transcription/api.js";
import * as transcription from "./transcription/view.js";
import * as live from "./transcription/live-view.js";
import * as device from "./transcription/device.js";
import * as turbo from "./transcription/local/turbo.js";
import * as folder from "./transcription/folder.js";
import * as transcriptionSettings from "./transcription/settings.js";
import * as watches from "./transcription/watches.js";
import { useBundledModel } from "./transcription/local/bundle.js";
import { createLibrary } from "./search/library.js";
import * as searchView from "./search/view.js";

const $ = (id) => document.getElementById(id);
const store = self.NotifierStore;
// Notifications, accounts and sources are Communicator's: this app is one of
// its clients, calling its API from this origin (see client/communicator.js).
// Its devices are registered as "app" so Communicator can tell them apart.
// The account is a Google account, held as the app's own session (see appToken):
// chosen on the phone in the installed app, signed in with Google on this site in
// a browser. Every call carries it; no cookie of Communicator's is used.
const config = self.IVRIT_CONFIG;
const inShell = Boolean(self.Capacitor?.isNativePlatform?.());
const communicator = createCommunicator({
  base: config.communicator,
  client: "app",
  store,
  token: () => appToken(),
});

// The native shell (Capacitor) when this page runs inside the installed app,
// null in a browser. Inside the app, notifications come through Firebase and
// native code instead of web push, sign-in is Google's on the phone, and the
// app knows its own notification settings.
//
// The page is loaded from app.ivrit.ai, so it gets only the bridge Capacitor
// injects (no @capacitor/core, and so no registerPlugin): plugin calls go
// through its two primitives, nativePromise and addListener.
const capacitor = self.Capacitor;

function nativePlugin(name) {
  return new Proxy(
    {},
    {
      get: (_, method) =>
        method === "addListener"
          ? (event, callback) => Promise.resolve(capacitor.addListener(name, event, callback))
          : (options = {}) => capacitor.nativePromise(name, method, options),
    }
  );
}

// A phone's browser: the speed test and Turbo are the app's there.
const phoneBrowser = !inShell && (navigator.userAgentData?.mobile ?? /Android|iPhone|iPad|Mobile/.test(navigator.userAgent));
const shell = inShell
  ? { ivrit: nativePlugin("IvritNative"), app: nativePlugin("App"), browser: nativePlugin("Browser"), systemBars: nativePlugin("SystemBars") }
  : null;

// Google Analytics on the website only: the installed apps send nothing (their
// store listings say they have no analytics).
if (config.analytics && !inShell) {
  self.dataLayer = self.dataLayer || [];
  self.gtag = function gtag() {
    self.dataLayer.push(arguments);
  };
  self.gtag("js", new Date());
  self.gtag("config", config.analytics);
  document.head.append(Object.assign(document.createElement("script"), {
    async: true,
    src: `https://www.googletagmanager.com/gtag/js?id=${encodeURIComponent(config.analytics)}`,
  }));
}

// A native call that never answers must not hold up the page.
const withTimeout = (promise, ms, fallback) =>
  Promise.race([promise, new Promise((resolve) => setTimeout(() => resolve(fallback), ms))]);
const { api, post, patch, del } = communicator;
const RECONCILE_INTERVAL_MS = 6 * 60 * 60 * 1000;

const state = {
  me: null,
  view: "inbox",
  messages: [],
  filter: "all",
  query: "",
  expanded: new Set(),
  catalog: { sources: [], subscriptions: [] },
};

// ---------------------------------------------------------------- helpers

function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "style") node.setAttribute("style", value);
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && typeof value !== "string") node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of [].concat(children)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child);
  }
  return node;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "i");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

let toastTimer;
function toast(message, action) {
  const box = $("toast");
  $("toast-text").textContent = message;
  const button = $("toast-action");
  button.hidden = !action;
  if (action) {
    button.textContent = action.label;
    button.onclick = () => {
      box.hidden = true;
      action.run();
    };
  }
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (box.hidden = true), action ? 6000 : 3500);
}

function ask(message, { ok = t("continue"), danger = false, cancel = true } = {}) {
  const dialog = $("confirm");
  $("confirm-text").textContent = message;
  // Without cancel: a notice, its one button to close it.
  dialog.querySelector('button[value="no"]').hidden = !cancel;
  const button = $("confirm-ok");
  button.textContent = ok;
  button.className = `btn ${danger ? "danger" : "primary"}`;
  // Not the last answer: dismissing this one (Esc, back) is a no.
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise((resolve) =>
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "yes"), { once: true })
  );
}

// Stable per-name colour for sources without a logo.
function hue(name) {
  let h = 0;
  for (const c of name) h = (h * 31 + c.codePointAt(0)) % 360;
  return h;
}

function sourceOf(message) {
  return state.catalog.sources.find((s) => s.id === message.source_id) ?? null;
}

function sourceName(message) {
  const source = sourceOf(message);
  return source ? localized(source, "name") : message.source;
}

// ---------------------------------------------------------------- search

// Search across everything: transcripts in My files, clips, and these messages
// (web/search/). Its own screen, opened from the inbox's search field and from My
// files; back returns where it was opened from.
const library = createLibrary({
  sourceName: (sourceId, source) => sourceName({ source_id: sourceId, source }),
  onChange: () => searchView.changed(),
});
let searchFrom = "inbox";

async function openSearch({ query = "", where = [] } = {}) {
  if (state.view !== "search") searchFrom = state.view;
  // My files kept on the device: searched from there.
  if (transcribeApi.isDevice()) library.setDeviceDocs(await device.searchDocs().catch(() => []));
  showView("search");
  searchView.open($("view-search"), { query, where });
}

searchView.init({
  el,
  icon,
  t,
  locale: () => locale(),
  sourceName: (sourceId) => (sourceId ? sourceName({ source_id: sourceId, source: "" }) : ""),
  back: () => showView(searchFrom),
  openMessage: (id) => (location.hash = `#m/${encodeURIComponent(id)}`),
  async openTranscript(id, folder, at) {
    showView("transcribe");
    if (await showFiles()) transcription.openResults(id, folder, at);
  },
  async openClip(id, title) {
    const res = await fetch(`/appdata/clips/${encodeURIComponent(id)}`, { credentials: "same-origin" }).catch(() => null);
    if (!res?.ok) return toast(t("clipNotFound"));
    const clip = await res.json();
    transcriptionHost.sheet.open(clip.title || title || t("untitled"), el("p", { class: "search-clip", dir: "auto", text: clip.text || "" }));
  },
}, library);

function avatar({ icon: src, name }, big = false) {
  const cls = `avatar${big ? " big" : ""}`;
  if (src) return el("img", { class: cls, src, alt: "", loading: "lazy" });
  const letter = [...(name || "?").trim()][0]?.toUpperCase() ?? "?";
  return el("span", { class: `${cls} mono`, style: `--hue:${hue(name || "?")}`, text: letter });
}

// WhatsApp's official glyph, as issued: on its own, not in the avatar's box.
function whatsappGlyph(alt) {
  return el("img", { class: "avatar glyph", src: "/icons/whatsapp-glyph-2026.svg", alt, loading: "lazy" });
}

function messageAvatar(message) {
  // The app's own transcriptions: WhatsApp's mark for a recording shared from
  // WhatsApp, the app's for any other.
  if (isAppMessage(message)) {
    return message.source_id === WHATSAPP_SOURCE ? whatsappGlyph("WhatsApp") : avatar({ icon: "/icons/icon-192.png", name: "ivrit.ai" });
  }
  const source = sourceOf(message);
  return avatar({ icon: source?.icon, name: sourceName(message) });
}

const DAY_MS = 86_400_000;

function formatters() {
  const tag = hebrewScript(locale()) ? "he-IL" : undefined;
  return {
    day: new Intl.DateTimeFormat(tag, { weekday: "long", day: "numeric", month: "long" }),
    dayYear: new Intl.DateTimeFormat(tag, { day: "numeric", month: "long", year: "numeric" }),
    clock: new Intl.DateTimeFormat(tag, { hour: "2-digit", minute: "2-digit" }),
    date: new Intl.DateTimeFormat(tag, { dateStyle: "medium" }),
  };
}

function dayLabel(ms) {
  const midnight = new Date().setHours(0, 0, 0, 0);
  if (ms >= midnight) return t("today");
  if (ms >= midnight - DAY_MS) return t("yesterday");
  const f = formatters();
  return new Date(ms).getFullYear() === new Date().getFullYear() ? f.day.format(ms) : f.dayYear.format(ms);
}

function relativeTime(ms) {
  const seconds = (Date.now() - ms) / 1000;
  if (seconds < 60) return t("justNow");
  if (seconds < 3600) return t("minutesAgo", Math.floor(seconds / 60));
  if (seconds < 6 * 3600) return t("hoursAgo", Math.floor(seconds / 3600));
  return formatters().clock.format(ms);
}

function whenever(iso) {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Date.now() - ms < DAY_MS ? relativeTime(ms) : formatters().date.format(ms);
}

// ---------------------------------------------------------------- push

// Where notifications come from: web push in a browser, Firebase in the app.
// The rest of the page asks this, never the browser directly.
let nativeStatus = null;
// Whether the device's own transcripts come with speakers (its Turbo model, not the
// small one), as it last said (transcriptionHost.onDeviceModel).
let deviceSpeakers = false;
const notify = shell
  ? {
      supported: () => nativeStatus?.available !== false,
      permission: () => nativeStatus?.permission ?? "default",
      // Only the app can see this: allowed, but its channel was turned down so
      // messages wait silently in the list.
      popupOff: () => nativeStatus?.permission === "granted" && nativeStatus.popup === false,
      async refresh() {
        nativeStatus = await withTimeout(
          shell.ivrit.notificationStatus().catch(() => ({ available: false })),
          3000,
          { available: false }
        );
      },
      async request() {
        nativeStatus = await shell.ivrit.requestPermission();
        return nativeStatus.permission;
      },
      async register() {
        const reg = await shell.ivrit.pushRegistration();
        return communicator.registerNativeDevice({
          // Builds from before the iPhone app name no transport: Firebase.
          transport: reg.transport ?? "fcm",
          token: reg.token,
          key: reg.key,
          oldToken: reg.previousToken,
          environment: reg.environment,
          label: nativeStatus?.platform === "ios" ? "ivrit.ai · iPhone" : "ivrit.ai · Android",
        });
      },
    }
  : // In a browser: web push, through Communicator, to this browser while it runs
    // (the site is not installed, so iPhones and iPads, which push only to
    // installed sites, have none).
    {
      supported: pushSupported,
      permission: () => (pushSupported() ? Notification.permission : "unsupported"),
      popupOff: () => false,
      async refresh() {},
      request: () => Notification.requestPermission(),
      register: () => communicator.registerDevice(),
    };

const registerThisDevice = () => notify.register();

// The safety net that works everywhere: Chrome has never shipped
// pushsubscriptionchange, so re-upserting on open keeps endpoints fresh.
async function reconcile() {
  if (!notify.supported() || notify.permission() !== "granted") return;
  const last = Number(localStorage.getItem("reconciled_at") ?? 0);
  if (Date.now() - last < RECONCILE_INTERVAL_MS) return;
  try {
    await registerThisDevice();
    state.pushFailed = false;
  } catch {
    state.pushFailed = true;
  }
}

// The phone's own question, straight away (only the app has notifications).
// Resolves to what happened: "granted" once this device is registered,
// "dismissed" when the user closed the phone's dialog, "settings" when the
// phone would not ask and its settings were opened instead (not when unasked:
// the app's own first question), or the trouble that stopped it (see
// notificationTrouble).
async function enableNotifications({ unasked = false } = {}) {
  // What the phone says, to the log (as the lab's reports are): when it will
  // not ask, nothing on the screen says why.
  const report = (stage, body) =>
    fetch(`/lab/report?kind=notify-${stage}`, { method: "POST", body: JSON.stringify({ status: nativeStatus, unasked, ...body }) }).catch(() => {});
  // As the phone has it now: it may have been changed in its settings unseen.
  await notify.refresh();
  report("press");
  if (!notify.supported()) return troubleWithoutPush();
  if (notify.permission() === "denied") return "denied";
  if (notify.permission() !== "granted") {
    const asked = Date.now();
    const permission = await notify.request().catch((err) => `error: ${err?.message || err}`);
    report("ask", { permission, ms: Date.now() - asked });
    if (permission === "denied") return "denied";
    if (permission !== "granted") {
      // Answered at once, no dialog shown: the phone will not ask (it was
      // turned down before), so its settings are where they are turned on.
      if (shell && Date.now() - asked < 700 && !unasked) {
        state.inNotificationSettings = true;
        shell.ivrit.openNotificationSettings().catch(() => {});
        return "settings";
      }
      return "dismissed";
    }
  }
  try {
    await registerThisDevice();
    state.pushFailed = false;
    toast(t("registered"));
    return "granted";
  } catch {
    // Allowed, yet no push token: no Google Play services, or the push service
    // is down.
    state.pushFailed = true;
    return "failed";
  }
}

// Asked once, when there is first something to tell the user about: a
// transcription sent, a service linked. Never in the way of either; after that,
// Settings has the switch.
async function askNotificationsOnce() {
  if (!shell || !notify.supported() || notify.permission() !== "default") return;
  try {
    if (localStorage.getItem("notify_asked")) return;
    localStorage.setItem("notify_asked", "1");
  } catch {
    return;
  }
  await enableNotifications({ unasked: true });
  if (state.view === "settings") renderPermission();
}

// The phone does not get the Turbo model for its own transcription (it cannot run
// it, or gave it up as too slow or failing: nativeStatus.turbo): once for each
// reason, say so and why. Not while another dialog is open.
async function tellNoTurboOnce() {
  const turbo = nativeStatus?.turbo;
  if (!shell || !turbo || turbo.offered || $("confirm").open || $("sheet").open) return false;
  const key = `no_turbo_told_${turbo.why}`;
  try {
    if (localStorage.getItem(key)) return false;
    localStorage.setItem(key, "1");
  } catch {
    return false;
  }
  await ask(t("noTurbo", turbo.why), { ok: t("gotIt"), cancel: false });
  return true;
}

// The Android app could not ask for notifications before build 234 (R8 had
// broken Capacitor's permission lookup). Opened updated, by someone it asked
// then in vain: once, say they work now, and ask.
const ASKS_FROM_BUILD = 234;
async function announceNotifications() {
  if (!shell || nativeStatus?.platform !== "android" || !state.me) return false;
  try {
    if (!localStorage.getItem("notify_asked") || localStorage.getItem("notify_announced")) return false;
  } catch {
    return false;
  }
  const info = await withTimeout(shell.app.getInfo().catch(() => null), 2000, null);
  if (!(Number(info?.build) >= ASKS_FROM_BUILD)) return false;
  localStorage.setItem("notify_announced", "1");
  if (notify.permission() === "granted") {
    // Allowed in the phone's settings meanwhile: only this device's registration was missing.
    await enableNotifications();
    return false;
  }
  if (notify.permission() !== "default") return false;
  if (!(await ask(t("notifyNowWork"), { ok: t("enable") }))) return true;
  await enableNotifications();
  if (state.view === "settings") renderPermission();
  return true;
}

// ---------------------------------------------------------------- links in text

// Addresses in a message's text, live: with their scheme, from www., or a bare domain
// of the usual endings (ivrit.ai/news), never the domain of an email address. A
// link to this site opens here; any other opens outside (in the app, in the phone's
// browser: see below). clicked() is told first.
const URL_IN_TEXT =
  /(?<![@\w.\/])(?:(?:https?:\/\/|www\.)[^\s<>"']*[^\s<>"'.,;:!?)\]]|[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.(?:ai|com|org|net|io|il)\b(?:\/[^\s<>"']*[^\s<>"'.,;:!?)\]])?)/gi;

function linkTo(text, clicked) {
  const href = /^https?:\/\//i.test(text) ? text : `https://${text}`;
  if (ownLink(href)) {
    return el("a", { href, text, dir: "ltr", onclick: (event) => {
      event.preventDefault();
      event.stopPropagation();
      clicked();
      if ($("broadcast").open) $("broadcast").close();
      openOwnLink(href);
    } });
  }
  return el("a", { href, text, dir: "ltr", target: "_blank", rel: "noopener noreferrer", onclick: (event) => {
    event.stopPropagation();
    clicked();
    openOutside(event);
  } });
}

function withLinks(text, clicked) {
  const nodes = [];
  let at = 0;
  for (const match of text.matchAll(URL_IN_TEXT)) {
    if (match.index > at) nodes.push(document.createTextNode(text.slice(at, match.index)));
    nodes.push(linkTo(match[0], clicked));
    at = match.index + match[0].length;
  }
  if (at < text.length) nodes.push(document.createTextNode(text.slice(at)));
  return nodes;
}

// In the app, a link that leaves this site opens in the phone's browser (Capacitor's
// Browser): the WebView would not open target=_blank itself. Every such link in the
// app, from wherever its click comes.
function openOutside(event) {
  const a = event.target.closest?.("a[href]");
  if (!shell || !a || event.defaultPrevented) return;
  const url = new URL(a.href, location.href);
  if (url.origin === location.origin || !/^https?:$/.test(url.protocol)) return;
  event.preventDefault();
  shell.browser.open({ url: url.href }).catch(() => {});
}
if (shell) document.addEventListener("click", openOutside);

// ---------------------------------------------------------------- broadcasts

// The admins' one-time messages to everyone with notifications on (Communicator's
// broadcasts, kept 14 days): each shows once, as a pop-up, whenever the app is open
// next - a notification brought it or not - and is marked read when closed; tapping
// its notification shows it again. Links in its text work, and a click on one is
// reported too; the admins see all three counted.

function popUp(broadcast) {
  const dialog = $("broadcast");
  const clicked = () => post(`/api/broadcasts/${encodeURIComponent(broadcast.id)}/click`).catch(() => {});
  $("broadcast-title").textContent = broadcast.title;
  $("broadcast-body").replaceChildren(...withLinks(broadcast.body || "", clicked));
  dialog.showModal();
  return new Promise((resolve) => dialog.addEventListener("close", resolve, { once: true }));
}

// Shows what is waiting, one after another; true if anything was (or is being shown,
// so nothing else asks meanwhile). Not over another dialog: it waits for the next time.
let broadcastsShowing = false;
async function showBroadcasts() {
  if (broadcastsShowing) return true;
  if (!state.me || state.me.offline || $("confirm").open || $("sheet").open) return false;
  broadcastsShowing = true;
  try {
    const waiting = await api("/api/broadcasts/pending").catch(() => []);
    for (const broadcast of waiting ?? []) {
      await popUp(broadcast);
      await post(`/api/broadcasts/${encodeURIComponent(broadcast.id)}/read`).catch(() => {});
    }
    return Boolean(waiting?.length);
  } finally {
    broadcastsShowing = false;
  }
}

// Its notification tapped (the message's id): that broadcast's pop-up, read before or
// not. Not awaited by the opening: it shows while the app goes on starting.
async function showTappedBroadcast(notificationId) {
  if (broadcastsShowing) return;
  broadcastsShowing = true;
  try {
    const broadcast = await api(`/api/broadcasts/for/${encodeURIComponent(notificationId)}`);
    if ($("confirm").open || $("sheet").open) return;
    await popUp(broadcast);
    await post(`/api/broadcasts/${encodeURIComponent(broadcast.id)}/read`).catch(() => {});
  } catch {
    // Not a broadcast after all, or gone: the inbox shows the message.
  } finally {
    broadcastsShowing = false;
  }
}

// The Android app's opens (server/usage.py), counted here for builds that do not count
// them themselves: from "usage" in their features on, the app counts its opens and
// notifications natively (Usage.java) and sends them on its own. An open is a start,
// or a return after half an hour away; a shorter one is the same visit.
const VISIT_GAP_MS = 30 * 60 * 1000;
async function countOpens() {
  if (!shell || nativeStatus?.platform !== "android") return;
  let install;
  try {
    install = localStorage.getItem("usage_install");
  } catch {
    return;
  }
  // The app counts for itself, under the id this page counted under, if it did.
  if (nativeStatus.features?.includes("usage")) return shell.ivrit.usage({ install: install ?? undefined }).catch(() => {});
  install ??= crypto.randomUUID();
  try {
    localStorage.setItem("usage_install", install);
  } catch {
    return;
  }
  const info = await withTimeout(shell.app.getInfo().catch(() => null), 2000, null);
  const version = info ? `${info.version} (${info.build})` : null;
  const opened = () => fetch("/usage", {
    method: "POST",
    credentials: "same-origin",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ install, platform: "android", version, events: [{ kind: "open", at: Date.now() }] }),
  }).catch(() => {});
  let away = null;
  shell.app.addListener("pause", () => (away = Date.now()));
  shell.app.addListener("resume", () => {
    if (away !== null && Date.now() - away >= VISIT_GAP_MS) opened();
    away = null;
  });
  opened();
}

// ---------------------------------------------------------------- notification trouble

function platform() {
  const ua = navigator.userAgent;
  const ios = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  const os = ios ? "ios" : /Android/.test(ua) ? "android" : /Mac OS X/.test(ua) ? "mac" : "desktop";
  const browser = navigator.brave
    ? "brave"
    : /SamsungBrowser/.test(ua)
      ? "samsung"
      : /Edg\//.test(ua)
        ? "edge"
        : /Firefox\/|FxiOS/.test(ua)
          ? "firefox"
          : /Chrome\/|CriOS/.test(ua)
            ? "chrome"
            : /Safari\//.test(ua)
              ? "safari"
              : "other";
  return { os, browser };
}

function troubleWithoutPush() {
  return "unsupported";
}

// Why notifications cannot reach this device, or null when nothing is known to
// be wrong. "default" (never asked) is not trouble: it is a question to ask.
function notificationTrouble() {
  if (!notify.supported()) return troubleWithoutPush();
  if (notify.permission() === "denied") return "denied";
  if (notify.permission() === "granted" && state.pushFailed) return "failed";
  if (notify.popupOff()) return "nopopup";
  return null;
}

function helpSteps(trouble) {
  if (shell) {
    const ios = nativeStatus?.platform === "ios" && trouble !== "failed" ? "Ios" : "";
    return t(`${trouble === "nopopup" ? "helpAppPopup" : trouble === "denied" ? "helpAppDenied" : "helpAppFailed"}${ios}`);
  }
  const { os, browser } = platform();
  const host = location.host;
  if (trouble === "failed") return browser === "brave" ? t("helpBrave") : t("helpFailed");
  if (trouble === "unsupported") return t(os === "ios" ? "helpIosBrowser" : "helpFailed");
  if (os === "android") return browser === "samsung" ? t("helpSamsung", host) : t("helpAndroid", host);
  if (browser === "firefox") return t("helpFirefox", host);
  if (browser === "safari") return t("helpSafari", host);
  if (["chrome", "edge", "brave"].includes(browser)) return t("helpChromium", host);
  return t("helpGeneric");
}

// Steps for this phone or browser, and what to do once they are done.
function helpPanel(trouble, { retry } = {}) {
  const actions = [];
  // In the app, the right settings screen is one tap away.
  if (shell && (trouble === "denied" || trouble === "nopopup")) {
    actions.push(
      el("button", { class: "btn primary", type: "button", text: t("openSettings"), onclick: () => shell.ivrit.openNotificationSettings() })
    );
  }
  if (retry && trouble !== "unsupported" && trouble !== "nopopup") {
    actions.push(el("button", { class: "btn primary", type: "button", text: t("helpRetry"), onclick: retry }));
  }
  return el("div", { class: "help" }, [
    el("h3", { text: t(shell ? `helpTitle_${trouble}` : `helpBrowserTitle_${trouble}`) }),
    el("p", { class: "muted", text: t(trouble === "nopopup" ? "helpLeadPopup" : shell ? "helpLead" : "helpBrowserLead") }),
    el("ol", {}, helpSteps(trouble).map((step) => el("li", { text: step }))),
    !shell && trouble === "denied" ? el("p", { class: "hint", text: t("helpSystem") }) : null,
    actions.length ? el("div", { class: "row" }, actions) : null,
  ]);
}

// Permission changes (the user fixing it in site settings) re-render whatever
// is showing, where the browser reports them.
if (!shell) {
  navigator.permissions
    ?.query({ name: "notifications" })
    .then((status) => {
      status.onchange = () => {
        if (state.me && state.view === "settings") renderPermission();
      };
    })
    .catch(() => {});
}

// "I've allowed them": look again, and carry on if they were.
async function recheckNotifications() {
  await notify.refresh();
  if (notify.supported() && notify.permission() === "default") return enableNotifications();
  const trouble = notificationTrouble();
  if (trouble === "denied") {
    toast(t("stillBlocked"));
    return trouble;
  }
  return enableNotifications();
}

// ---------------------------------------------------------------- sync

const sync = () => communicator.sync();

async function refreshCatalog() {
  try {
    const catalog = await api("/api/sources");
    // Logos are served by Communicator, as paths on its own origin.
    for (const source of catalog.sources) if (source.icon) source.icon = new URL(source.icon, config.communicator).href;
    state.catalog = catalog;
    await store.setMeta("catalog", state.catalog);
  } catch {
    state.catalog = (await store.getMeta("catalog")) ?? state.catalog;
  }
}

async function loadMessages() {
  state.messages = await store.all();
  library.setMessages(state.messages);
  searchView.changed();
  saveClips();
  const unread = state.messages.filter((m) => !m.read).length;
  $("unread-badge").hidden = !unread;
  $("unread-badge").textContent = unread > 99 ? "99+" : String(unread);
  store.updateBadge().catch(() => {});
  announceArrivals();
}

// Messages are not the main screen: one that arrives while the app is open
// elsewhere (transcribing, searching) pops up, with a way to open it.
let seenMessages = null;
function announceArrivals() {
  const fresh = seenMessages
    ? state.messages.filter((m) => !seenMessages.has(m.id) && !m.read && m.kind !== "pending")
    : [];
  seenMessages = new Set(state.messages.map((m) => m.id));
  if (!fresh.length || state.view === "inbox" || document.hidden) return;
  const m = fresh[0];
  const what = m.title || (m.body ?? "").replace(/\s+/g, " ").slice(0, 80);
  toast(fresh.length > 1 ? t("newMessages", fresh.length) : `${sourceName(m)}: ${what}`, {
    label: t("openHere"),
    run: () => (location.hash = `#m/${encodeURIComponent(m.id)}`),
  });
}

async function refreshInbox({ fromServer = true } = {}) {
  if (fromServer) {
    try {
      await sync();
    } catch (err) {
      if (err instanceof TypeError) toast(t("offline"));
    }
  }
  await loadMessages();
  if (state.view === "inbox") renderInbox();
}

// ---------------------------------------------------------------- inbox

function filterKey(m) {
  if (isAppMessage(m)) return `s:${APP_SOURCE}`;
  return m.source_id ? `s:${m.source_id}` : `p:${m.source}`;
}

function renderChips() {
  const seen = new Map();
  for (const m of state.messages) if (!seen.has(filterKey(m))) seen.set(filterKey(m), m);
  const box = $("chips");
  if (seen.size < 2) {
    box.replaceChildren();
    state.filter = "all";
    return;
  }
  const chip = (key, label, lead) =>
    el(
      "button",
      {
        class: "chip",
        type: "button",
        role: "tab",
        "aria-selected": String(state.filter === key),
        onclick: () => {
          state.filter = key;
          renderInbox();
        },
      },
      [lead, el("span", { text: label })]
    );
  box.replaceChildren(
    chip("all", t("all")),
    ...[...seen].map(([key, m]) => chip(key, sourceName(m), messageAvatar(m)))
  );
}

function visibleMessages() {
  const q = state.query.trim().toLowerCase();
  return state.messages.filter((m) => {
    if (state.filter !== "all" && filterKey(m) !== state.filter) return false;
    if (!q) return true;
    return [m.title, m.body, m.subtitle, sourceName(m)].some((v) => v?.toLowerCase().includes(q));
  });
}

function messageText(m) {
  return [m.title, m.body].filter(Boolean).join("\n\n");
}

function renderMessage(m, index) {
  const expanded = state.expanded.has(m.id);
  const body = m.body
    ? el("div", {
        class: `msg-body${expanded ? "" : " clamp"}${m.kind === "pending" ? " pending" : ""}`,
        dir: "auto",
        lang: m.lang ?? undefined,
        onclick: () => toggle(m),
      }, withLinks(m.body, () => read([m.id])))
    : null;
  const more = el("button", { class: "act more", type: "button", hidden: true, text: expanded ? t("showLess") : t("showMore"), onclick: () => toggle(m) });

  const actions = el("div", { class: "msg-actions" }, [
    more,
    el("span", { class: "spacer" }),
    m.url && ownLink(m.url)
      ? el("a", {
          class: "act",
          href: m.url,
          onclick: (event) => {
            event.preventDefault();
            read([m.id]);
            openOwnLink(m.url);
          },
        }, [icon("chevron"), el("span", { text: t("openHere") })])
      : m.url
        ? el("a", { class: "act", href: m.url, target: "_blank", rel: "noopener noreferrer", onclick: () => read([m.id]) }, [icon("external"), el("span", { text: t("openLink") })])
        : null,
    el("button", { class: "act", type: "button", "aria-label": t("copy"), onclick: () => copy(m) }, [icon("copy"), el("span", { text: t("copy") })]),
    navigator.share
      ? el("button", { class: "act", type: "button", "aria-label": t("share"), onclick: () => share(m) }, [icon("share")])
      : null,
    el("button", { class: "act", type: "button", "aria-label": t("delete"), onclick: () => remove(m) }, [icon("trash")]),
  ]);

  const node = el("article", { class: `msg${m.read ? "" : " unread"}`, id: `m-${m.id}`, style: `--i:${Math.min(index, 12)}` }, [
    messageAvatar(m),
    el("div", { class: "msg-main" }, [
      el("div", { class: "msg-head" }, [
        el("span", { class: "msg-source", text: sourceName(m) }),
        m.subtitle ? el("span", { dir: "auto", text: m.subtitle }) : null,
        el("time", { datetime: new Date(m.created_at).toISOString(), title: new Date(m.created_at).toLocaleString(), text: relativeTime(m.created_at) }),
      ]),
      m.title ? el("h3", { class: "msg-title", dir: "auto", text: m.title }) : null,
      body,
      m.partial ? el("div", { class: "partial-note", text: t("loadingFull") }) : null,
      actions,
    ]),
  ]);

  // Only offer "show more" when the clamp actually hid something.
  if (body) {
    requestAnimationFrame(() => {
      more.hidden = !expanded && body.scrollHeight <= body.clientHeight + 2;
    });
  }
  return node;
}

// What the inbox last drew. Loading redraws it several times (the phone's copy,
// then the sources, the server's messages, Eliezer's jobs); an unchanged inbox
// is left alone, so it does not flicker, and cards slide in only the first time.
let drawnInbox = null;

function inboxSignature(list, card) {
  return JSON.stringify([
    locale(),
    state.filter,
    state.query,
    [...state.expanded],
    state.catalog.sources.map((s) => [s.id, s.icon, s.name, s.name_he]),
    card,
    list.map((m) => [m.id, m.read, m.kind, m.title, m.subtitle, m.body, m.partial, m.source_id]),
  ]);
}

function renderInbox() {
  renderChips();
  const feed = $("feed");
  const list = visibleMessages();
  $("mark-all").hidden = !state.messages.some((m) => !m.read);
  const shares = whatsappShares();
  // The WhatsApp card: null when it is not shown, else the shares it counts.
  const card = linkCardWanted(shares) ? shares : null;
  const signature = inboxSignature(list, card);
  // Relative times ("3 min ago") still move on, so a redraw is due at least
  // once a minute even when nothing else changed.
  if (signature === drawnInbox?.signature && Date.now() - drawnInbox.at < 60_000) return;
  if (drawnInbox) feed.classList.add("settled");
  drawnInbox = { signature, at: Date.now() };
  $("link-card").replaceChildren(card === null ? "" : linkCard(card));

  if (!state.messages.length) {
    feed.replaceChildren(
      el("div", { class: "empty" }, [
        el("div", { class: "empty-art" }, [el("span"), el("span")]),
        el("h3", { text: t("emptyTitle") }),
        el("p", { text: t("emptyBody") }),
        el("button", { class: "btn primary", type: "button", onclick: linkWhatsapp }, [icon("sources"), el("span", { text: t("linkWhatsapp") })]),
      ])
    );
    return;
  }
  if (!list.length) {
    feed.replaceChildren(el("p", { class: "empty muted", text: t("noMatches") }));
    return;
  }

  const nodes = [];
  let day = null;
  list.forEach((m, i) => {
    const label = dayLabel(m.created_at);
    if (label !== day) {
      day = label;
      nodes.push(el("div", { class: "day", text: label }));
    }
    nodes.push(renderMessage(m, i));
  });
  feed.replaceChildren(...nodes);
}

async function read(ids) {
  const unread = ids.filter((id) => state.messages.find((m) => m.id === id && !m.read));
  if (!unread.length) return;
  await store.markRead(unread);
  for (const m of state.messages) if (unread.includes(m.id)) m.read = true;
  await loadMessages();
  for (const id of unread) $(`m-${id}`)?.classList.remove("unread");
  $("mark-all").hidden = !state.messages.some((m) => !m.read);
}

function toggle(m) {
  if (state.expanded.has(m.id)) state.expanded.delete(m.id);
  else state.expanded.add(m.id);
  read([m.id]);
  const node = $(`m-${m.id}`);
  node?.replaceWith(renderMessage({ ...m, read: true }, 0));
}

async function copy(m) {
  try {
    await navigator.clipboard.writeText(messageText(m));
    toast(t("copied"));
    read([m.id]);
  } catch (err) {
    toast(t("error", err.message));
  }
}

async function share(m) {
  try {
    await navigator.share({ title: sourceName(m), text: messageText(m) });
    read([m.id]);
  } catch {
    // Dismissing the share sheet is not an error worth reporting.
  }
}

async function remove(m) {
  const node = $(`m-${m.id}`);
  node?.remove();
  await store.remove([m.id]);
  await loadMessages();
  renderInbox();
  toast(t("deleted"), {
    label: t("undo"),
    run: async () => {
      await store.restore(m);
      await loadMessages();
      renderInbox();
    },
  });
}

// A link to this site (the server's "transcript ready" points at #t/<id>): opened
// here, in the Transcribe view, rather than in a new tab.
function ownLink(href) {
  try {
    return new URL(href, location.href).origin === location.origin;
  } catch {
    return false;
  }
}

// A shared file's link (/s/<code>, transcription/shared.js) is the app's address
// #s/<code>: every screen of the app has its address in the hash.
function ownLinkHash(target) {
  const code = target.pathname.match(/^\/s\/([A-Za-z0-9_-]+)\/?$/);
  return code ? `#s/${code[1]}` : target.hash;
}

async function openOwnLink(href) {
  const target = new URL(href, location.href);
  // A transcript's link by ?results= is read as the page starts: start there.
  if (target.search && target.search !== location.search) return location.assign(target.href);
  if (settingsHash(target.hash)) return openSettingsFromHash(target.hash);
  if (openLinkFromHash(target.hash)) return;
  location.hash = ownLinkHash(target) || "#transcribe";
  showView("transcribe");
}

// Settings, at a section of it: #settings/runpod, the user's own RunPod key (the
// server's "transcription failed" links there when the key is to blame).
const settingsHash = (hash) => /^#settings(\/[a-z]+)?$/.exec(hash || "");

function openSettingsAt(section, check) {
  if (section) transcriptionSettings.focus(section, check);
  showView("settings");
  if (!section) $("transcribe-settings-box")?.scrollIntoView({ block: "center", behavior: "smooth" });
}

function openSettingsFromHash(hash) {
  const match = settingsHash(hash);
  if (!match) return false;
  if (location.hash) history.replaceState(null, "", location.pathname + location.search);
  openSettingsAt(match[1]?.slice(1), Boolean(match[1]));
  return true;
}

// #link: linking WhatsApp (Eliezer's status page and its questions link to
// https://app.ivrit.ai/#link), in Messages.
function openLinkFromHash(hash) {
  if (hash !== "#link") return false;
  if (location.hash) history.replaceState(null, "", location.pathname + location.search);
  showView("inbox");
  linkWhatsapp();
  return true;
}

// #m/<id>: opened from a notification. A message that links to this site opens
// what it links to.
async function openFromHash() {
  const match = /^#m\/(.+)$/.exec(location.hash);
  if (!match) return;
  history.replaceState(null, "", location.pathname);
  const id = decodeURIComponent(match[1]);
  showView("inbox");
  if (!state.messages.some((m) => m.id === id)) await refreshInbox();
  state.filter = "all";
  state.query = "";
  $("search").value = "";
  const message = state.messages.find((m) => m.id === id);
  // A broadcast's, or one not synced yet that may be: its pop-up (else the inbox, as here).
  if (!message || message.kind === "broadcast") showTappedBroadcast(id);
  if (message?.url && ownLink(message.url)) {
    read([id]);
    return openOwnLink(message.url);
  }
  state.expanded.add(id);
  renderInbox();
  read([id]);
  const node = $(`m-${id}`);
  if (node) {
    node.scrollIntoView({ block: "start", behavior: "smooth" });
    node.classList.add("flash");
  }
}

// ---------------------------------------------------------------- sources

function subscriptionsOf(sourceId) {
  return state.catalog.subscriptions.filter((s) => s.source_id === sourceId);
}

// The app's own server messages the account with no link: not one to offer;
// nor is a source with no way to send it the code.
const linkable = (source) => source.linkable !== false && source.methods?.length !== 0;

// Sources is opened from Messages, or from Settings; back returns there.
let sourcesFrom = "inbox";

function openSources() {
  if (state.view !== "sources") sourcesFrom = state.view;
  showView("sources");
}

// A linked subscription (a WhatsApp number…): when it last sent, and a way to unlink it.
function subscriptionRow(source, sub) {
  return el("div", { class: "list-row" }, [
    el("div", { class: "grow" }, [
      el("div", { dir: "auto", text: sub.label || localized(source, "name") }),
      el("div", { class: "sub", text: sub.last_message_at ? t("lastMessage", whenever(sub.last_message_at)) : t("noMessagesYet") }),
    ]),
    el("button", { class: "btn quiet small", type: "button", text: t("unlink"), onclick: () => unlink(source, sub) }),
  ]);
}

function renderSources() {
  const box = $("sources");
  const sources = state.catalog.sources.filter(linkable);
  if (!sources.length) {
    box.replaceChildren(el("p", { class: "muted", text: t("noSources") }));
    return;
  }
  box.replaceChildren(
    ...sources.map((source) => {
      const subs = subscriptionsOf(source.id);
      const name = localized(source, "name");
      return el("div", { class: "card source-card" }, [
        el("div", { class: "source-top" }, [
          avatar({ icon: source.icon, name }, true),
          el("div", { class: "grow" }, [
            el("h3", {}, [
              el("span", { text: name }),
              subs.length ? el("span", { class: "tag ok" }, [icon("check"), el("span", { text: t("linked") })]) : null,
            ]),
            el("p", { text: localized(source, "description") }),
          ]),
        ]),
        subs.length ? el("div", { class: "subs" }, subs.map((sub) => subscriptionRow(source, sub))) : null,
        el("div", { class: "row" }, [
          el("button", { class: `btn ${subs.length ? "" : "primary"}`, type: "button", onclick: () => openLinkSheet(source) }, [
            icon(subs.length ? "plus" : "sources"),
            el("span", { text: subs.length ? t("linkAnother") : t("link") }),
          ]),
        ]),
      ]);
    })
  );
}

async function unlink(source, sub) {
  if (!(await ask(t("unlinkConfirm", localized(source, "name")), { ok: t("unlink"), danger: true }))) return;
  try {
    await del(`/api/subscriptions/${encodeURIComponent(sub.id)}`);
    toast(t("unlinked"));
    await refreshCatalog();
    renderLinks();
  } catch (err) {
    toast(t("error", err.message));
  }
}

// Whatever shows what is linked: Sources, Settings' WhatsApp, the card in Messages.
function renderLinks() {
  if (state.view === "sources") renderSources();
  if (state.view === "settings") renderWhatsapp();
  if (state.view === "inbox") renderInbox();
}

// ---------------------------------------------------------------- WhatsApp

// Eliezer, ivrit.ai's WhatsApp bot. With a WhatsApp number linked, Eliezer sends
// the transcripts of its voice messages here instead of to the WhatsApp chat: the
// card in Messages offers it, Settings has it first, and #link (from Eliezer's
// own pages) opens it.
const ELIEZER = "eliezer";

function eliezerSource() {
  const source = state.catalog.sources.find((s) => s.id === ELIEZER);
  return source && linkable(source) ? source : null;
}

function linkWhatsapp() {
  const source = eliezerSource();
  if (source) openLinkSheet(source);
  else openSources();
}

// Recordings shared into the app from WhatsApp: what linking would have brought here.
function whatsappShares() {
  return state.messages.filter((m) => m.source_id === WHATSAPP_SOURCE).length;
}

// "Not now" on the card, on this device: how many times, and the shares then.
// Once dismissed, it comes back once more if more recordings are shared from
// WhatsApp; dismissed twice, it is gone.
const LINK_CARD_KEY = "whatsapp_card_dismissed";

function linkCardDismissed() {
  try {
    return JSON.parse(localStorage.getItem(LINK_CARD_KEY));
  } catch {
    return null;
  }
}

// Not on an empty inbox: its own button links WhatsApp.
function linkCardWanted(shares) {
  if (!state.messages.length || !eliezerSource() || subscriptionsOf(ELIEZER).length) return false;
  const dismissed = linkCardDismissed();
  return !dismissed || (dismissed.times < 2 && shares > dismissed.shares);
}

function dismissLinkCard(shares) {
  try {
    localStorage.setItem(LINK_CARD_KEY, JSON.stringify({ times: (linkCardDismissed()?.times ?? 0) + 1, shares }));
  } catch {}
  renderInbox();
}

function linkCard(shares) {
  return el("div", { class: "card source-card link-card" }, [
    el("div", { class: "source-top" }, [
      whatsappGlyph(""),
      el("div", { class: "grow" }, [
        el("h3", { text: t("whatsappCardTitle") }),
        el("p", { text: shares ? t("whatsappCardShared", shares) : t("whatsappCardBody") }),
      ]),
    ]),
    el("div", { class: "row" }, [
      el("button", { class: "btn primary", type: "button", text: t("linkWhatsapp"), onclick: linkWhatsapp }),
      el("button", { class: "btn quiet", type: "button", text: t("notNow"), onclick: () => dismissLinkCard(shares) }),
    ]),
  ]);
}

// Settings' first section, where Eliezer can be linked: the numbers linked, or a
// way to link one; and the other services, in Sources.
function renderWhatsapp() {
  const source = eliezerSource();
  $("whatsapp-panel").hidden = !source;
  if (!source) return;
  const subs = subscriptionsOf(source.id);
  $("whatsapp-box").replaceChildren(
    el("p", { class: "muted", text: t(subs.length ? "whatsappLinkedBody" : "whatsappBody") }),
    subs.length ? el("div", { class: "subs" }, subs.map((sub) => subscriptionRow(source, sub))) : "",
    el("div", { class: "row" }, [
      subs.length
        ? el("button", { class: "btn", type: "button", onclick: linkWhatsapp }, [icon("plus"), el("span", { text: t("linkAnotherNumber") })])
        : el("button", { class: "btn primary", type: "button", onclick: linkWhatsapp }, [icon("sources"), el("span", { text: t("linkWhatsapp") })]),
    ]),
    el("button", { class: "btn quiet small more-sources", type: "button", onclick: openSources }, [el("span", { text: t("otherSources") }), icon("chevron")])
  );
}

// ---------------------------------------------------------------- link sheet

let sheetTimers = [];

function clearSheetTimers() {
  for (const timer of sheetTimers) clearTimeout(timer), clearInterval(timer);
  sheetTimers = [];
}

async function openLinkSheet(source) {
  const dialog = $("sheet");
  const name = localized(source, "name");
  // Eliezer is linked by a WhatsApp number: what the user links is WhatsApp.
  const whatsapp = source.id === ELIEZER;
  $("sheet-title").textContent = whatsapp ? t("linkWhatsapp") : t("sheetTitle", name);
  $("sheet-avatar").replaceChildren(whatsapp ? whatsappGlyph("") : avatar({ icon: source.icon, name }));
  // Never the last sheet's code, even for a moment: it is no longer good.
  $("sheet-body").replaceChildren();
  dialog.showModal();
  // Linking does not wait for notifications (messages land in the inbox either
  // way). A phone already allowed but never registered (or that lost it) is
  // registered quietly, so the link reaches it.
  if (notify.supported() && notify.permission() === "granted" && !localStorage.getItem("device_id")) {
    await registerThisDevice().catch(() => {});
  }
  mintCode(source);
}

function closeSheet() {
  clearSheetTimers();
  if ($("sheet").open) $("sheet").close();
}

async function mintCode(source) {
  clearSheetTimers();
  let link;
  try {
    link = await post("/api/links", { source_id: source.id });
  } catch (err) {
    $("sheet-body").replaceChildren(
      el("p", { class: "step-label", text: err.detail?.error === "too_many_subscriptions" ? t("tooManyLinks") : t("error", err.message) })
    );
    return;
  }
  const name = localized(source, "name");
  const methodLabel = (m) => (hebrewScript(locale()) && m.label_he) || m.label;
  // Its first way in (WhatsApp, for Eliezer) opens the chat, with the message
  // filled in when that way has one; the message is also here, to copy.
  const opens = link.methods.filter((m) => m.url);
  const text = link.methods.find((m) => m.text)?.text ?? link.code;
  const prefilled = Boolean(opens[0]?.text);
  const whatsapp = source.id === ELIEZER;
  const countdown = el("small");
  const status = el("div", { class: "status" }, [el("span", { class: "pulse" }), el("div", {}, [el("span", { text: t("waiting") }), countdown])]);
  const step = (title, ...children) => el("li", {}, [el("h3", { text: title }), ...children]);

  $("sheet-body").replaceChildren(
    el("ol", { class: "link-steps" }, [
      opens.length
        ? step(
            t("stepOpenChat", name),
            el(
              "div",
              { class: "methods" },
              opens.map((m, i) =>
                el("a", { class: `btn ${i === 0 ? "primary" : ""}`, href: m.url, target: "_blank", rel: "noopener" }, [
                  el("span", { text: methodLabel(m) }),
                  icon("chevron"),
                ])
              )
            )
          )
        : null,
      step(
        prefilled ? t("stepSendReady") : t("stepSendThis", name),
        el("div", { class: "code-box" }, [
          el("span", { class: "code", text }),
          el("button", {
            class: "btn small",
            type: "button",
            onclick: async () => {
              await navigator.clipboard.writeText(text).catch(() => {});
              toast(t("copied"));
            },
          }, [icon("copy"), el("span", { text: t("copy") })]),
        ]),
        prefilled ? el("p", { class: "hint", text: t("stepSendTo", name) }) : null
      ),
      step(t("stepComeBack"), status),
    ]),
    whatsapp ? el("p", { class: "link-note" }, [icon("info"), el("span", { text: t("whatsappLinkNote") })]) : ""
  );

  const expires = Date.parse(link.expires_at);
  const tick = () => {
    const left = Math.max(0, Math.round((expires - Date.now()) / 1000));
    countdown.textContent = t("expiresIn", `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`);
  };
  tick();
  sheetTimers.push(setInterval(tick, 1000));

  const poll = async () => {
    if (!$("sheet").open) return;
    let result = null;
    if (document.visibilityState === "visible") result = await api(`/api/links/${link.link_id}`).catch(() => null);
    if (result?.state === "linked") return renderLinked(source, result.subscription);
    if (result && result.state !== "pending") return renderExpired(source, result.state);
    sheetTimers.push(setTimeout(poll, 2000));
  };
  sheetTimers.push(setTimeout(poll, 2000));
}

async function renderLinked(source, subscription) {
  clearSheetTimers();
  $("sheet-body").replaceChildren(
    el("div", { class: "success" }, [
      el("div", { class: "tick" }, [icon("check")]),
      el("h3", { dir: "auto", text: t("linkedAs", subscription?.label) }),
      el("p", { text: t("linkedBody") }),
      el("button", { class: "btn primary", type: "button", text: t("done"), onclick: closeSheet }),
    ])
  );
  await refreshCatalog();
  renderLinks();
  // The source's welcome message is on its way; pick it up.
  setTimeout(() => refreshInbox(), 2500);
  askNotificationsOnce();
}

function renderExpired(source, state_) {
  clearSheetTimers();
  $("sheet-body").replaceChildren(
    el("p", { class: "step-label", text: state_ === "expired_attempt" ? t("codeTriedExpired") : t("codeExpired") }),
    el("button", { class: "btn primary", type: "button", text: t("newCode"), onclick: () => mintCode(source) })
  );
}

// ---------------------------------------------------------------- settings

// Which app and which site this is, for reports: the installed app's version and
// build (from Android or iOS), and the site's deployed commit.
async function renderVersion() {
  const parts = [];
  if (shell) {
    const info = await withTimeout(shell.app.getInfo().catch(() => null), 2000, null);
    if (info) parts.push(`${t("versionApp")} ${info.version} (${info.build})`);
  }
  parts.push(`${t("versionSite")} ${config.build || "dev"}`);
  $("version").textContent = parts.join(" · ");
}

// Settings' first panel: who is signed in, and signing out (also in the account menu).
function renderAccount() {
  const me = state.me;
  const box = $("account");
  const signOutButton = el("button", { id: "signout", class: "btn", type: "button", onclick: signOut }, [
    signOutIcon(),
    el("span", { text: t("signOut") }),
  ]);
  if (me.kind === "anonymous") {
    box.className = "panel warn";
    box.replaceChildren(
      el("h3", { text: t("anonymousTitle") }),
      el("p", { class: "muted", text: t("anonymousBody") }),
      el("div", { class: "row" }, [signInLink(el("a", { class: "btn primary" }, el("span", { text: t("upgrade") }))), signOutButton])
    );
    return;
  }
  box.className = "panel";
  box.replaceChildren(
    el("div", { class: "account-head" }, [
      accountFace(true),
      el("div", {}, [el("h3", { text: me.name || t("accountTitle") }), el("p", { text: t("signedInAs", me.email) })]),
    ]),
    el("div", { class: "row" }, [signOutButton])
  );
}

// ---------------------------------------------------------------- account menu

// The account circle: the user's initial in their colour (as in Settings), or a
// person's outline signed out and for an account without Google. The circle in
// the bar on a wide screen, in each main screen's own top row on a phone (CSS
// shows the one that fits); each opens the menu under itself.
function accountFace(big = false) {
  const me = state.me;
  const cls = `avatar face${big ? " big" : ""}`;
  // Offline at start, the account is known by its id alone: no name to show.
  if (!me || me.kind === "anonymous" || !(me.name || me.email)) return el("span", { class: `${cls} person`, "aria-hidden": "true" }, icon("person"));
  const name = me.name || me.email;
  const letter = [...name.trim()][0]?.toUpperCase() ?? "?";
  return el("span", { class: `${cls} mono`, style: `--hue:${hue(name)}`, "aria-hidden": "true", text: letter });
}

// Its arrow points out the way the page reads (CSS mirrors .flip in Hebrew).
function signOutIcon() {
  const svg = icon("signout");
  svg.classList.add("flip");
  return svg;
}

function accountLabel() {
  const me = state.me;
  if (!me) return t("accountButtonSignedOut");
  return t("accountButton", me.kind === "anonymous" ? t("anonymousTitle") : me.name || me.email || t("accountTitle"));
}

function drawAccountButton(button) {
  button.setAttribute("aria-label", accountLabel());
  // In Settings, the circle is where the user came from: ringed.
  button.classList.toggle("here", state.view === "settings");
  button.replaceChildren(accountFace());
}

// A circle for a screen's own top row (Transcribe's and Live's, web/transcription/).
function accountButton() {
  const button = el("button", { class: "account-btn in-page", type: "button", "aria-haspopup": "dialog", "aria-expanded": "false" });
  drawAccountButton(button);
  return button;
}

function renderAccountButtons() {
  for (const button of document.querySelectorAll(".account-btn")) drawAccountButton(button);
}

let accountOpener = null;

function renderAccountMenu() {
  const me = state.me;
  const google = me && me.kind !== "anonymous";
  const first = google ? (me.name || "").trim().split(/\s+/)[0] : "";
  const title = google ? (first ? t("accountHi", first) : me.email || t("accountTitle")) : me ? t("anonymousTitle") : t("accountSignedOutTitle");
  const lines = google
    ? [first && me.email ? el("p", { dir: "ltr", text: me.email }) : null, el("p", { class: "small", text: t("accountViaGoogle") })]
    : [el("p", { text: me ? t("accountAnonymousShort") : t("accountSignedOutBody") })];
  const signIn = google
    ? null
    : signInLink(el("a", { class: "btn signin" }, [$("signin").querySelector("svg.g").cloneNode(true), el("span", { text: t(me ? "upgrade" : "continueGoogle") })]));
  const row = (iconName, label, run, chevron) =>
    el("button", { class: "account-row", type: "button", onclick: () => {
      closeAccountMenu();
      run();
    } }, [iconName === "signout" ? signOutIcon() : icon(iconName), el("span", { class: "grow", text: label }), chevron ? el("span", { class: "chev" }, icon("chevron")) : null]);
  // replaceChildren, unlike el(), writes a null out as the text "null".
  const parts = [
    el("div", { class: "account-card-head" }, [
      accountFace(true),
      el("div", {}, [el("h2", { id: "account-menu-title", text: title }), ...lines]),
      signIn,
    ]),
    el("hr"),
    row("settings", t("tabSettings"), () => showView("settings"), true),
  ];
  if (me) parts.push(row("signout", t("signOut"), () => signOut()));
  $("account-menu").replaceChildren(...parts);
}

// Under the circle that opened it, its end edge lined up with the circle's; on a
// phone it spans the screen (CSS).
function placeAccountMenu() {
  if (!accountOpener) return;
  const rect = accountOpener.getBoundingClientRect();
  const width = document.documentElement.clientWidth;
  const menu = $("account-menu");
  menu.style.setProperty("--menu-top", `${Math.round(rect.bottom + 6)}px`);
  menu.style.setProperty("--menu-end", `${Math.round(document.documentElement.dir === "rtl" ? rect.left : width - rect.right)}px`);
}

function openAccountMenu(opener) {
  const menu = $("account-menu");
  accountOpener = opener;
  renderAccountMenu();
  placeAccountMenu();
  $("account-scrim").hidden = false;
  opener.setAttribute("aria-expanded", "true");
  menu.show();
  menu.focus();
}

function closeAccountMenu() {
  if ($("account-menu").open) $("account-menu").close();
  accountMenuClosed();
}

// At once, not on the close event alone: that comes a moment after close(), when
// the menu may already be open again under another circle. The event still
// counts for closing it otherwise (Android's back, web/app.js goBack).
function accountMenuClosed() {
  if ($("account-menu").open) return;
  $("account-scrim").hidden = true;
  accountOpener?.setAttribute("aria-expanded", "false");
  accountOpener = null;
}

$("account-menu").addEventListener("close", accountMenuClosed);

// Escape closes it (a dialog shown without showModal does not by itself) and
// gives the circle back its focus.
$("account-menu").addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  const opener = accountOpener;
  closeAccountMenu();
  opener?.focus();
});

// Every circle, whether in the page or made by a screen's own code.
document.addEventListener("click", (event) => {
  const button = event.target.closest?.(".account-btn");
  if (!button) return;
  const same = $("account-menu").open && accountOpener === button;
  closeAccountMenu();
  if (!same) openAccountMenu(button);
});
$("account-scrim").addEventListener("click", closeAccountMenu);
addEventListener("resize", placeAccountMenu);

function renderLocaleSwitches() {
  for (const button of document.querySelectorAll("[data-locale]")) {
    button.setAttribute("aria-pressed", String(button.dataset.locale === locale()));
  }
}

async function changeLocale(next) {
  transcription.relocalize(next);
  live.relocalize(next);
  if (next === locale()) return;
  setLocale(next);
  renderLocaleSwitches();
  await store.setMeta("locale", next).catch(() => {});
  configureShell();
  if (state.me) patch("/api/me", { locale: hebrewScript(next) ? "he" : next }).catch(() => {});
  renderAccountButtons();
  closeAccountMenu();
  rerender();
}

function renderPermission() {
  const permission = notify.supported() ? notify.permission() : "unsupported";
  const trouble = notificationTrouble();
  const copy = { unsupported: "permUnsupported", default: "permDefault", granted: "permGranted", denied: "permDenied" };
  $("permission").textContent = t(copy[permission]);
  // Arriving without popping up is the phone's choice, and not a fault: a line
  // and a way to the setting, which is looked at again on coming back.
  const quiet = trouble === "nopopup";
  $("permission").hidden = Boolean(trouble) && !quiet;
  $("permission-help").replaceChildren(
    quiet
      ? el("div", { class: "quiet-note" }, [
          el("p", { class: "muted", text: t("popupQuiet") }),
          el("button", { class: "btn small", type: "button", text: t("openSettings"), onclick: () => shell.ivrit.openNotificationSettings() }),
        ])
      : trouble
      ? helpPanel(trouble, {
          retry: async () => {
            await recheckNotifications();
            renderPermission();
            renderDevices().catch(() => {});
          },
        })
      : ""
  );
  $("enable").hidden = permission !== "default";
  $("test").hidden = permission !== "granted" || (Boolean(trouble) && !quiet);
}

async function renderDevices() {
  const { devices } = await api("/api/devices");
  const mine = localStorage.getItem("device_id");
  const list = $("devices");
  if (!devices.length) {
    list.replaceChildren(el("p", { class: "muted", text: t("noDevices") }));
    return;
  }
  const f = formatters();
  list.replaceChildren(
    ...devices.map((device) =>
      el("div", { class: "list-row" }, [
        el("div", { class: "grow" }, [
          el("div", {}, [
            el("span", { text: device.label ?? "—" }),
            String(device.id) === mine ? el("span", { class: "tag accent", style: "margin-inline-start:8px", text: t("thisDevice") }) : null,
          ]),
          el("div", { class: "sub", text: t("added", f.date.format(Date.parse(device.created_at))) }),
        ]),
        el("button", {
          class: "btn quiet small",
          type: "button",
          text: t("remove"),
          onclick: async () => {
            await del(`/api/devices/${device.id}`);
            if (String(device.id) === mine) localStorage.removeItem("device_id");
            await renderDevices();
          },
        }),
      ])
    )
  );
}

async function renderStorage() {
  $("storage").textContent = t("storageBody", await store.count());
}

// Where My files is kept, in a browser: signed in, Drive or this browser only (the
// user's choice); signed out, this browser. Kept here, also a copy in a folder on
// this computer, where the browser can write to one (transcription/folder.js).
// In the app, where it is kept on the phone (signed out, or without Drive): there,
// and the folder on the phone for a copy.
async function renderFilesWhere() {
  const panel = $("files-panel");
  if (shell) {
    const onPhone = canKeepOnPhone() && (!state.me || transcribeApi.isDevice());
    panel.hidden = !onPhone;
    if (onPhone) $("files-where").replaceChildren(el("p", { class: "muted", text: t("filesWherePhone") }), await folderRow());
    return;
  }
  const here = !state.me || device.keptHere();
  const parts = [];
  if (state.me) {
    const choice = (value, title, sub) =>
      el("label", { class: "tr-check" }, [
        el("input", { type: "radio", name: "files-where", value, checked: (value === "here") === here, onchange: () => chooseFilesWhere(value) }),
        el("span", {}, [el("span", { text: title }), el("span", { class: "sub", text: sub })]),
      ]);
    parts.push(choice("drive", t("filesWhereDrive"), t("filesWhereDriveSub")), choice("here", t("filesWhereHere"), t("filesWhereHereSub")));
  }
  if (here && folder.supported()) parts.push(await folderRow());
  panel.hidden = !parts.length;
  $("files-where").replaceChildren(...parts);
}

async function folderRow() {
  const now = await folder.state();
  const choose = async () => {
    if (await folder.choose()) renderFilesWhere();
  };
  // On a phone, access lost is not asked for again: the folder is chosen again.
  const lost = now && now.access !== "granted";
  return el("div", { class: "stack" }, [
    el("p", { class: "muted", text: t(shell ? "folderBodyPhone" : "folderBody") }),
    now ? el("p", { text: t("folderIn", now.name) }) : null,
    lost ? el("p", { class: "muted", text: t(shell ? "folderLostPhone" : "folderNeedsAccess") }) : null,
    el("div", { class: "row" }, now
      ? [
          lost && !shell
            ? el("button", { class: "btn primary", type: "button", text: t("folderAllow"), onclick: async () => {
                await folder.ask();
                renderFilesWhere();
              } })
            : null,
          el("button", { class: "btn", type: "button", text: t("folderChange"), onclick: choose }),
          el("button", { class: "btn quiet", type: "button", text: t("folderStop"), onclick: async () => {
            await folder.forget();
            renderFilesWhere();
          } }),
        ]
      : [el("button", { class: "btn", type: "button", text: t("folderChoose"), onclick: choose })]),
  ]);
}

// My files starts afresh from where it is now kept. To Drive, Drive connected first
// (Google's sign-in, which may leave the page and come back).
async function chooseFilesWhere(value) {
  device.keepHere(value === "here");
  if (value === "drive" && !state.settings?.driveConnected && !(await connectDrive())) {
    device.keepHere(true);
    return renderFilesWhere();
  }
  location.reload();
}

async function renderDiagnostics() {
  if (shell) {
    await notify.refresh();
    const rows = [
      [t("permission"), notify.permission()],
      [t("popupSetting"), nativeStatus?.popup ? t("yes") : t("no")],
      [t("pushService"), notify.supported() ? "Firebase" : t("notSubscribed")],
    ];
    $("diagnostics").replaceChildren(...rows.flatMap(([term, value]) => [el("dt", { text: term }), el("dd", { text: value })]));
    return;
  }
  const rows = [
    [t("permission"), notify.permission()],
    [t("serviceWorker"), "serviceWorker" in navigator ? "supported" : "missing"],
  ];
  if (pushSupported()) {
    const reg = await navigator.serviceWorker.getRegistration();
    const sub = await reg?.pushManager?.getSubscription();
    rows.push([t("pushService"), sub ? new URL(sub.endpoint).host : t("notSubscribed")]);
  }
  $("diagnostics").replaceChildren(...rows.flatMap(([term, value]) => [el("dt", { text: term }), el("dd", { text: value })]));
}

// Signing out must also stop this device receiving the account's pushes, and
// must not leave the account's messages behind for the next person.
async function forgetThisDevice() {
  await communicator.forgetDevice();
  await store.clear();
  await library.clear();
  await store.updateBadge().catch(() => {});
}

// ---------------------------------------------------------------- transcribe

// Files shared into the app on a phone: native code keeps them until takeShared
// sends them on (to Eliezer, or into My files).
async function sharedFiles() {
  if (!shell) return [];
  const { files } = await shell.ivrit.sharedFiles();
  return files.map((f) => ({
    key: f.id,
    name: f.name || t("sharedUnnamed"),
    type: f.type,
    size: f.size,
    durationMs: f.durationMs,
    origin: f.origin || "",
    uploadId: f.uploadId || "",
  }));
}

async function discardShared(key) {
  if (shell) return shell.ivrit.discardShared({ id: key });
}

// ---------------------------------------------------------------- transcribe here, by Eliezer

// A clip shared into the app that Eliezer takes (up to 10 minutes, 20 MB) goes
// straight to Eliezer, under the Google account chosen on the phone: the app
// sends Google's ID token, which Eliezer checks with Google, and nothing else
// is involved. The result is fetched back and kept here as a message from the
// app itself (APP_SOURCE), with the app's mark.
const APP_SOURCE = "ivrit-app";
// The same, for a recording shared from WhatsApp (shown with WhatsApp's mark instead).
const WHATSAPP_SOURCE = "ivrit-app:whatsapp";
function isAppMessage(m) {
  return m.source_id === APP_SOURCE || m.source_id === WHATSAPP_SOURCE;
}
const ELIEZER_MAX_SECONDS = 600;
const ELIEZER_MAX_BYTES = 20 * 1024 * 1024;
const POLL_MS = 3000;

const eliezerReady = () => Boolean(shell && config.eliezer && config.googleClientId);
const fitsEliezer = (file) =>
  eliezerReady() && file.durationMs > 0 && file.durationMs <= ELIEZER_MAX_SECONDS * 1000 && file.size <= ELIEZER_MAX_BYTES;

// Signing in is Google's, once: the Google ID token from the phone's account
// sheet is exchanged with this site's server for the app's own session (see
// server/app_sessions.py), which names the same Google account and lasts months.
// It is renewed at most once a day while the app is used, so an active user
// stays signed in, as in Gmail. Eliezer and Communicator accept it.
const SESSION_KEY = "app_session";

function readSession() {
  try {
    return JSON.parse(localStorage.getItem(SESSION_KEY));
  } catch {
    return null;
  }
}

function writeSession(session) {
  try {
    if (session) localStorage.setItem(SESSION_KEY, JSON.stringify(session));
    else localStorage.removeItem(SESSION_KEY);
  } catch {}
}

let renewing = null;

async function appToken() {
  const session = readSession();
  if (!session?.token || session.expires_at < Date.now() + 60_000) return null;
  if (Date.now() - (session.renewed_at ?? 0) > DAY_MS && !renewing) {
    renewing = fetch("/auth/renew", { method: "POST", headers: { authorization: `Bearer ${session.token}` } })
      .then(async (res) => {
        // Not if the session ended meanwhile (signed out, or refused at start).
        if (res.ok && readSession()) writeSession({ ...(await res.json()), renewed_at: Date.now() });
        else if (res.status === 401) writeSession(null);
        configureShell();
      })
      .catch(() => {})
      .finally(() => (renewing = null));
  }
  return session.token;
}

// In a browser: Google's sign-in on this site, in a popup (with Drive, which the
// Transcribe view needs); the server keeps that in its cookie and gives the page
// the app's session for it.
function googlePopup() {
  return new Promise((resolve) => {
    const w = 600;
    const h = 640;
    const popup = open("/authorize", "GoogleLogin", `width=${w},height=${h},top=${(screen.height - h) / 2},left=${(screen.width - w) / 2}`);
    if (!popup) {
      toast(t("popupBlocked"));
      return resolve(false);
    }
    const timer = setInterval(() => popup.closed && done(false), 500);
    function onMessage(event) {
      if (event.origin !== location.origin) return;
      if (event.data?.type === "login_success") done(true);
      if (event.data?.type === "login_failure") {
        toast(event.data.message || t("googleFailed"));
        done(false);
      }
    }
    function done(ok) {
      clearInterval(timer);
      removeEventListener("message", onMessage);
      resolve(ok);
    }
    addEventListener("message", onMessage);
  });
}

// The app's session for whoever this browser is signed in as at the server.
async function sessionFromCookie() {
  const res = await fetch("/auth/session", { credentials: "same-origin" }).catch(() => null);
  if (!res?.ok) return false;
  writeSession({ ...(await res.json()), renewed_at: Date.now() });
  return true;
}

// Signed in: start the page again at the same address, so a link that asked for
// sign-in (a transcript, a shared file, ?lang=) still opens what it pointed at.
function signedIn() {
  location.reload();
}

async function signInWithGoogle() {
  if (!shell) {
    if (!(await googlePopup())) return;
    if (await sessionFromCookie()) signedIn();
    else toast(t("googleFailed"));
    return;
  }
  let idToken;
  try {
    ({ idToken } = await shell.ivrit.googleIdToken({ clientId: config.googleClientId, interactive: true }));
  } catch (err) {
    if (err?.code !== "cancelled") toast(t("googleFailed"));
    return;
  }
  const res = await fetch("/auth/google", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ idToken }),
  }).catch(() => null);
  if (!res?.ok) return toast(t(res ? "googleFailed" : "offline"));
  writeSession({ ...(await res.json()), renewed_at: Date.now() });
  signedIn();
}

async function eliezer(path) {
  const token = await appToken();
  if (!token) throw new ApiError(401, { error: "signed_out" });
  const res = await fetch(`${config.eliezer}${path}`, { headers: { authorization: `Bearer ${token}` } });
  if (!res.ok) throw new ApiError(res.status, await res.json().catch(() => ({})));
  return res.json();
}

function clock(seconds) {
  const s = Math.round(seconds);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

const untitled = (name) => name?.replace(/\.[a-z0-9]{1,5}$/i, "") || null;
const appSource = (origin) => (origin === "whatsapp" ? WHATSAPP_SOURCE : APP_SOURCE);

// A job at Eliezer, as a message in the inbox: waiting, its transcript, or why
// there is none. Keyed by the app's upload id, which exists before the job
// does (see send()); jobs from before upload ids, by their own.
function jobMessage(job) {
  const failed = job.status === "failed";
  return {
    id: `app-${job.upload_id || job.job_id}`,
    created_at: Math.round(job.created_at * 1000),
    source: "ivrit.ai",
    source_id: appSource(job.origin),
    title: untitled(job.filename),
    subtitle: job.duration ? clock(job.duration) : null,
    body: job.status === "done" ? job.text : failed ? t(`appError_${job.error}`, job.wait_minutes) : t("transcribingNow"),
    kind: job.status === "queued" ? "pending" : failed ? "notice" : "transcript",
    lang: job.status === "done" ? "he" : null,
  };
}

// Uploads handed to the background, by upload id, until Eliezer has their
// result: { origin, title, duration, created }.
async function uploads() {
  return (await store.getMeta("app_uploads").catch(() => null)) ?? {};
}

async function setUploads(list) {
  await store.setMeta("app_uploads", list);
}

async function failUpload(uploadId, error) {
  const list = await uploads();
  const upload = list[uploadId];
  delete list[uploadId];
  await setUploads(list);
  if (!upload) return;
  await store.put([
    {
      id: `app-${uploadId}`,
      created_at: upload.created,
      source: "ivrit.ai",
      source_id: appSource(upload.origin),
      title: upload.title,
      subtitle: upload.duration ? clock(upload.duration) : null,
      body: t(`appError_${error}`),
      kind: "notice",
    },
  ]);
}

// One shared file into the background: the native side uploads it to Eliezer
// (retrying until it gets through, even with the app closed), waits for the
// transcript and notifies; the inbox shows it waiting meanwhile. A file handed
// over before keeps its upload id, so sending it again is the same upload.
async function send(file) {
  const token = await appToken();
  if (!token) {
    toast(t("googleFailed"));
    return false;
  }
  const uploadId = file.uploadId || crypto.randomUUID();
  if (!file.uploadId) {
    const upload = { origin: file.origin, title: untitled(file.name), duration: file.durationMs / 1000, created: Date.now() };
    await setUploads({ ...(await uploads()), [uploadId]: upload });
    await store.put([jobMessage({ upload_id: uploadId, status: "queued", filename: file.name, created_at: upload.created / 1000, duration: upload.duration, origin: file.origin })]);
  }
  try {
    await shell.ivrit.enqueueTranscription({ id: file.key, base: config.eliezer, token, uploadId, origin: file.origin, title: untitled(file.name) ?? "" });
    return true;
  } catch (err) {
    // An older build of the app, without background transcription.
    toast(err?.code === "UNIMPLEMENTED" || /not implemented/i.test(err?.message ?? "") ? t("updateApp") : t("error", "enqueue"));
    return false;
  }
}

// Following them: Eliezer's list of this account's jobs, which also brings back
// any the app lost track of (its data cleared, say). Messages deleted here stay
// deleted. True while any is still on its way.
async function syncJobs() {
  const { jobs } = await eliezer("/app/v1/jobs");
  await store.put(jobs.map(jobMessage));
  const list = await uploads();
  for (const [id, upload] of Object.entries(list)) {
    const job = jobs.find((j) => j.upload_id === id);
    if (job && job.status !== "queued") delete list[id];
    // Never arrived in a day: lost (the file gone, the account changed).
    else if (!job && Date.now() - upload.created > DAY_MS) {
      await failUpload(id, "expired");
      delete list[id];
    }
  }
  await setUploads(list);
  return Object.keys(list).length > 0 || jobs.some((j) => j.status === "queued");
}

// While the app is open, a few seconds apart as long as something is on its way.
let polling = null;

async function pollJobs() {
  polling = null;
  if (document.visibilityState !== "visible" || !state.me || state.me.offline) return;
  let more = false;
  try {
    more = await syncJobs();
  } catch {
    more = Object.keys(await uploads()).length > 0;
  }
  await loadMessages();
  if (state.view === "inbox") renderInbox();
  if (more) polling = setTimeout(pollJobs, POLL_MS);
}

function watchJobs() {
  if (!polling && eliezerReady()) polling = setTimeout(pollJobs, 0);
}

// A recording Eliezer does not take (over 10 minutes or 20 MB, or no readable
// length) is not supported in the app for now: it is answered at once, in the
// inbox, and let go.
async function refuseShared(file) {
  const reason = file.durationMs > ELIEZER_MAX_SECONDS * 1000 ? "appError_too_long" : file.size > ELIEZER_MAX_BYTES ? "appError_too_large" : "appError_unsupported";
  await store.put([
    {
      id: `app-local-${file.key}`,
      created_at: Date.now(),
      source: "ivrit.ai",
      source_id: appSource(file.origin),
      title: untitled(file.name),
      subtitle: file.durationMs > 0 ? clock(file.durationMs / 1000) : null,
      body: t(reason),
      kind: "notice",
    },
  ]);
  await discardShared(file.key);
}

// What was shared into the app: whatever Eliezer takes goes to it at once,
// without asking, and appears in the inbox as it is transcribed; anything else
// is answered there as not supported. Files handed over earlier and still here
// (their upload needed a fresh sign-in) are handed over again.
async function takeShared() {
  // Signed out, the phone transcribes them into My files on the phone.
  if (!state.me && canKeepOnPhone() && canTranscribeOnPhone()) return transcribeSharedOnPhone(await sharedFiles().catch(() => []));
  if (!state.me || state.me.offline) return;
  const files = await sharedFiles().catch(() => []);
  if (!files.length) return;
  // Transcribing on the device only: shared recordings are not sent to Eliezer or
  // the server. The phone's own transcription comes with the next app update;
  // until then they wait, kept on the phone.
  const transcribing = await transcribeApi.boot().catch(() => null);
  if (transcribing?.localOnly) {
    // The iPhone's app cannot transcribe them itself: the page does, reading them
    // from it, while the app is open. Older app builds cannot do either: they wait.
    if (!canTranscribeOnPhone() && nativeStatus?.features?.includes("readShared")) {
      transcribeSharedHere(files);
      return;
    }
    if (!canTranscribeOnPhone()) return toast(t("localSharedWaiting"));
    return transcribeSharedOnPhone(files);
  }
  let sent = 0;
  const longer = [];
  for (const file of files) {
    if (!fitsEliezer(file)) longer.push(file);
    else if ((await send(file)) && !file.uploadId) sent++;
  }
  await loadMessages();
  if (longer.length && (await sendToFiles(longer))) return;
  if (sent) {
    toast(t("transcribing"));
    askNotificationsOnce();
  }
  showView("inbox");
  watchJobs();
}

// Shared recordings handed to the phone, which transcribes them in the background
// (with the app closed too) into My files.
async function transcribeSharedOnPhone(files) {
  if (!files.length) return;
  for (const file of files) {
    await shell.ivrit.transcribeShared({ id: file.key, folder: "", saveAudio: true, origin: file.origin || "app" }).catch(() => {});
  }
  toast(t("transcribingOnPhone"));
  if (state.me) askNotificationsOnce();
  showView("transcribe");
}

// Longer than a clip: transcribed as a file, with speakers, into My files (the
// Transcribe view), which needs Drive. Uploaded natively in the background. True
// when the Transcribe view is what the user should see now.
// Shared recordings, read from the phone in pieces and transcribed in the page,
// one at a time, into My files; each leaves the phone once saved. Not awaited by
// the app's start: a long one takes a while.
const SHARED_PIECE = 4 << 20;
async function transcribeSharedHere(files) {
  showView("transcribe");
  if (!(await showFiles())) return;
  for (const file of files) {
    const parts = [];
    try {
      for (let offset = 0; ; offset += SHARED_PIECE) {
        const { data } = await shell.ivrit.readShared({ id: file.key, offset, length: SHARED_PIECE });
        const bytes = Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
        parts.push(bytes);
        if (bytes.length < SHARED_PIECE) break;
      }
    } catch {
      continue;
    }
    const audio = new File(parts, file.name, { type: file.type || "audio/mp4" });
    if (await transcription.transcribeHere(audio, { origin: file.origin || "app" })) await discardShared(file.key).catch(() => {});
  }
}

async function sendToFiles(files) {
  if (!shell) {
    for (const file of files) await refuseShared(file);
    return false;
  }
  const bootData = await transcribeApi.boot().catch(() => null);
  if (!bootData?.signedIn) {
    // Drive first; once connected, the files go on (connect-drive calls takeShared).
    showView("transcribe");
    return true;
  }
  let queued = 0;
  for (const file of files) {
    try {
      await shell.ivrit.uploadToTranscribe({ id: file.key, base: location.origin, language: "he", saveAudio: true });
      queued++;
    } catch (err) {
      if (err?.code === "UNIMPLEMENTED" || /not implemented/i.test(err?.message ?? "")) toast(t("updateApp"));
      await refuseShared(file);
    }
  }
  if (!queued) return false;
  toast(t("sentToFiles"));
  showView("transcribe");
  await showTranscribeApp();
  transcription.refresh();
  return true;
}

// Transcribing files here, as transcribe.ivrit.ai does (web/transcription/): it needs
// this browser signed in at the server with Google and Drive. In a browser that is
// Google's sign-in on this site; in the app, Drive is authorized on the phone and
// the server is handed the code.
let transcribeReady = null;

async function connectDrive() {
  if (shell) {
    let code;
    try {
      // The signed-in account's Drive, not whichever account the phone offers first.
      ({ code } = await shell.ivrit.authorizeDrive({ clientId: config.googleClientId, email: state.me?.email ?? "" }));
    } catch (err) {
      if (err?.code === "UNIMPLEMENTED" || /not implemented/i.test(err?.message ?? "")) toast(t("updateApp"));
      else if (err?.code !== "cancelled") toast(t("googleFailed"));
      return false;
    }
    const token = await appToken();
    const res = await fetch("/auth/drive", {
      method: "POST",
      credentials: "same-origin",
      headers: { "content-type": "application/json", ...(token ? { authorization: `Bearer ${token}` } : {}) },
      body: JSON.stringify({ code }),
    }).catch(() => null);
    // Drive is another account than the app's: signing out is how to switch.
    if (res?.status === 409) toast(t("driveOtherAccount"), { label: t("signOut"), run: signOut });
    else if (!res?.ok) toast(t(res ? "googleFailed" : "offline"));
    return Boolean(res?.ok);
  }
  return googlePopup();
}

// What transcribing needs from the app: its parts (elements, icons, messages,
// questions, the bottom sheet), the language, and the way back to Drive's sign-in.
let sheetGeneration = 0;
const transcriptionHost = {
  el,
  icon,
  // This site's API with the app's own session (shared files: the transcription API's
  // cookie is Drive's, and a volunteer may have no Drive): JSON, or the response.
  // Refused, as the transcription API refuses: an ApiRefusal, its words in .data.
  server: (path, options) => server(path, options).catch((err) => {
    throw err instanceof ApiError ? new transcribeApi.ApiRefusal(err.status, err.detail) : err;
  }),
  // The response itself; or, with {method, body}, a body of any kind (a form).
  serverFetch: async (path, { method = "GET", body } = {}) => {
    const token = await appToken();
    const res = await fetch(path, { method, body, credentials: "same-origin", headers: token ? { authorization: `Bearer ${token}` } : {} });
    if (!res.ok) throw new transcribeApi.ApiRefusal(res.status, await res.json().catch(() => null));
    return res;
  },
  // Communicator's API with the app's session (the admins' broadcasts): JSON, or
  // the refusal as above.
  communicator: (path, { method = "GET", body } = {}) =>
    (method === "GET" ? api(path) : post(path, body)).catch((err) => {
      throw err instanceof ApiError ? new transcribeApi.ApiRefusal(err.status, err.detail) : err;
    }),
  toast: (message) => toast(message),
  ask,
  // A transcription is on its way: the moment to ask about notifications, once.
  sent: () => askNotificationsOnce(),
  locale: () => locale(),
  sheet: {
    open(title, body, onClose) {
      const dialog = $("sheet");
      clearSheetTimers();
      const generation = ++sheetGeneration;
      $("sheet-title").textContent = title;
      $("sheet-avatar").replaceChildren();
      $("sheet-body").replaceChildren(body);
      if (onClose) {
        // This sheet's own closing only: the dialog's close event arrives a moment
        // after close(), so a sheet opened straight after another (a recording's
        // send sheet after its recording sheet) would otherwise take that one's.
        const closed = () => {
          if (generation !== sheetGeneration) return; // replaced by a newer sheet
          if (dialog.open) return dialog.addEventListener("close", closed, { once: true });
          onClose();
        };
        dialog.addEventListener("close", closed, { once: true });
      }
      if (!dialog.open) dialog.showModal();
    },
    close() {
      if ($("sheet").open) $("sheet").close();
    },
  },
  // The server no longer knows this browser (signed out elsewhere, or a long
  // absence): connect again, and come back here.
  signedOut() {
    $("transcribe-connect").hidden = false;
    $("transcribe-mount").hidden = true;
  },
  // section "runpod": at the user's own RunPod key, checked at once if check.
  openSettings(section, check) {
    openSettingsAt(section, check);
  },
  showTranscribe() {
    if (state.view !== "transcribe") showView("transcribe");
  },
  openSearch: () => openSearch({ where: ["transcript"] }),
  // The account circle for the screen's own top row (shown on a phone; a wide
  // screen has it in the bar).
  accountButton: () => accountButton(),
  // In the app: hand a file to the phone, which transcribes it in the background.
  transcribeOnPhone: (file, options, onHanded) => (canTranscribeOnPhone() ? transcribeOnPhone(file, options, onHanded) : null),
  canTranscribeOnPhone: () => canTranscribeOnPhone(),
  // My files on the phone: the phone transcribes into it too (takePhoneResults).
  phoneKeepsFiles: () => canKeepOnPhone(),
  takePhoneResults: () => takePhoneResults(),
  // The account's own RunPod key, as the server holds it: {has_key, load_failed}.
  runpodKey: () => transcription.runpodKey(),
  // The app's permissions page, where a refused microphone is allowed again.
  saveFile,
  // The microphone is the Live tab's while it transcribes.
  liveBusy: () => live.busy(),
  // My files on the device: the way to Drive (signed in, the panel above has it).
  deviceAction: () =>
    state.me ? { label: t("filesWhereChange"), run: () => showView("settings") } : { label: t("continueGoogle"), run: () => signInWithGoogle() },
  // The model the phone transcribes with, where it can run ivrit.ai's Turbo model
  // (the shell's "turboModel"), and where it runs: {model, ready, processor, gpu},
  // choosing what `choice` ({model} or {processor}) names.
  onDeviceModel: async (choice) => {
    if (!shell) {
      // A browser: Turbo on its GPU where it can (transcription/local/turbo.js).
      deviceSpeakers = await turbo.available();
      return null;
    }
    if (!nativeStatus?.features?.includes("turboModel")) return null;
    let current = await shell.ivrit.onDeviceModel(choice ?? {});
    // Recordings are Turbo's, the small model live transcription's only: an app from
    // before (which had the small one as a choice, and the default) moves to Turbo.
    if (current?.model === "zipformer") current = await shell.ivrit.onDeviceModel({ model: "q8_0" });
    deviceSpeakers = Boolean(current?.model && current.model !== "zipformer");
    return current;
  },
  // Whether what this device transcribes comes with speakers (above), for the texts
  // that say what transcribing here gives.
  deviceSpeakers: () => deviceSpeakers,
  // The speed test (the Lab's): on phones that run Turbo, for it only too; in a
  // computer's browser that runs Turbo on its GPU (onDeviceModel).
  canBenchmark: () => (shell ? Boolean(nativeStatus?.features?.includes("benchmark")) : deviceSpeakers && !phoneBrowser),
  canOpenAppSettings: () => Boolean(shell && nativeStatus?.features?.includes("appSettings")),
  openAppSettings: () => shell?.ivrit.openAppSettings().catch(() => {}),
};

async function showTranscribeApp() {
  if (transcribeReady) return transcribeReady;
  transcribeReady = (async () => {
    let bootData;
    try {
      bootData = await transcribeApi.boot();
    } catch {
      toast(t("offline"));
      return false;
    }
    $("transcribe-connect").hidden = bootData.signedIn;
    if (!bootData.signedIn) transcribeApi.forgetEarly();
    if (!bootData.signedIn) return false;
    if (state.localOnly !== Boolean(bootData.localOnly)) {
      state.localOnly = Boolean(bootData.localOnly);
      configureShell();
    }
    $("transcribe-mount").hidden = false;
    await withTimeout(Promise.resolve(transcriptionHost.onDeviceModel()).catch(() => null), 2000, null);
    await transcription.mount($("transcribe-mount"), transcriptionHost, bootData);
    // A transcript's link (a notification, or one from transcribe.ivrit.ai).
    const results = new URLSearchParams(location.search).get("results");
    if (results) {
      history.replaceState(null, "", location.pathname);
      transcription.openResults(results);
    }
    return true;
  })();
  transcribeReady.then((ok) => !ok && (transcribeReady = null), () => (transcribeReady = null));
  return transcribeReady;
}

$("connect-drive").addEventListener("click", async () => {
  if (!(await connectDrive())) return;
  // Long recordings shared in were waiting for Drive.
  if (shell) takeShared();
  if ($("transcribe-mount").hidden || $("transcribe-mount").childElementCount) {
    // Already loaded under a lost sign-in: start it afresh.
    location.hash = "#transcribe";
    return location.reload();
  }
  showTranscribeApp();
});

async function renderTranscribe() {
  showFiles();
}

// ---------------------------------------------------------------- live

// The Live tab. It needs no account: its transcript goes to My files, in Drive or
// on the device (showFiles).
const liveHooks = {
  signedIn: () => Boolean(state.me),
  files: () => showFiles(),
  folderPicker: (selected) => transcription.folderPicker(selected),
  folder: () => transcription.currentFolder(),
  saved(resultsId, folder) {
    showView("transcribe");
    transcription.openResults(resultsId, folder);
  },
  changed: (busy) => ($("live-dot").hidden = !busy),
  recording: () => transcription.capturing(),
};

let liveMounted = null;

function mountLive() {
  if (!live.supported()) {
    $("tab-live").hidden = true;
    $("landing-live").hidden = true;
    return Promise.resolve();
  }
  liveMounted ??= Promise.resolve(live.mount($("live-mount"), transcriptionHost, liveHooks)).catch(() => {});
  return liveMounted;
}

// Opened at #live (a link to it).
function liveFirst() {
  if (location.hash !== "#live") return false;
  history.replaceState(null, "", location.pathname + location.search);
  return true;
}

$("landing-live").addEventListener("click", () => showView("live"));
$("landing-files").addEventListener("click", () => showView("transcribe"));

// ---------------------------------------------------------------- My files

// My files: in Google Drive when this browser or phone has it, else kept on the
// device (transcription/device.js), signed out, signed in without Drive, or by the
// user's choice in this browser (Settings, renderFilesWhere). Resolves
// to "drive", "device", or null when it cannot tell yet (offline).
let filesReady = null;

function showFiles() {
  filesReady ??= (async () => {
    // What the phone transcribed while the page was closed (into My files on the phone).
    await takePhoneResults();
    // Signed in, My files is in Drive unless the user keeps it in this browser (Settings).
    if (state.me && !state.me.offline && !device.keptHere()) {
      if (await showTranscribeApp()) return "drive";
      // Not Drive's refusal but no answer at all: neither, for now.
      if ($("transcribe-connect").hidden) return null;
    }
    if (!device.supported()) return null;
    device.setOwner(state.me?.sub);
    transcribeApi.useDevice(true);
    $("transcribe-mount").hidden = false;
    await withTimeout(Promise.resolve(transcriptionHost.onDeviceModel()).catch(() => null), 2000, null);
    await transcription.mount($("transcribe-mount"), transcriptionHost, await transcribeApi.boot());
    return "device";
  })().then((where) => {
    if (!where) filesReady = null;
    // The phone keeps what it transcribes for My files there, or sends it to Drive.
    else if (canKeepOnPhone()) shell.ivrit.configure({ filesOnPhone: where === "device" }).catch(() => {});
    return where;
  });
  return filesReady;
}

// What the phone transcribed while My files is kept on it (the shell's "phoneFiles",
// with the app closed too), taken into My files here, then let go there: after
// whatever is being taken already, so each is taken once.
let takingPhone = Promise.resolve(0);
function takePhoneResults() {
  if (!canKeepOnPhone()) return Promise.resolve(0);
  takingPhone = takingPhone.catch(() => 0).then(async () => {
    const { items } = await shell.ivrit.phoneResults().catch(() => ({ items: [] }));
    if (!items.length || !device.supported()) return 0;
    device.setOwner(state.me?.sub);
    let taken = 0;
    for (const { key, meta, size } of items) {
      // As the phone's notification links to it (#t/phone-<key>).
      const id = `phone-${key}`;
      try {
        if (!(await device.has(id))) {
          const results = JSON.parse(await (await readPhonePart(key, "results")).text());
          const audio = meta.audio && size?.audio > 0
            ? new File([await readPhonePart(key, "audio")], meta.audio.name || meta.filename || "recording", { type: meta.audio.type || "" })
            : null;
          await device.save(meta, results, audio, { id, at: meta.completed_at, copied: true });
        }
        await shell.ivrit.dropPhoneResult({ key });
        taken++;
      } catch (err) {
        console.warn("phone transcript", key, err);
      }
    }
    return taken;
  });
  return takingPhone;
}

const PHONE_PIECE = 4 << 20;
async function readPhonePart(key, part) {
  const parts = [];
  for (let offset = 0; ; offset += PHONE_PIECE) {
    const { data } = await shell.ivrit.readPhoneResult({ key, part, offset, length: PHONE_PIECE });
    const bytes = Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
    parts.push(bytes);
    if (bytes.length < PHONE_PIECE) break;
  }
  return new Blob(parts);
}

// ---------------------------------------------------------------- appearance

// Light, dark, or the device's: theme.js keeps the choice and applies it.
function renderThemeSwitch() {
  const chosen = self.ivritTheme?.chosen() ?? "system";
  for (const button of document.querySelectorAll("[data-theme-choice]")) {
    button.setAttribute("aria-pressed", String(button.dataset.themeChoice === chosen));
  }
}

for (const button of document.querySelectorAll("[data-theme-choice]")) {
  button.addEventListener("click", () => {
    self.ivritTheme?.choose(button.dataset.themeChoice);
    renderThemeSwitch();
  });
}

// The phone's status and navigation bars follow: light icons on dark, dark on light.
function themeSystemBars() {
  shell?.systemBars.setStyle({ style: document.documentElement.dataset.theme === "dark" ? "DARK" : "LIGHT" }).catch(() => {});
}

addEventListener("themechange", themeSystemBars);
themeSystemBars();

// ---------------------------------------------------------------- clips in Drive

// Short transcripts - voice messages from Eliezer, recordings shared into the app -
// are kept in the user's Google Drive too, in a folder of their own, if they choose
// (asked once, changeable in Settings). The app has each of them in its inbox, and
// hands each new one to this site's server, which writes it there.
async function server(path, { method = "GET", body } = {}) {
  const token = await appToken();
  const res = await fetch(path, {
    method,
    credentials: "same-origin",
    headers: { ...(token ? { authorization: `Bearer ${token}` } : {}), ...(body ? { "content-type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new ApiError(res.status, await res.json().catch(() => ({})));
  return res.json();
}

async function loadSettings() {
  state.settings = await server("/settings").catch(() => null);
  return state.settings;
}

async function setClipsToDrive(on) {
  if (on && !state.settings?.driveConnected && !(await connectDrive())) return false;
  state.settings = await server("/settings", { method: "POST", body: { clipsToDrive: on } });
  saveClips();
  return true;
}

// Once, after signing in for the first time. Not over a sheet (linking WhatsApp,
// from #link): then it waits for another visit.
async function askClips() {
  const settings = await loadSettings();
  renderClipsSetting();
  if (!settings || settings.clipsToDrive !== null || $("sheet").open) return saveClips();
  const yes = await ask(t("clipsAsk"), { ok: t("clipsYes") });
  await setClipsToDrive(yes).catch(() => toast(t("error", "settings")));
  renderClipsSetting();
}

// Checked once on its own when the switch shows on; after that, on request.
let clipsChecked = false;

function renderClipsSetting() {
  for (const id of ["clips-drive", "clips-drive-inbox"]) {
    $(id).checked = Boolean(state.settings?.clipsToDrive);
    $(id).disabled = !state.settings;
  }
  $("clips-bar").hidden = !state.me || !state.settings;
  $("clips-check").hidden = !state.settings?.clipsToDrive;
  if (!state.settings?.clipsToDrive) {
    $("clips-folder").hidden = true;
    $("clips-connect").hidden = true;
    $("clips-status").textContent = state.settings ? t("clipsStatusOff") : "";
  } else if (!clipsChecked) checkClips();
}

// The way to see that it works: what the server finds in the Drive folder itself,
// not just what this device sent.
async function checkClips() {
  clipsChecked = true;
  $("clips-status").textContent = t("clipsChecking");
  $("clips-connect").hidden = true;
  try {
    await savingClips;
  } catch {}
  try {
    const r = await server("/clips/status");
    $("clips-status").textContent = r.count
      ? t("clipsStatus", r.count, new Date(r.last_saved_at).toLocaleString(locale()))
      : t("clipsStatusNone");
    if (r.folder_url) {
      $("clips-folder").href = r.folder_url;
      $("clips-folder").hidden = false;
    }
  } catch (err) {
    // Drive no longer connected: say so, and offer the way back rather than a code.
    const disconnected = err.status === 409;
    if (disconnected && state.settings) state.settings.driveConnected = false;
    $("clips-status").textContent = t(disconnected ? "clipsNotConnected" : "clipsCheckFailed");
    $("clips-connect").hidden = !disconnected;
  }
}
$("clips-check").addEventListener("click", checkClips);

$("clips-connect").addEventListener("click", async () => {
  if (!(await connectDrive())) return;
  await loadSettings();
  renderClipsSetting();
  saveClips();
  checkClips();
});

for (const id of ["clips-drive", "clips-drive-inbox"]) {
  $(id).addEventListener("change", async (event) => {
    const on = event.target.checked;
    event.target.disabled = true;
    try {
      if (!(await setClipsToDrive(on))) event.target.checked = !on;
      else if (on) checkClips();
    } catch {
      event.target.checked = !on;
      toast(t("error", "settings"));
    }
    renderClipsSetting();
  });
}

const isClip = (m) => m.kind === "transcript" && (isAppMessage(m) || m.source_id === ELIEZER);
let savingClips = null;

async function saveClips() {
  if (!state.settings?.clipsToDrive || !state.settings.driveConnected || savingClips || !state.messages) return;
  savingClips = (async () => {
    const saved = new Set((await store.getMeta("clips_saved")) ?? []);
    for (const m of state.messages.filter(isClip)) {
      if (saved.has(m.id)) continue;
      try {
        await server("/clips/save", {
          method: "POST",
          body: {
            id: m.id,
            title: m.title ?? null,
            text: m.body,
            origin: m.source_id === APP_SOURCE ? "app" : "whatsapp",
            created_at: new Date(m.created_at).toISOString(),
          },
        });
        saved.add(m.id);
      } catch (err) {
        // Drive is no longer connected: stop until it is.
        if (err.status === 409) state.settings.driveConnected = false;
        break;
      }
    }
    await store.setMeta("clips_saved", [...saved]);
  })().finally(() => (savingClips = null));
}

// ---------------------------------------------------------------- views

const VIEWS = ["inbox", "transcribe", "live", "sources", "settings", "search"];
// Signed out: what needs an account shows the landing (sign in) instead, as does
// "welcome", the first screen then.
const ACCOUNT_VIEWS = ["inbox", "sources", "search"];

// Settings is opened from the account menu (or a screen's link to it), over the
// screen it was opened from; Back returns there. Sources opened from Settings
// returns to Settings, which keeps where it came from.
let settingsFrom = null;
const settingsBack = () => (settingsFrom && settingsFrom !== "settings" ? settingsFrom : state.me ? "transcribe" : "welcome");

function showView(name) {
  if (!VIEWS.includes(name) && name !== "welcome") name = "inbox";
  closeAccountMenu();
  if (name === "settings" && state.view !== "settings" && state.view !== "sources") settingsFrom = state.view;
  state.view = name;
  renderAccountButtons();
  const signIn = !state.me && (name === "welcome" || ACCOUNT_VIEWS.includes(name) || (name === "transcribe" && !device.supported()));
  // Sources is reached from Messages (or Settings), and counts as part of it.
  const tab = name === "sources" ? sourcesFrom : name;
  for (const button of document.querySelectorAll("#tabs button")) {
    button.classList.toggle("active", button.dataset.view === tab);
    if (button.dataset.view === tab) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  for (const view of VIEWS) $(`view-${view}`).hidden = signIn || view !== name;
  $("landing").hidden = !signIn;
  // Transcribing (files, the editor) and search want the width of the screen.
  $("main").classList.toggle("wide", name === "transcribe" || name === "search");
  window.scrollTo({ top: 0 });
  rerender();
}

function rerender() {
  if (!state.me) {
    if (state.view === "transcribe") renderTranscribe();
    if (state.view === "settings") {
      renderLocaleSwitches();
      renderThemeSwitch();
      renderVersion().catch(() => {});
      renderFilesWhere().catch(() => {});
    }
    return;
  }
  if (state.view === "inbox") renderInbox();
  if (state.view === "transcribe") renderTranscribe();
  if (state.view === "sources") {
    renderSources();
    refreshCatalog().then(renderSources);
  }
  if (state.view === "settings") {
    renderWhatsapp();
    refreshCatalog().then(renderWhatsapp);
    renderAccount();
    renderVersion().catch(() => {});
    renderLocaleSwitches();
    renderThemeSwitch();
    renderPermission();
    renderDevices().catch(() => {});
    renderStorage();
    renderFilesWhere().catch(() => {});
    renderDiagnostics();
    loadSettings().then(renderClipsSetting);
    transcriptionSettings.render($("transcribe-settings-box"), transcriptionHost, (bootData) => {
      transcription.setBoot(bootData);
      state.localOnly = Boolean(bootData.localOnly);
      configureShell();
    }).catch(() => {});
    renderWatches();
  }
}

// Watched folders (Android): only where the shell can watch, and with Drive connected.
const canWatch = () => Boolean(shell && nativeStatus?.features?.includes("watchFolders"));
// The phone transcribes in the background itself (native, LocalTranscribeWorker).
const canTranscribeOnPhone = () => Boolean(shell && nativeStatus?.features?.includes("localTranscription"));
// My files kept on the phone (signed out, or without Drive): the phone transcribes
// into it too, and copies each transcript into a folder of the user's (the shell's
// "phoneFiles": takePhoneResults, transcription/folder.js).
const canKeepOnPhone = () => Boolean(shell && nativeStatus?.features?.includes("phoneFiles"));
if (shell) {
  folder.usePhone({
    available: canKeepOnPhone,
    state: () => shell.ivrit.filesFolder(),
    choose: () => shell.ivrit.chooseFilesFolder(),
    forget: () => shell.ivrit.forgetFilesFolder(),
    write: async (blob, name) => {
      const id = await stageOnPhone(blob);
      await shell.ivrit.copyToFilesFolder({ id, name, type: blob.type || "application/octet-stream" });
    },
  });
}
// The phone app may carry the on-device model: the page's own transcription (Live,
// and files on the iPhone) then reads it from there instead of downloading it.
if (shell) {
  useBundledModel({
    available: () => Boolean(nativeStatus?.features?.includes("bundledModel")),
    read: (name, offset, length) => shell.ivrit.readModel({ name, offset, length }).then((r) => r.data),
  });
}

// A file picked in the app, handed to the phone in pieces and transcribed there,
// in the background. The phone's progress comes back as "localTranscription".
// A file handed to the phone in pieces (a page cannot pass one otherwise): its
// id there, for transcribeStaged or saveStaged.
async function stageOnPhone(file, onHanded) {
  const { id } = await shell.ivrit.stageFile();
  const CHUNK = 512 * 1024;
  try {
    for (let at = 0; at < file.size; at += CHUNK) {
      const bytes = new Uint8Array(await file.slice(at, at + CHUNK).arrayBuffer());
      let binary = "";
      for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
      await shell.ivrit.appendStaged({ id, data: btoa(binary) });
      onHanded?.(Math.min(1, (at + CHUNK) / file.size));
    }
    return id;
  } catch (err) {
    shell.ivrit.discardStaged({ id }).catch(() => {});
    throw err;
  }
}

async function transcribeOnPhone(file, { folder, saveAudio, origin }, onHanded) {
  const id = await stageOnPhone(file, onHanded);
  try {
    return await shell.ivrit.transcribeStaged({ id, name: file.name, type: file.type || "", folder: folder || "", saveAudio, origin: origin || "upload" });
  } catch (err) {
    shell.ivrit.discardStaged({ id }).catch(() => {});
    throw err;
  }
}

// Saving a file (an export, a recording). A browser downloads it; the app cannot,
// so the phone saves it: into Downloads on Android, through the share sheet on
// iPhone. Resolves to where it went ("downloaded", "downloads", "shared"), or
// null when it could not be saved (the user was told).
async function saveFile(blob, name) {
  if (!shell) {
    const url = URL.createObjectURL(blob);
    const a = el("a", { href: url, download: name });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    return "downloaded";
  }
  try {
    if (!nativeStatus?.features?.includes("saveFiles")) {
      // An app from before saving: the page's own share sheet, where there is one.
      const file = new File([blob], name, { type: blob.type });
      if (!navigator.canShare?.({ files: [file] })) {
        toast(t("saveNeedsUpdate"));
        return null;
      }
      await navigator.share({ files: [file] });
      return "shared";
    }
    const id = await stageOnPhone(blob);
    const { saved } = await shell.ivrit.saveStaged({ id, name, type: blob.type || "application/octet-stream" });
    if (saved === "downloads") toast(t("savedToDownloads", name));
    return saved;
  } catch (err) {
    if (err?.name !== "AbortError") toast(t("saveFailed"));
    return null;
  }
}

async function renderWatches() {
  const panel = $("watch-panel");
  panel.hidden = !canWatch() || !(await showTranscribeApp().catch(() => false));
  if (!panel.hidden) watches.render($("watch-settings-box"), transcriptionHost, shell.ivrit).catch(() => {});
}

// ---------------------------------------------------------------- wiring

for (const button of document.querySelectorAll("#tabs button")) {
  button.addEventListener("click", () => showView(button.dataset.view));
}

for (const button of document.querySelectorAll("[data-locale]")) {
  button.addEventListener("click", () => changeLocale(button.dataset.locale));
}

// The inbox's search field opens the search screen, on messages to start with.
$("search").addEventListener("input", (event) => {
  const query = event.target.value;
  event.target.value = "";
  state.query = "";
  if (query.trim()) openSearch({ query, where: ["message"] });
});

$("open-sources").addEventListener("click", openSources);
$("sources-back").addEventListener("click", () => showView(sourcesFrom));
$("settings-back").addEventListener("click", () => showView(settingsBack()));
$("mark-all").addEventListener("click", () => read(state.messages.filter((m) => !m.read).map((m) => m.id)));

$("enable").addEventListener("click", async () => {
  await enableNotifications();
  renderPermission();
  renderDevices().catch(() => {});
  renderDiagnostics();
});

// The pop-up test. A notification arrives while the app is closed, and the
// user says what they saw: whether it popped up is the phone's per-app setting,
// which no web page can read or change, so the fix is to show them where it is.
const TEST_DELAY_SECONDS = 10;
let popupTestTimer = null;
let popupAskTimer = null;

function popupKind() {
  const { os } = platform();
  return os === "ios" ? "Ios" : os === "android" ? "Android" : "Desktop";
}

function stepsPanel(title, lead, steps, again) {
  return el("div", { class: "help" }, [
    el("h3", { text: title }),
    el("p", { class: "muted", text: lead }),
    el("ol", {}, steps.map((step) => el("li", { text: step }))),
    el("div", { class: "row" }, [el("button", { class: "btn", type: "button", text: t("testAgain"), onclick: again })]),
  ]);
}

function showPopupTest(...children) {
  const box = $("popup-test");
  box.replaceChildren(...children);
  box.hidden = !children.length;
}

function askPopupResult() {
  const answer = (kind) => () => {
    if (kind === "popped") {
      showPopupTest();
      return toast(t("testAllGood"));
    }
    if (kind === "list") {
      if (shell) return showPopupTest(helpPanel("nopopup"));
      return showPopupTest(stepsPanel(t("popupHelpTitle"), t("popupHelpLead"), t(`popup${popupKind()}`), runPopupTest));
    }
    // Nothing at all: a block we can see explains it first; otherwise it is the device.
    const trouble = notificationTrouble();
    if (trouble) return showPopupTest(helpPanel(trouble, { retry: runPopupTest }));
    // In the iPhone app, not a Home Screen web app: no Safari to leave.
    const kind = shell && popupKind() === "Ios" ? "IosApp" : popupKind();
    showPopupTest(stepsPanel(t("nothingHelpTitle"), t("nothingHelpLead"), t(`nothing${kind}`), runPopupTest));
  };
  showPopupTest(
    el("p", { class: "step-label", text: t("testAsk") }),
    el("div", { class: "stack" }, [
      el("button", { class: "btn", type: "button", text: t("testPopped"), onclick: answer("popped") }),
      el("button", { class: "btn", type: "button", text: t("testListOnly"), onclick: answer("list") }),
      el("button", { class: "btn", type: "button", text: t("testNothing"), onclick: answer("nothing") }),
    ])
  );
}

async function runPopupTest() {
  clearInterval(popupTestTimer);
  clearTimeout(popupAskTimer);
  let sent;
  try {
    sent = await post("/api/test", { delay_seconds: TEST_DELAY_SECONDS });
  } catch (err) {
    return toast(t("error", err.message));
  }
  if (!sent.devices) return toast(t("testSent", 0));
  // Counted against the clock, not ticks: timers sleep while the app is in the
  // background, which is exactly where the user is meant to be.
  const due = Date.now() + sent.delay_seconds * 1000;
  const count = el("b", { class: "countdown" });
  const tick = () => {
    const left = Math.ceil((due - Date.now()) / 1000);
    if (left > 0) return void (count.textContent = `0:${String(left).padStart(2, "0")}`);
    clearInterval(popupTestTimer);
    // A few seconds' grace for delivery before asking.
    popupAskTimer = setTimeout(askPopupResult, Math.max(0, due + 4000 - Date.now()));
  };
  showPopupTest(
    el("p", { class: "step-label" }, [`${t("testLeave")} `, count, ". ", t("testWatch")]),
    el("button", {
      class: "btn quiet small",
      type: "button",
      text: t("testCancel"),
      onclick: () => {
        clearInterval(popupTestTimer);
        clearTimeout(popupAskTimer);
        showPopupTest();
      },
    })
  );
  tick();
  popupTestTimer = setInterval(tick, 500);
}

$("test").addEventListener("click", runPopupTest);

$("clear-history").addEventListener("click", async () => {
  if (!(await ask(t("clearConfirm"), { ok: t("delete"), danger: true }))) return;
  const ids = (await store.all()).map((m) => m.id);
  await store.remove(ids);
  await loadMessages();
  renderStorage();
  toast(t("cleared"));
});

// From Settings, and wherever the app finds itself on the wrong Google account.
async function signOut() {
  const anonymous = state.me.kind === "anonymous";
  if (!(await ask(anonymous ? t("signOutAnonConfirm") : t("signOutConfirm"), { ok: t("signOut"), danger: anonymous }))) return;
  // Whatever the device's own cleanup runs into, signing out still happens.
  await forgetThisDevice().catch((err) => console.warn("forgetThisDevice", err));
  return leaveApp();
}

$("delete-account").addEventListener("click", async () => {
  if (!(await ask(t("deleteConfirm"), { ok: t("deleteAccount"), danger: true }))) return;
  // This site's server first (quota, settings, its Drive access), while the
  // session still stands; then the inbox account.
  const token = await appToken().catch(() => null);
  await fetch("/account/delete", {
    method: "POST",
    credentials: "same-origin",
    headers: token ? { authorization: `Bearer ${token}` } : {},
  }).catch(() => {});
  // Before the inbox account goes: once it has, Communicator answers nothing
  // for this session. Whatever the device's own cleanup runs into, the account
  // is still deleted and the app left.
  await forgetThisDevice().catch((err) => console.warn("forgetThisDevice", err));
  await del("/api/me").catch(() => {});
  return leaveApp();
});

$("sheet-close").addEventListener("click", closeSheet);
$("sheet").addEventListener("close", clearSheetTimers);
$("sheet").addEventListener("click", (event) => {
  // A tap on the backdrop closes the sheet, as on every phone.
  if (event.target === $("sheet")) closeSheet();
});

addEventListener("scroll", () => document.querySelector(".bar").classList.toggle("scrolled", scrollY > 4), { passive: true });

// In the app: a message arrived (natively, so only the server has it until
// synced), a notification was tapped, files were shared in, or Firebase
// replaced the device's token.
if (shell) {
  shell.ivrit.addListener("push", () => {
    if (!state.me) return;
    refreshInbox();
    showBroadcasts();
  });
  shell.ivrit.addListener("opened", ({ id, link }) => {
    // Signed out, a transcript the phone made (My files on the phone).
    if (!state.me && link && canKeepOnPhone()) return openOwnLink(link);
    if (!state.me) return;
    if (link) openOwnLink(link);
    else if (id) location.hash = `#m/${encodeURIComponent(id)}`;
  });
  // Recordings transcribed on the phone, as they go: their cards in My files.
  shell.ivrit.addListener("localTranscription", (item) => transcription.deviceJob(item));
  shell.ivrit.addListener("shared", () => {
    if (state.me || (canKeepOnPhone() && canTranscribeOnPhone())) takeShared();
    else showSharedSignedOut();
  });
  // From the background transcription: refused for good, or on its way / done
  // (then the next look at Eliezer's jobs shows it).
  shell.ivrit.addListener("transcription", async ({ uploadId, state: progress, error }) => {
    if (progress === "failed" && ["too_large", "unsupported"].includes(error)) await failUpload(uploadId, error);
    await loadMessages();
    if (state.view === "inbox") renderInbox();
    watchJobs();
  });
  // A long recording on its way into My files: queued there, refused, or the sign-in
  // (Drive) is gone.
  shell.ivrit.addListener("fileUpload", async ({ state: progress, error }) => {
    if (progress === "signin") {
      showView("transcribe");
      $("transcribe-connect").hidden = false;
    } else if (progress === "failed") {
      toast(t("fileUploadFailed"));
    } else if (progress === "device") {
      toast(t("onPhoneInstead"));
    }
    if (state.view === "transcribe") transcription.refresh();
  });
  // Only Android's shell sends these ("watchFolders"); its status is not known yet here.
  shell.ivrit.addListener("watch", () => canWatch() && watches.changed());
  shell.ivrit.addListener("pushToken", () => {
    localStorage.removeItem("reconciled_at");
    if (state.me) reconcile();
  });
  // A link to this site opened in the app (Android's app links, iPhone's
  // universal links): go there.
  shell.app.addListener("appUrlOpen", ({ url }) => openLaunchLink(url));
  // Android's back button: back a step in the app, never out of it by surprise.
  shell.app.addListener("backButton", ({ canGoBack }) => goBack(canGoBack));
  shell.app.addListener("resume", () => backInFront());
}

function openLaunchLink(url) {
  let target;
  try {
    target = new URL(url, location.href);
  } catch {
    return;
  }
  if (target.origin !== location.origin || target.href === location.href) return;
  if (target.search && target.search !== location.search) return location.assign(target.href);
  if (target.hash.startsWith("#m/")) location.hash = target.hash;
  else openOwnLink(target.href);
}

function goBack(canGoBack) {
  // A recording or a live session goes on until the user stops it.
  if (transcription.capturing() || live.busy()) return toast(t("backWhileRecording"));
  // An open sheet or dialog closes first, as if dismissed.
  const dialog = [...document.querySelectorAll("dialog[open]")].at(-1);
  if (dialog) {
    const cancel = new Event("cancel", { cancelable: true });
    dialog.dispatchEvent(cancel);
    if (!cancel.defaultPrevented && dialog.open) dialog.close("");
    return;
  }
  if (state.view === "search") return showView(searchFrom);
  if (state.view === "sources") return showView(sourcesFrom);
  if (state.view === "settings") return showView(settingsBack());
  // The first screen: signed in, Transcribe; signed out, the landing.
  if (state.view === "welcome") return shell.app.minimizeApp().catch(() => {});
  if (state.view !== "transcribe") return showView(state.me ? "transcribe" : "welcome");
  // In Transcribe: a transcript or a folder goes back to where it was opened from.
  if (location.hash) {
    if (canGoBack) history.back();
    else location.hash = "";
    return;
  }
  if (!state.me) return showView("welcome");
  // The main screen: the app goes to the background, as from any app's first screen.
  shell.app.minimizeApp().catch(() => {});
}

// A push that arrives while the app is open lands in the store via the
// service worker; this only has to show it.
navigator.serviceWorker?.addEventListener("message", (event) => {
  if (!state.me) return;
  if (event.data?.type === "push") {
    refreshInbox({ fromServer: false });
    showBroadcasts();
  }
  // A notification clicked while this page was open: its message.
  if (event.data?.type === "open") location.hash = `#m/${encodeURIComponent(event.data.id)}`;
});

addEventListener("hashchange", () => openSettingsFromHash(location.hash) || openLinkFromHash(location.hash) || openFromHash());

// Back in front: from Android's settings perhaps, having changed exactly this.
// The WebView is not always told (no visibilitychange), so the app's own
// resume says it too; one look serves both.
let lookingAgain = null;
async function backInFront() {
  if (!state.me || lookingAgain) return;
  lookingAgain = lookAgain().finally(() => (lookingAgain = null));
}
async function lookAgain() {
  if (shell) {
    await notify.refresh();
    if (state.inNotificationSettings) {
      fetch("/lab/report?kind=notify-back", { method: "POST", body: JSON.stringify({ status: nativeStatus }) }).catch(() => {});
    }
    // Turned on there, as Enable sent the user to do: this device is registered.
    if (state.inNotificationSettings && notify.permission() === "granted") await enableNotifications();
    state.inNotificationSettings = false;
    if (state.view === "settings") {
      renderPermission();
      renderDevices().catch(() => {});
    }
    watchJobs();
    // Turbo given up on while the app was in the background.
    tellNoTurboOnce();
  }
  reconcile();
  refreshInbox();
  showBroadcasts();
}
document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && backInFront());

// A different account on this browser must never see the previous one's
// messages.
async function claimStore(sub) {
  const owner = await store.getMeta("owner");
  if (owner && owner !== sub) {
    await store.clear();
    await library.clear();
  }
  if (owner !== sub) await store.setMeta("owner", sub);
}

function showSharedSignedOut() {
  document.body.dataset.started = "1";
  history.replaceState(null, "", location.pathname);
  $("view-transcribe").hidden = false;
  $("transcribe-back").hidden = false;
  renderTranscribe();
}

$("transcribe-back").addEventListener("click", () => {
  $("view-transcribe").hidden = true;
  $("transcribe-back").hidden = true;
  $("landing").hidden = false;
});

function signInLink(node) {
  node.href = "#";
  node.addEventListener("click", (event) => {
    event.preventDefault();
    signInWithGoogle();
  });
  return node;
}

// Signing out of the app forgets the Google account chosen on the phone; there
// is no session of Communicator's to end.
async function leaveApp() {
  writeSession(null);
  transcription.forgetSeen();
  // The server's own sign-in (Drive, for transcribing) ends with it.
  await fetch("/logout", { method: "POST", credentials: "same-origin" }).catch(() => {});
  await shell?.ivrit.forgetGoogle().catch(() => {});
  location.replace("/");
}

// What a notification needs to show while the app is closed.
function configureShell() {
  shell?.ivrit
    .configure({
      // Native notifications know Hebrew and English.
      locale: hebrewScript(locale()) ? "he" : locale(),
      communicator: config.communicator,
      sources: state.catalog.sources.map(({ id, name, name_he }) => ({ id, name, name_he: name_he ?? null })),
      // For watched folders, which upload in the background for months: this site,
      // and the app's session (renewed here whenever the app opens).
      site: location.origin,
      appToken: readSession()?.token ?? "",
      // Transcribing on the devices only: shared recordings and watched folders too.
      ...(state.localOnly === undefined ? {} : { localOnly: state.localOnly }),
    })
    .catch(() => {});
}

// A language the link asked for (?lang=he, as transcribe.ivrit.ai's banner sends):
// chosen over the account's, as if picked here.
function askedLocale() {
  const asked = new URLSearchParams(location.search).get("lang");
  return LOCALES.includes(asked) ? asked : null;
}

// Kept in the address until signed in, so it survives the sign-in's reload.
function dropAskedLocale() {
  const params = new URLSearchParams(location.search);
  params.delete("lang");
  const query = params.toString();
  history.replaceState(null, "", location.pathname + (query ? `?${query}` : "") + location.hash);
}

// The link the app was opened with stays the activity's: not again on a reload.
function launchedOnce(url) {
  try {
    if (sessionStorage.getItem("launch_url") === url) return false;
    sessionStorage.setItem("launch_url", url);
  } catch {}
  return true;
}

// On a phone the bar folds away (styles.css). A Galaxy S25's app once drew it
// anyway, with the mark several times its size, though Chrome at the same width
// folds it: if a narrow screen shows it again, what the page saw goes to the log
// (once a session), to find out why.
function reportUnfoldedBar() {
  requestAnimationFrame(() => {
    const bar = document.querySelector(".bar");
    if (!matchMedia("(max-width: 719px)").matches || bar.getBoundingClientRect().height < 1) return;
    if (sessionStorage.getItem("bar-reported")) return;
    sessionStorage.setItem("bar-reported", "1");
    const mark = document.querySelector(".brand img").getBoundingClientRect();
    const sheets = [...document.styleSheets].map((sheet) => {
      try {
        return `${sheet.href}: ${sheet.cssRules.length} rules`;
      } catch {
        return `${sheet.href}: unreadable`;
      }
    });
    const body = {
      width: innerWidth,
      clientWidth: document.documentElement.clientWidth,
      dpr: devicePixelRatio,
      bar: bar.getBoundingClientRect().height,
      mark: [mark.width, mark.height],
      body: document.body.className,
      barStyle: getComputedStyle(bar).height,
      sheets,
    };
    fetch("/lab/report?kind=layout-bar", { method: "POST", body: JSON.stringify(body) }).catch(() => {});
  });
}

// Signed out: the tabs, with Live working (it needs no account) and the others
// asking to sign in.
async function showSignedOut() {
  state.me = null;
  document.body.classList.add("app", "signed-out");
  document.body.dataset.started = "1";
  $("tabs").hidden = false;
  $("account-bar").hidden = false;
  reportUnfoldedBar();
  if (canKeepOnPhone()) {
    // No session for the phone to send anything with: My files stays on the phone.
    shell.ivrit.configure({ appToken: "", filesOnPhone: true }).catch(() => {});
    // A notification's link: a transcript the phone made.
    const opened = await shell.ivrit.takeOpened().catch(() => null);
    if (opened?.link) history.replaceState(null, "", `/${opened.link}`);
  }
  await mountLive();
  showView(liveFirst() ? "live" : location.hash === "#transcribe" || (canKeepOnPhone() && /^#[tf]\//.test(location.hash)) ? "transcribe" : "welcome");
  // Recordings shared into the app meanwhile, and those the phone is still transcribing.
  if (canKeepOnPhone() && canTranscribeOnPhone()) {
    shell.ivrit.localTranscriptions().then(({ items }) => items.forEach((item) => transcription.deviceJob(item))).catch(() => {});
    takeShared();
  }
}

async function start() {
  // Opened at a shared file's link: the same page, at its address (kept through signing in).
  if (ownLinkHash(location) !== location.hash) history.replaceState(null, "", `/${ownLinkHash(location)}`);
  signInLink($("signin"));
  // The phone's notification settings (up to 3 s in the app) and the session,
  // together rather than one after the other.
  const notifyKnown = notify.refresh();
  const signedIn = (async () => (await appToken()) || (!shell && (await sessionFromCookie())))();
  const asked = askedLocale();
  setLocale(detectLocale(asked));
  renderLocaleSwitches();
  // Signed in is having a session: no call to Google, no account sheet. In a
  // browser the server may know this browser already (its cookie).
  const session = await signedIn;
  // Transcribing's first answers (the list, the folders, the quota) are asked for
  // now, while the account and the inbox load.
  if (session) transcribeApi.prefetch();
  await notifyKnown;
  countOpens();
  if (!session) return showSignedOut();
  try {
    state.me = await api("/api/me");
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) {
      // A session no longer accepted (say, a new signing key): sign in again.
      writeSession(null);
      return showSignedOut();
    }
    // Offline with a session we cannot check: show what is on the device.
    const owner = await store.getMeta("owner").catch(() => null);
    if (!owner) return showSignedOut();
    state.me = { sub: owner, kind: "unknown", offline: true };
    toast(t("offline"));
  }

  setLocale(detectLocale(asked ?? state.me.locale));
  renderLocaleSwitches();
  if (asked) {
    dropAskedLocale();
    const account = hebrewScript(asked) ? "he" : asked;
    if (!state.me.offline && state.me.locale !== account) patch("/api/me", { locale: account }).catch(() => {});
  }
  await store.setMeta("locale", locale()).catch(() => {});
  await claimStore(state.me.sub);
  store.pruneTombstones().catch(() => {});
  navigator.storage?.persist?.().catch(() => {});

  document.body.classList.add("app");
  document.body.dataset.started = "1";
  $("landing").hidden = true;
  $("tabs").hidden = false;
  $("account-bar").hidden = false;
  reportUnfoldedBar();

  state.catalog = (await store.getMeta("catalog")) ?? state.catalog;
  await loadMessages();
  await mountLive();
  // Transcribing is the main screen; messages have their own tab.
  showView(liveFirst() ? "live" : "transcribe");

  if (location.hash === "#upgraded") {
    history.replaceState(null, "", location.pathname);
    toast(t("upgraded"));
  }
  if (state.me.offline) return;

  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
  await refreshCatalog();
  configureShell();
  await refreshInbox();
  const opened = await shell?.ivrit.takeOpened().catch(() => null);
  if (opened?.id) history.replaceState(null, "", `/#m/${encodeURIComponent(opened.id)}`);
  if (opened?.link) history.replaceState(null, "", `/${opened.link}`);
  // Opened by a link to this site (Android's app links): there, once.
  const launch = await withTimeout(shell?.app.getLaunchUrl().catch(() => null) ?? Promise.resolve(null), 2000, null);
  if (launch?.url && launchedOnce(launch.url)) {
    const target = new URL(launch.url, location.href);
    if (target.origin === location.origin) {
      const hash = ownLinkHash(target);
      history.replaceState(null, "", hash === target.hash ? target.pathname + target.search + target.hash : `/${hash}`);
    }
  }
  // Recordings the phone is still transcribing (begun while the page was closed).
  if (canTranscribeOnPhone()) {
    shell.ivrit.localTranscriptions().then(({ items }) => items.forEach((item) => transcription.deviceJob(item))).catch(() => {});
  }
  if (!openSettingsFromHash(location.hash) && !openLinkFromHash(location.hash)) await openFromHash();
  if (shell) await takeShared();
  watchJobs();
  if (location.hash === "#transcribe" || /^#([tfs]\/|admin$)/.test(location.hash)) {
    if (!/^#([tfs]\/|admin$)/.test(location.hash)) history.replaceState(null, "", location.pathname + location.search);
    showView("transcribe");
  }
  // A transcript's link (a notification, or a link from transcribe.ivrit.ai).
  if (new URLSearchParams(location.search).has("results")) showView("transcribe");
  reconcile();
  if (!(await showBroadcasts()) && !(await tellNoTurboOnce()) && !(await announceNotifications())) askClips();
  // The question waits for another visit, but the bar in Messages shows now.
  else loadSettings().then(() => (renderClipsSetting(), saveClips()));
}

start();
