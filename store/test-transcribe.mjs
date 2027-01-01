// The app in a browser, signed in, transcribing in its Transcribe tab (web/transcription/):
// Communicator (its test harness, COMMUNICATOR_DIR or ../notifier), the hub, a fake
// RunPod and the app's Python server (server/tests/stack.py). Screens go to OUT.
//
//   SERVER_PYTHON=... ELIEZER_PYTHON=... node store/test-transcribe.mjs
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import path from "node:path";
import { chromium } from "playwright-core";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
// Python with server/requirements-xhost.txt (and psycopg); ELIEZER_PYTHON, the hub's.
const PYTHON = process.env.SERVER_PYTHON ?? "python3";
const OUT = process.env.OUT ?? (await import("node:os")).tmpdir();
const SAMPLE = path.join(OUT, "sample.ogg");
(await import("node:child_process")).execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=40", "-c:a", "libopus", "-b:a", "24k", SAMPLE]);
// The fake microphone hears Hebrew (the fixture, as WAV, which Chromium wants).
const MIC = path.join(OUT, "hebrew-mic.wav");
(await import("node:child_process")).execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-i", path.join(ROOT, "store/fixtures/hebrew-12s.ogg"), "-ac", "1", "-ar", "48000", MIC]);
const COMMUNICATOR = path.resolve(process.env.COMMUNICATOR_DIR ?? path.join(ROOT, "../notifier"));
const { ADMIN_EMAIL, createUser, freshDatabase, startApp, startFcmService } = await import(path.join(COMMUNICATOR, "test/harness.js"));
const CHROME = process.env.CHROME ?? `${process.env.HOME}/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome`;

const appPort = 33000 + Math.floor(Math.random() * 2000);
const origin = `http://localhost:${appPort}`;
const pool = await freshDatabase();
// Firebase, faked: the phone app's device registers through it.
const fcm = await startFcmService();
const comm = await startApp({ APP_ORIGINS: origin, APP_TOKEN_ISSUER: origin, FCM_SERVICE_ACCOUNT: JSON.stringify(fcm.account), FCM_API_BASE: fcm.origin });
// The app's own source at Communicator, which tells the user a transcript is ready.
const admin = await createUser(pool, { email: ADMIN_EMAIL });
const created = await comm.call("POST", "/api/admin/sources", { cookie: admin.cookie, body: { id: "ivrit-app-server", name: "ivrit.ai", link_methods: [] } });
await comm.call("PATCH", "/api/admin/sources/ivrit-app-server", { cookie: admin.cookie, body: { addresses_accounts: true } });
// Eliezer, which the user links with a code (Sources).
const eliezer = await comm.call("POST", "/api/admin/sources", {
  cookie: admin.cookie,
  body: { id: "eliezer", name: "Eliezer", name_he: "אליעזר", link_methods: [{ label: "Open WhatsApp", label_he: "פתיחת וואטסאפ", url_template: "https://wa.me/972559571223?text=link%20{code}", text_template: "link {code}" }] },
});
// ...and one that was registered with no way to send it a code: never offered.
await comm.call("POST", "/api/admin/sources", { cookie: admin.cookie, body: { id: "codeless", name: "Codeless", link_methods: [] } });
await pool.end();
const stack = spawn(PYTHON, ["-u", path.join(ROOT, "server/tests/stack.py"), String(appPort), comm.origin], {
  stdio: ["ignore", "pipe", "inherit"],
  // ada is the app server's admin (the admin page's checks); dana, the user throughout, is not.
  env: { ...process.env, COMMUNICATOR_SOURCE_KEY: created.json.key, ADMIN_EMAILS: "ada@example.com" },
});
const info = await new Promise((resolve) => createInterface({ input: stack.stdout }).on("line", (l) => l.startsWith("{") && resolve(JSON.parse(l))));

const results = [];
const check = (name, ok, detail = "") => {
  results.push(ok);
  console.log(`${ok ? "PASS" : "FAIL"} ${name}${ok || !detail ? "" : `  [${detail}]`}`);
};
// Settings is in the account menu: the circle (the bar's on a wide screen, the
// screen's own on a phone), then its first row.
const openSettings = async (p) => {
  await p.locator(".account-btn:visible").first().click();
  await p.locator("#account-menu[open] .account-row").first().click();
};

// A fake microphone, allowed without asking, for recording.
const browser = await chromium.launch({ executablePath: CHROME, args: ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream", `--use-file-for-fake-audio-capture=${MIC}`] });
try {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, locale: "he-IL", acceptDownloads: true, permissions: ["microphone"] });
  await context.addInitScript((session) => {
    if (!localStorage.getItem("app_session")) localStorage.setItem("app_session", JSON.stringify({ ...session, renewed_at: Date.now() }));
  }, info.session);
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
  const shot = (name) => page.screenshot({ path: path.join(OUT, `bt-${name}.png`) });
  const server = (url, init) => page.evaluate(async ([url, init]) => {
    const res = await fetch(url, { credentials: "same-origin", ...init });
    return { status: res.status, body: await res.json().catch(() => null) };
  }, [url, init ?? {}]);

  await page.goto(`${origin}/__test/login?email=dana@example.com&sub=dana-sub&to=/%23transcribe`);
  // First run: keep short recordings in Drive? Yes.
  const asked = await page.waitForSelector("dialog[open]", { timeout: 20000 }).catch(() => null);
  check("the first run asks whether to keep short recordings in Drive", Boolean(asked) && (await asked.textContent()).includes("Drive"));
  if (asked) await page.click("#confirm-ok");

  // --- the list
  const listed = await page.waitForSelector("#tr-feed", { timeout: 30000 }).catch(() => null);
  check("the Transcribe tab shows the user's transcripts", Boolean(listed), errors.join(" | "));
  await page.waitForTimeout(1200);
  check("with nothing yet, it says so", (await page.locator("#tr-feed .empty").count()) === 1);
  check("its title and quota are the app's", (await page.locator("#tr-list .title").textContent()) === "תמלול"
    && /השבוע/.test(await page.locator("#tr-quota").textContent()), await page.locator("#tr-quota").textContent());
  await shot("1-list-empty");

  // --- a new transcription, through the sheet
  await page.setInputFiles("#tr-input", SAMPLE);
  const sheet = await page.waitForSelector("#sheet[open] .tr-new", { timeout: 5000 }).catch(() => null);
  check("choosing a file opens the app's sheet, with the language and keeping the audio", Boolean(sheet)
    && (await page.locator("#sheet .tr-select").inputValue()) === "he");
  check("...not where to transcribe (Settings' choice), nor sharing with ivrit.ai (a transcript's own screen, once made)",
    (await page.locator("#sheet .tr-where").count()) === 0 && !(await page.locator("#sheet .tr-new").innerText()).includes("לשתף")
    && !(await page.locator("#sheet .tr-new").innerText()).includes("יתומלל במכשיר הזה"));
  await shot("2-sheet");
  await page.click("#sheet .tr-new button[type=submit]");
  const onItsWay = await page.waitForSelector("#tr-feed .tr-file .tag.accent, #tr-feed .tr-file .tag", { timeout: 10000 }).catch(() => null);
  check("the file shows in the list on its way", Boolean(onItsWay));
  let ready = null;
  for (let i = 0; i < 60 && !ready; i++) {
    await page.waitForTimeout(1500);
    const toc = await server("/appdata/toc");
    ready = toc.body?.entries?.find((e) => e.status === "Ready") ?? null;
  }
  check("it is transcribed and ready", Boolean(ready));
  await page.waitForSelector("#tr-feed .tr-file.openable", { timeout: 15000 }).catch(() => null);
  check("the list shows it ready, by name", (await page.locator("#tr-feed .tr-file.openable .msg-title").first().textContent()) === "sample.ogg");
  await shot("3-list");

  // --- the transcript
  await page.click("#tr-feed .tr-file.openable");
  const reader = await page.waitForSelector("#tr-reader #tr-text .tr-seg", { timeout: 20000 }).catch(() => null);
  check("it opens as a screen of its own, with the text by speaker", Boolean(reader)
    && (await page.locator("#tr-text").textContent()).includes("תמלול") && (await page.locator("#tr-text .tr-who").count()) > 0);
  check("...its link is its own (#t/<id>)", page.url().includes(`#t/${ready?.results_id}`), page.url());
  check("...with its audio", (await page.locator("#tr-audio").count()) === 1);
  await shot("4-transcript");

  // display: timestamps on
  await page.click(".tr-toolbar button:has(use[href='#i-display'])");
  await page.click("#sheet .seg button:has-text('כולל קודי זמן')");
  check("display options apply at once (timestamps)", (await page.locator("#tr-text .tr-range").count()) > 0);
  await page.click("#sheet-close");
  await page.click(".tr-toolbar button:has(use[href='#i-display'])");
  await page.click("#sheet .seg button:has-text('ללא קודי זמן')");
  await page.click("#sheet-close");

  // statistics
  await page.click(".tr-toolbar button:has(use[href='#i-chart'])");
  check("statistics, in a sheet", (await page.locator("#sheet .tr-figure").count()) >= 5);
  await page.click("#sheet-close");

  // how it was made
  await page.click(".tr-toolbar button:has(use[href='#i-info'])");
  const madeServer = await page.locator("#sheet .tr-made").textContent().catch(() => "");
  check("how it was made, in a sheet: the servers, and the model", madeServer.includes("בשרתים של ivrit.ai") && madeServer.includes("whisper"), madeServer);
  await page.click("#sheet-close");

  // export
  await page.click(".tr-toolbar button:has(use[href='#i-download'])");
  const [download] = await Promise.all([page.waitForEvent("download", { timeout: 10000 }).catch(() => null), page.click("#sheet .tr-choice:has-text('SRT')")]);
  check("export: SRT", download?.suggestedFilename() === "sample.srt", download?.suggestedFilename());

  // --- editing: a sentence and a speaker's name, saved as transcribe.ivrit.ai saves them
  await page.click(".tr-toolbar button:has(use[href='#i-edit'])");
  await page.waitForSelector("#tr-text.editing .tr-seg[contenteditable]");
  const seg = page.locator("#tr-text .tr-seg").first();
  await seg.click();
  await page.keyboard.press("End");
  await page.keyboard.type(" ותוקן");
  await page.click("#tr-text .tr-who");
  await page.fill("#sheet .tr-input", "דנה");
  await page.click("#sheet form button[type=submit]");
  await shot("5-editing");
  await page.click(".tr-editbar .btn.primary");
  await page.waitForTimeout(1000);
  const saved = await server(`/appdata/edits/${ready?.results_id}`);
  check("edits are saved in transcribe.ivrit.ai's format", saved.body?.edits?.["0"]?.endsWith("ותוקן")
    && saved.body?.speakerNames?.SPEAKER_00 === "דנה" && JSON.stringify(saved.body?.speakerSwaps) === "{}", JSON.stringify(saved.body));
  check("...and show: the new name, marked edited", (await page.locator("#tr-text .tr-who").first().textContent()) === "דנה"
    && (await page.locator(".tr-edited").count()) === 1);
  await page.click(".tr-modes button:nth-child(3)");
  await page.waitForSelector("#tr-text ins", { timeout: 5000 }).catch(() => null);
  check("comparing shows what changed", (await page.locator("#tr-text ins").count()) > 0);
  await shot("6-compare");
  await page.click(".tr-modes button:nth-child(1)");

  // --- choosing sentences and giving them to another speaker together (then dropped)
  await page.click(".tr-toolbar button:has(use[href='#i-edit'])");
  await page.click(".tr-editbar button:has-text('בחירת משפטים')");
  await page.click("#tr-text .tr-seg.pickable");
  const picked = await page.locator("#tr-text .tr-seg.picked").count();
  const pickedBar = await page.locator(".tr-editbar strong").textContent();
  await shot("6b-picking");
  await page.click(".tr-editbar .btn.primary");
  await page.locator("#sheet .tr-who").last().click();
  const after = await page.locator("#tr-text .tr-who").first().textContent();
  check("sentences chosen together go to another speaker together", picked === 1 && pickedBar === "נבחרו: 1"
    && after !== "דנה" && (await page.locator(".tr-editbar button:has-text('בחירת משפטים')").count()) === 1, `${picked} ${pickedBar} ${after}`);
  await page.click(".tr-editbar button:has-text('ביטול')");
  await page.click("#confirm-ok");
  await page.waitForSelector(".tr-toolbar", { timeout: 5000 }).catch(() => null);

  // --- back to the list, and the language
  await page.click(".tr-back");
  await page.waitForSelector("#tr-list:not([hidden])");
  check("back returns to the list", !page.url().includes("#t/"));

  // --- recording: heard, saved or deleted before it is sent
  await page.click("#tr-list button:has(use[href='#i-mic'])");
  await page.click("#sheet .tr-choice:has(use[href='#i-mic'])");
  await page.waitForSelector("#sheet button:has(use[href='#i-stop'])", { timeout: 10000 }).catch(() => null);
  await page.waitForTimeout(2500);
  const leaving = await page.evaluate(() => {
    const event = new Event("beforeunload", { cancelable: true });
    dispatchEvent(event);
    return event.defaultPrevented;
  });
  check("leaving mid-recording asks first", leaving);
  await page.click("#sheet button:has(use[href='#i-stop'])");
  const take = await page.waitForSelector("#sheet[open] .tr-new .tr-take audio", { timeout: 15000 }).catch(() => null);
  const playable = take && await take.evaluate((a) => new Promise((resolve) => {
    if (a.readyState >= 1) return resolve(true);
    a.addEventListener("loadedmetadata", () => resolve(true), { once: true });
    a.addEventListener("error", () => resolve(false), { once: true });
    setTimeout(() => resolve(false), 10000);
  }));
  check("a finished recording can be heard before it is sent", Boolean(take) && playable);
  await shot("2b-take");
  const [takeFile] = await Promise.all([
    page.waitForEvent("download", { timeout: 10000 }).catch(() => null),
    page.click("#sheet .tr-take button:has(use[href='#i-download'])"),
  ]);
  check("...saved as a file", Boolean(takeFile?.suggestedFilename()), takeFile?.suggestedFilename());
  await page.click("#sheet .tr-take button:has(use[href='#i-trash'])");
  await page.click("#confirm-ok");
  await page.waitForTimeout(800);
  const left = await page.evaluate(() => new Promise((resolve) => {
    const open = indexedDB.open("ivrit-recordings");
    open.onsuccess = () => {
      const db = open.result;
      const names = [...db.objectStoreNames];
      if (!names.length) return resolve(0);
      const tx = db.transaction(names, "readonly");
      let count = 0;
      for (const name of names) tx.objectStore(name).count().onsuccess = (e) => (count += e.target.result);
      tx.oncomplete = () => resolve(count);
    };
    open.onerror = () => resolve(-1);
  }));
  check("...or deleted, from the device too", !(await page.locator("#sheet[open]").count()) && left === 0, `left ${left}`);

  // --- folders
  await page.click("#tr-list .tr-actions button:has-text('תיקייה חדשה')");
  await page.waitForSelector("#sheet[open] input.tr-input");
  await page.fill("#sheet input.tr-input", "שיחות");
  await page.click("#sheet button[type=submit]");
  await page.waitForSelector("#tr-path .tr-crumb.current", { timeout: 10000 }).catch(() => null);
  check("a new folder opens, under its path", page.url().includes("#f/")
    && (await page.locator("#tr-path .tr-crumb").allTextContents()).join("/") === "הקבצים שלי/שיחות"
    && (await page.locator("#tr-feed .empty").count()) === 1, page.url());
  await shot("10-folder-empty");
  const folderId = decodeURIComponent(page.url().split("#f/")[1] ?? "");
  await page.setInputFiles("#tr-input", SAMPLE);
  await page.waitForSelector("#sheet[open] .tr-new");
  const destinations = page.locator("#sheet .tr-new select.tr-select").nth(1);
  check("uploading offers where to save it, the open folder first", (await destinations.count()) === 1
    && (await destinations.inputValue()) === folderId, await destinations.inputValue().catch(() => ""));
  await page.click("#sheet .tr-new button[type=submit]");
  let inFolder = null;
  for (let i = 0; i < 60 && !inFolder; i++) {
    await page.waitForTimeout(1500);
    const toc = await server(`/appdata/toc?folder=${encodeURIComponent(folderId)}`);
    inFolder = toc.body?.entries?.find((e) => e.status === "Ready") ?? null;
  }
  await page.waitForSelector("#tr-feed .tr-file.openable", { timeout: 15000 }).catch(() => null);
  check("a file uploaded in a folder is transcribed into it", Boolean(inFolder)
    && (await page.locator("#tr-feed .tr-file.openable").count()) === 1);
  await page.click("#tr-path button.tr-crumb");
  await page.waitForSelector("#tr-feed .tr-folder", { timeout: 10000 }).catch(() => null);
  check("the path leads back up, where the folder shows first", !page.url().includes("#f/")
    && (await page.locator("#tr-feed .tr-file").first().getAttribute("class")).includes("tr-folder"));
  await shot("11-top-with-folder");
  await page.click("#tr-feed .tr-file.openable:not(.tr-folder) .act[aria-label='העברה לתיקייה']");
  await page.waitForSelector("#sheet[open] select.tr-select");
  await page.selectOption("#sheet select.tr-select", folderId);
  await page.click("#sheet button[type=submit]");
  await page.waitForTimeout(1500);
  check("a transcript moves into a folder", (await page.locator("#tr-feed .tr-file.openable:not(.tr-folder)").count()) === 0);
  await page.click("#tr-feed .tr-folder");
  await page.waitForTimeout(1500);
  check("...and is there", (await page.locator("#tr-feed .tr-file.openable").count()) === 2);
  await page.click("#tr-feed .tr-file.openable .act:has-text('פתיחה')");
  await page.waitForSelector("#tr-reader #tr-text .tr-seg", { timeout: 20000 }).catch(() => null);
  check("a transcript in a folder opens, its link naming the folder", page.url().includes("?f=")
    && (await page.locator("#tr-reader #tr-text .tr-seg").count()) > 0, page.url());
  await page.click(".tr-back");
  await page.waitForSelector("#tr-list:not([hidden])");
  await page.waitForTimeout(800);
  check("...and back returns to its folder", page.url().includes("#f/"), page.url());
  await page.click("#tr-path .icon-btn[aria-label='שינוי שם התיקייה']");
  await page.waitForSelector("#sheet[open] input.tr-input");
  await page.fill("#sheet input.tr-input", "פגישות");
  await page.click("#sheet button[type=submit]");
  await page.waitForTimeout(1500);
  check("a folder is renamed", (await page.locator("#tr-path .tr-crumb.current").textContent()) === "פגישות");
  // The first transcript back to the top (the steps below open it), then the folder goes.
  const renamedId = decodeURIComponent(page.url().split("#f/")[1] ?? "");
  const back = await server("/appdata/move", { method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify({ results_id: ready?.results_id, from: renamedId, to: null }) });
  check("...and a transcript moves back out of it", back.status === 200, JSON.stringify(back));
  await page.click("#tr-path .icon-btn[aria-label='מחיקת התיקייה']");
  await page.waitForSelector("#confirm[open]");
  await page.click("#confirm-ok");
  await page.waitForTimeout(1500);
  check("...and deleted, back at the top", !page.url().includes("#f/") && (await page.locator("#tr-feed .tr-folder").count()) === 0
    && (await page.locator("#tr-feed .tr-file.openable").count()) === 1);
  await page.click("#lang-switch button[data-locale='en']");
  await page.waitForTimeout(800);
  check("in English, the tab is too", (await page.locator("#tr-list .title").textContent()) === "Transcribe"
    && (await page.locator("#tr-list .btn.primary span").textContent()) === "Upload a file");
  await page.click("#lang-switch button[data-locale='yi']");
  await page.waitForTimeout(500);
  check("...and in Yiddish", (await page.locator("#tr-list .title").textContent()) === "טראַנסקריבירן");
  await page.click("#lang-switch button[data-locale='he']");

  // --- The account: a circle at the end of the bar, its menu the account, Settings and signing out
  await page.click("#account-bar");
  const menu = await page.evaluate(() => ({
    open: document.querySelector("#account-menu").open,
    expanded: document.querySelector("#account-bar").getAttribute("aria-expanded"),
    title: document.querySelector("#account-menu-title")?.textContent,
    rows: document.querySelectorAll("#account-menu .account-row").length,
    tabs: [...document.querySelectorAll("#tabs button")].map((b) => b.dataset.view).join(),
  }));
  check("the account circle opens a menu with the account, Settings and signing out; Settings is not a tab",
    menu.open && menu.expanded === "true" && Boolean(menu.title) && menu.rows === 2 && menu.tabs === "transcribe,live,inbox", JSON.stringify(menu));
  await shot("1b-account-menu");
  await page.keyboard.press("Escape");
  check("...Escape closes it", !(await page.evaluate(() => document.querySelector("#account-menu").open)));

  // --- Settings: transcribing's own, natively
  await openSettings(page);
  check("Settings opens from the menu, its account panel first with signing out, Delete account alone at the bottom",
    (await page.locator("#view-settings:not([hidden]) > .panel").first().getAttribute("id")) === "account"
    && (await page.locator("#account #signout").count()) === 1 && (await page.locator("#view-settings .row.center #delete-account").count()) === 1);
  await page.click("#settings-back");
  check("...and Back returns to the screen it was opened from", await page.locator("#view-transcribe").isVisible());
  await openSettings(page);
  await page.waitForSelector("#transcribe-settings-box form", { timeout: 10000 }).catch(() => null);
  check("Settings holds transcribing's settings (the user's own RunPod key)", (await page.locator("#transcribe-settings-box input[type=password]").count()) === 1);
  check("...and where to transcribe: the servers by default, or this device", (await page.locator("#transcribe-settings-box .tr-where button").count()) === 2
    && (await page.locator("#transcribe-settings-box .tr-where button[aria-pressed='true']").textContent()).includes("בשרתים"));
  check("...but not sharing with ivrit.ai", !(await page.locator("#transcribe-settings-box").textContent()).includes("לשתף"));
  // No key saved: how to make one that works, open, its Serverless endpoints permission set apart.
  check("...with RunPod's steps to make a key, open while none is saved, the easily missed permission marked",
    (await page.locator("#tr-runpod details.tr-key-guide[open] li").count()) === 6
    && (await page.locator("#tr-runpod .tr-key-guide .tr-perm.key").innerText()).includes("Serverless endpoints"));
  // The key check, for a key typed and not saved: one that is not a key, said so line by line.
  await page.fill("#transcribe-settings-box input[type=password]", "not a key");
  await page.click("#tr-runpod button:has-text('בדיקת המפתח')");
  await page.waitForSelector("#tr-runpod .tr-key-check-list li", { timeout: 10000 }).catch(() => null);
  const keyLines = await page.locator("#tr-runpod .tr-key-check-list li").evaluateAll((items) => items.map((li) => li.dataset.state));
  check("Settings checks a typed RunPod key: not a key, the rest not checked",
    keyLines[0] === "problem" && keyLines.length > 1 && keyLines.slice(1).every((s) => s === "skipped")
    && (await page.locator("#tr-runpod .tr-key-check").innerText()).includes("rpa_"), keyLines.join(","));
  await shot("2a-key-check");
  await page.fill("#transcribe-settings-box input[type=password]", "");
  // A notification's link to Settings' RunPod section opens Settings there.
  await page.click("#tabs button[data-view='transcribe']");
  await page.evaluate(() => (location.hash = "#settings/runpod"));
  await page.waitForSelector("#view-settings:not([hidden]) #tr-runpod", { timeout: 10000 }).catch(() => null);
  check("...and #settings/runpod opens Settings at the key", (await page.locator("#view-settings:not([hidden]) #tr-runpod").count()) === 1
    && (await page.evaluate(() => location.hash)) === "", await page.evaluate(() => location.hash));
  await page.click("#transcribe-settings-box .tr-where button:not([aria-pressed='true'])");
  check("...this device, once chosen, is remembered", (await page.evaluate(() => localStorage.getItem("tr_where"))) === "device"
    && (await page.locator("#transcribe-settings-box .tr-where button[aria-pressed='true']").textContent()).includes("במכשיר הזה"));
  await page.click("#tabs button[data-view='transcribe']");
  await page.waitForSelector("#tr-list:not([hidden])", { timeout: 10000 }).catch(() => null);
  await page.setInputFiles("#tr-input", SAMPLE);
  await page.waitForSelector("#sheet[open] .tr-new", { timeout: 5000 }).catch(() => null);
  check("...and the sheet then says a Hebrew file is transcribed here", (await page.locator("#sheet .tr-new").innerText()).includes("יתומלל במכשיר הזה"));
  await shot("2b-sheet-here");
  await page.click("#sheet-close");
  await page.evaluate(() => localStorage.setItem("tr_where", "server"));
  await openSettings(page);
  await page.waitForSelector("#transcribe-settings-box form", { timeout: 10000 }).catch(() => null);
  await shot("2c-settings-where");
  const webApp = await page.evaluate(() => ({
    manifest: document.querySelectorAll("link[rel=manifest]").length,
    hints: document.querySelectorAll("#install-hint, #ios-hint, #notify-banner:not([hidden])").length,
    notifications: document.getElementById("permission")?.textContent ?? "",
    enable: !document.getElementById("enable")?.hidden,
    help: document.querySelector("#permission-help .help h3")?.textContent ?? "",
  }));
  // Headless Chromium refuses notifications: then the browser's own help, not the phone's.
  check("in a browser: not an installable app, and notifications can be turned on here (or how to unblock them in the browser)",
    webApp.manifest === 0 && webApp.hints === 0
    && ((webApp.notifications.includes("עדיין לא הופעלו") && webApp.enable) || webApp.help === "ההתראות חסומות לאתר הזה"), JSON.stringify(webApp));
  await page.click("#transcribe-settings-box a[href='#t/stats']");
  const nerds = await page.waitForSelector(".tr-nerds .tr-figure", { timeout: 15000 }).catch(() => null);
  check("Stats for Nerds", Boolean(nerds) && (await page.locator(".tr-nerds .tr-chart").count()) >= 5);
  await shot("7-nerds");

  // A short transcript the app has, kept in the clips folder (once).
  const clip = await page.evaluate(async () => {
    const { token } = JSON.parse(localStorage.getItem("app_session"));
    const post = () => fetch("/clips/save", {
      method: "POST",
      headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
      body: JSON.stringify({ id: "app-test-clip", title: "voice note", text: "שלום, זה תמלול קצר", origin: "whatsapp", created_at: new Date().toISOString() }),
    }).then((r) => r.json());
    const settings = await fetch("/settings", { headers: { authorization: `Bearer ${token}` } }).then((r) => r.json());
    return { settings, first: await post(), second: await post() };
  });
  check("the answer is kept", clip.settings.clipsToDrive === true && clip.settings.driveConnected === true, JSON.stringify(clip.settings));
  check("a short transcript is saved to the clips folder, once", clip.first.saved === true && clip.second.already === true, JSON.stringify(clip));
  const { readdirSync } = await import("node:fs");
  const files = (() => { try { return readdirSync(path.join(info.work, "drive", "clips", "rt-dana")); } catch { return []; } })();
  check("...in a folder apart from the transcriptions, with its search index", files.includes("toc.json.gz")
    && files.includes("search.json.gz") && files.length === 3, files.join(","));

  // --- search across everything
  await page.goto(`${origin}/#transcribe`);
  await page.waitForSelector("#tr-list:not([hidden]) .icon-btn[aria-label='חיפוש']", { timeout: 20000 });
  await page.click("#tr-list .icon-btn[aria-label='חיפוש']");
  await page.waitForSelector("#search-q");
  await page.fill("#search-q", "תמלול");
  const found = await page.waitForSelector("#search-results .search-result .search-hit mark", { timeout: 30000 }).catch(() => null);
  check("search finds a transcript's words, marked, starting in My files", Boolean(found)
    && (await page.locator("#search-filters .chip[aria-pressed='true']").first().textContent()).includes("הקבצים שלי"));
  await shot("12-search");
  await page.click("#search-filters .chip:has-text('הכול')");
  await page.fill("#search-q", "קצר");
  const clipFound = await page.waitForSelector("#search-results .search-result:has-text('קטעים')", { timeout: 20000 }).catch(() => null);
  check("...and, widened to everything, a clip", Boolean(clipFound));
  await page.fill("#search-q", "תמלול");
  await page.waitForSelector("#search-results .search-hit");
  // A transcript's hit (one with a time); the clip says "תמלול" too.
  await page.click("#search-results .search-result:has(.search-time) .search-hit >> nth=0");
  const at = await page.waitForSelector("#tr-reader .tr-seg.found", { timeout: 20000 }).catch(() => null);
  check("a hit opens the transcript at that sentence", Boolean(at) && page.url().includes("t="), page.url());
  await page.click("#tabs button[data-view='inbox']");
  await page.fill("#search", "ש");
  const fromInbox = await page.waitForSelector("#view-search:not([hidden]) #search-q", { timeout: 5000 }).catch(() => null);
  check("the inbox's search field opens search, on messages", Boolean(fromInbox)
    && (await page.inputValue("#search-q")) === "ש"
    && (await page.locator("#search-filters .chip[aria-pressed='true']").first().textContent()).includes("הודעות"));
  await page.click(".search-top .icon-btn");

  // --- transcribing on this device only (the model from Hugging Face, the first time)
  await openSettings(page);
  const onlyHere = page.locator("#transcribe-settings-box label.tr-check:has-text('תמלול במכשיר בלבד') input");
  await onlyHere.waitFor({ timeout: 10000 }).catch(() => null);
  await onlyHere.check().catch(() => null);
  await page.waitForTimeout(1200);
  const refused = await page.evaluate(async () => {
    const form = new FormData();
    form.append("file", new File([new Uint8Array(2048)], "x.ogg", { type: "audio/ogg" }));
    form.append("language", "he");
    const res = await fetch("/upload", { method: "POST", body: form, credentials: "same-origin" });
    return { status: res.status, body: await res.text() };
  });
  check("with transcribing on the device only, the server refuses the audio", refused.status === 403 && refused.body.includes("errorLocalOnly"), JSON.stringify(refused).slice(0, 200));
  await page.click("#tabs button[data-view='transcribe']");
  await page.waitForSelector("#tr-list:not([hidden])", { timeout: 10000 }).catch(() => null);
  await page.setInputFiles("#tr-input", path.join(ROOT, "store/fixtures/hebrew-12s.ogg"));
  const localSheet = await page.waitForSelector("#sheet[open] .tr-new", { timeout: 5000 }).catch(() => null);
  check("...the sheet says so, Hebrew only", Boolean(localSheet) && (await page.locator("#sheet .tr-new").textContent()).includes("יתומלל במכשיר הזה")
    && (await page.locator("#sheet .tr-select option").count()) === 1);
  await page.click("#sheet .tr-new button[type=submit]");
  const progressed = await page.waitForSelector("#tr-feed .tr-file .tag.accent:text-matches('במכשיר|מודל|מכין')", { timeout: 15000 }).catch(() => null);
  check("...its card shows the progress on the device", Boolean(progressed));
  let madeHere = null;
  for (let i = 0; i < 90 && !madeHere; i++) {
    await page.waitForTimeout(2000);
    const toc = await server("/appdata/toc");
    madeHere = toc.body?.entries?.find((e) => e.engine === "zipformer2-66m-he") ?? null;
  }
  check("...and it lands in My files, made on the device", Boolean(madeHere));
  await shot("8b-local-list");
  if (madeHere) {
    await page.goto(`${origin}/#t/${encodeURIComponent(madeHere.results_id)}`);
    await page.waitForSelector("#tr-reader #tr-text .tr-seg", { timeout: 20000 }).catch(() => null);
    const text = await page.locator("#tr-text").textContent().catch(() => "");
    check("...the Hebrew is there, labelled, without speakers", text.includes("בפרק של היום")
      && (await page.locator("#tr-reader .tag:has-text('במכשיר')").count()) === 1 && (await page.locator("#tr-text .tr-who").count()) === 0, text.slice(0, 120));
    await shot("8c-local-reader");
    await page.click("#tr-reader .tr-made-tag");
    const madeLocal = await page.locator("#sheet .tr-made").textContent().catch(() => "");
    check("...its tag says how it was made: the model, in this browser", madeLocal.includes("ivrit-ai/zipformer2-66m-streaming-he")
      && madeLocal.includes("בדפדפן") && madeLocal.includes("onnxruntime-web"), madeLocal);
    await page.click("#sheet-close");
  }
  await openSettings(page);
  await onlyHere.waitFor({ timeout: 10000 }).catch(() => null);
  await onlyHere.uncheck().catch(() => null);
  await page.waitForTimeout(1000);

  // --- live, a tab of its own: the words as they are spoken, paused, then saved with the recording
  await page.goto(`${origin}/?live=${Date.now()}#live`);
  const liveTab = await page.waitForSelector("#view-live:not([hidden]) #tr-live-start", { timeout: 30000 }).catch(() => null);
  check("live is a tab of its own (a link to #live opens it), and Transcribe has no live button", Boolean(liveTab)
    && (await page.locator("#tabs button[data-view='live'].active").count()) === 1
    && (await page.locator("#tr-list button:has-text('תמלול חי')").count()) === 0);
  await page.click("#tr-live-start");
  const heardLive = await page.waitForSelector("#tr-live .tr-live-text p:has-text('בפרק')", { timeout: 60000 }).catch(() => null);
  check("live: the words appear as they are spoken", Boolean(heardLive), (await page.locator("#tr-live").textContent().catch(() => "")).slice(0, 160));
  await shot("8d-live");
  await page.click("#tabs button[data-view='inbox']");
  await page.waitForTimeout(1500);
  const dotShown = await page.locator("#live-dot:not([hidden])").count();
  await page.click("#tabs button[data-view='live']");
  check("...it carries on while another tab is open, its tab marked", dotShown === 1
    && (await page.locator("#tr-live .tr-live-controls button:has-text('השהיה')").count()) === 1);
  await page.click("#tr-live .tr-live-controls button:has-text('השהיה')", { timeout: 10000 }).catch(() => null); // a slow live run fails its checks, not the run
  const pausedAt = await page.locator("#tr-live .tr-timer").textContent();
  await page.waitForTimeout(2500);
  const stillAt = await page.locator("#tr-live .tr-timer").textContent();
  check("...pausing stops the clock", pausedAt === stillAt && (await page.locator("#tr-live .tr-live-status").textContent()) === "מושהה", `${pausedAt} ${stillAt}`);
  await page.click("#tr-live .tr-live-controls button:has-text('המשך')", { timeout: 10000 }).catch(() => null); // a slow live run fails its checks, not the run
  await page.waitForTimeout(2000);
  await page.click("#tr-live .tr-live-controls button:has-text('סיום')", { timeout: 10000 }).catch(() => null); // a slow live run fails its checks, not the run
  const saveLive = await page.waitForSelector("#tr-live .tr-live-save button.primary", { timeout: 30000 }).catch(() => null);
  check("...finishing offers to save it, in My files or on this device", Boolean(saveLive)
    && (await page.locator("#tr-live .tr-live-save select").count()) === 1
    && (await page.locator("#tr-live .tr-live-save button:has-text('שמירה כקובץ')").count()) === 1
    && (await page.locator("#live-dot:not([hidden])").count()) === 0);
  if (saveLive) await saveLive.click();
  const savedLive = await page.waitForSelector("#tr-reader #tr-text .tr-seg", { timeout: 30000 }).catch(() => null);
  const liveToc = (await server("/appdata/toc")).body?.entries?.find((e) => e.origin === "live");
  check("...and it opens from My files, with its recording", Boolean(savedLive) && Boolean(liveToc)
    && (await page.locator("#tr-text").textContent()).includes("בפרק") && (await page.locator("#tr-audio").count()) === 1
    && (await page.locator("#tabs button[data-view='transcribe'].active").count()) === 1);

  // --- light or dark: the device's, unless chosen in Settings
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto(`${origin}/#transcribe`);
  await page.waitForSelector("#tr-list:not([hidden])", { timeout: 20000 }).catch(() => null);
  const paper = () => page.evaluate(() => getComputedStyle(document.body).backgroundColor);
  const themed = () => page.evaluate(() => document.documentElement.dataset.theme);
  const systemDark = [await themed(), await paper()];
  await openSettings(page);
  await page.click("#theme-setting button[data-theme-choice='light']");
  const chosenLight = [await themed(), await paper()];
  await page.reload();
  await page.waitForSelector("#tabs:not([hidden])", { timeout: 20000 }).catch(() => null);
  const keptLight = await themed();
  check("the theme follows the device, and Settings can choose light (kept) or dark",
    systemDark[0] === "dark" && systemDark[1] === "rgb(17, 17, 16)" && chosenLight[0] === "light" && chosenLight[1] === "rgb(247, 246, 243)" && keptLight === "light",
    JSON.stringify({ systemDark, chosenLight, keptLight }));
  await shot("8e-theme-light-chosen");
  await openSettings(page);
  await page.click("#theme-setting button[data-theme-choice='dark']");
  await page.emulateMedia({ colorScheme: "light" });
  const chosenDark = await themed();
  await shot("8f-theme-dark-settings");
  await page.click("#theme-setting button[data-theme-choice='system']");
  check("...dark too, whatever the device; and back to the device's", chosenDark === "dark" && (await themed()) === "light"
    && (await page.locator("#theme-setting button[aria-pressed='true']").getAttribute("data-theme-choice")) === "system");
  await page.emulateMedia({ colorScheme: null });

  // --- a phone
  await page.setViewportSize({ width: 412, height: 860 });
  await page.goto(`${origin}/#t/${encodeURIComponent(ready?.results_id ?? "")}`);
  await page.waitForSelector("#tr-reader #tr-text .tr-seg", { timeout: 20000 }).catch(() => null);
  await page.waitForTimeout(800);
  await shot("8-phone-transcript");
  const tabs = await page.evaluate(() => {
    const r = document.getElementById("tabs").getBoundingClientRect();
    return { y: r.y, h: r.height };
  });
  check("on a phone, a transcript opens from its link, under the app's tab bar", tabs.h > 0 && tabs.y > 700, JSON.stringify(tabs));
  await page.click(".tr-back");
  await page.waitForTimeout(800);
  await shot("9-phone-list");

  // --- reopened: the list as last seen at once, while the server is slow
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.route("**/appdata/toc*", async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 3000));
    await route.continue().catch(() => {});
  });
  const reopened = Date.now();
  await page.goto(`${origin}/`);
  const early = await page.waitForSelector("#tr-feed .tr-file.openable", { timeout: 2500 }).catch(() => null);
  const shownAfter = Date.now() - reopened;
  const unpreloaded = await page.evaluate(() => {
    const preloaded = new Set([...document.querySelectorAll("link[rel=modulepreload]")].map((l) => new URL(l.href).pathname));
    return performance.getEntriesByType("resource")
      .map((e) => new URL(e.name))
      .filter((u) => u.origin === location.origin && u.pathname.endsWith(".js") && !["/config.js", "/client/store.js", "/theme.js", "/sw.js"].includes(u.pathname))
      .map((u) => u.pathname)
      .filter((path) => !preloaded.has(path));
  });
  await page.unroute("**/appdata/toc*");
  check("reopened, the list shows as last seen before the server answers", Boolean(early), `${shownAfter} ms`);
  check("every module the page loads at start is preloaded together", unpreloaded.length === 0, unpreloaded.join(", "));

  // --- "transcript ready", in the inbox, opening the transcript in place
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(`${origin}/`);
  await page.waitForSelector("#tr-list:not([hidden])", { timeout: 20000 }).catch(() => null);
  const home = await page.evaluate(() => ({
    first: document.querySelector("#tabs button")?.dataset.view,
    active: document.querySelector("#tabs button.active")?.dataset.view,
  }));
  check("the app opens on transcribing, its first tab; messages have their own", home.first === "transcribe" && home.active === "transcribe", JSON.stringify(home));
  await page.click("#tabs button[data-view='inbox']");
  const readyMessage = await page.waitForSelector(".msg:has(.msg-title:text-is('התמלול מוכן'))", { timeout: 20000 }).catch(() => null);
  check("a finished transcript arrives in the inbox, by the file's name", Boolean(readyMessage)
    && (await readyMessage.textContent()).includes("sample.ogg"));
  await page.click("#open-sources");
  await page.waitForSelector("#sources .source-card, #sources p", { timeout: 10000 }).catch(() => null);
  await page.waitForTimeout(800);
  const offered = await page.locator("#sources .source-card h3").allTextContents();
  check("...from the app itself, which Sources does not offer to link", !offered.some((name) => name.includes("ivrit.ai")), offered.join(", "));
  check("...nor a source with no way to send it a code", offered.length > 0 && !offered.some((name) => name.includes("Codeless")), offered.join(", "));
  await page.click("#tabs button[data-view='inbox']");
  // The first upload's (still there); the one made in a folder went with the folder.
  const again = await page.waitForSelector(".msg:has(.msg-title:text-is('התמלול מוכן')) .msg-actions a.act:not([href*='?f='])", { timeout: 10000 }).catch(() => null);
  if (again) await again.click();
  const openedHere = await page.waitForSelector("#tr-reader #tr-text .tr-seg", { timeout: 20000 }).catch(() => null);
  check("...and opens it here, not in a new tab", Boolean(openedHere) && page.url().includes("#t/") && context.pages().length === 1, page.url());

  // --- a link asking for a language (transcribe.ivrit.ai's banner sends ?lang=)
  await page.goto(`${origin}/?lang=en#transcribe`);
  await page.waitForSelector("#tr-list .title", { timeout: 20000 }).catch(() => null);
  const byLink = await page.evaluate(() => ({ lang: document.documentElement.lang, title: document.title, search: location.search }));
  check("?lang= picks the language and the page's title, then leaves the address", byLink.lang === "en"
    && byLink.title === "ivrit.ai – Hebrew transcription" && byLink.search === "", JSON.stringify(byLink));

  // --- signed out, on a desktop: the landing says what signing in agrees to
  const guest = await browser.newContext({ viewport: { width: 1920, height: 1080 }, locale: "he-IL" });
  const landing = await guest.newPage();
  await landing.goto(`${origin}/`);
  await landing.waitForSelector("#landing:not([hidden])", { timeout: 15000 }).catch(() => null);
  const consent = await landing.locator("#landing").textContent();
  check("signed out, the landing says what signing in agrees to", consent.includes("מדיניות הפרטיות ותנאי השימוש")
    && consent.includes("רק לקבצים שהיא יצרה") && (await landing.title()) === "ivrit.ai – תמלול בעברית");
  await landing.screenshot({ path: path.join(OUT, "bt-0-landing-1920.png") });
  await landing.setViewportSize({ width: 1280, height: 800 });
  await landing.screenshot({ path: path.join(OUT, "bt-0-landing-1280.png") });
  await guest.close();

  // --- signed out: live, and files, on the device, in My files kept there
  const anon = await browser.newContext({ viewport: { width: 1280, height: 900 }, locale: "he-IL", acceptDownloads: true, permissions: ["microphone"] });
  const guestPage = await anon.newPage();
  guestPage.on("pageerror", (e) => errors.push(`signed out: ${e}`));
  anon.on("page", (popup) => popup !== guestPage && popup.close().catch(() => {}));
  await guestPage.goto(`${origin}/`);
  await guestPage.waitForSelector("#landing:not([hidden]) #landing-live", { timeout: 15000 }).catch(() => null);
  check("signed out, the landing first, offering live and files on the device without signing in",
    (await guestPage.locator("#landing:not([hidden]) #landing-files").count()) === 1 && (await guestPage.locator("#tabs button.active").count()) === 0);
  await guestPage.locator(".account-btn:visible").first().click();
  const guestMenu = await guestPage.evaluate(() => ({
    rows: document.querySelectorAll("#account-menu .account-row").length,
    signIn: document.querySelectorAll("#account-menu .btn.signin").length,
    stray: [...document.querySelector("#account-menu").childNodes].filter((n) => n.nodeType === Node.TEXT_NODE && n.textContent.trim()).length,
  }));
  check("...its account circle offers signing in and Settings, nothing else", guestMenu.rows === 1 && guestMenu.signIn === 1 && guestMenu.stray === 0, JSON.stringify(guestMenu));
  await guestPage.keyboard.press("Escape");
  await openSettings(guestPage);
  await guestPage.waitForTimeout(300);
  const guestSettings = {
    theme: await guestPage.locator("#theme-setting:visible").count(),
    language: await guestPage.locator("#lang-setting:visible").count(),
    account: await guestPage.locator("#signout:visible, #permission:visible, #devices:visible").count(),
  };
  check("...the tabs show: Settings holds the language and the theme, nothing of an account's",
    guestSettings.theme === 1 && guestSettings.language === 1 && guestSettings.account === 0, JSON.stringify(guestSettings));
  await guestPage.click("#tabs button[data-view='inbox']");
  check("...and Messages asks to sign in", (await guestPage.locator("#landing:not([hidden])").count()) === 1);

  // Live, saved to My files on the device.
  await guestPage.click("#tabs button[data-view='live']");
  await guestPage.click("#view-live:not([hidden]) #tr-live-start", { timeout: 10000 });
  const guestHeard = await guestPage.waitForSelector("#tr-live .tr-live-text p:has-text('בפרק')", { timeout: 60000 }).catch(() => null);
  check("live transcription works without signing in", Boolean(guestHeard));
  await guestPage.waitForTimeout(1500);
  await guestPage.click("#tr-live .tr-live-controls button:has-text('סיום')", { timeout: 10000 }).catch(() => null); // a slow live run fails its checks, not the run
  await guestPage.waitForSelector("#tr-live .tr-live-save button.primary:has-text('שמירה בקבצים שלי')", { timeout: 30000 }).catch(() => null);
  const [guestDownload] = await Promise.all([
    guestPage.waitForEvent("download", { timeout: 10000 }).catch(() => null),
    guestPage.click("#tr-live .tr-live-save button:has-text('שמירה כקובץ')"),
  ]);
  const downloaded = guestDownload ? (await import("node:fs")).readFileSync(await guestDownload.path(), "utf8") : "";
  check("...saved as a text file", /\.txt$/.test(guestDownload?.suggestedFilename() ?? "") && downloaded.includes("בפרק"), guestDownload?.suggestedFilename());
  await guestPage.screenshot({ path: path.join(OUT, "bt-8g-live-signed-out.png") });
  await guestPage.click("#tr-live .tr-live-save button.primary");
  const guestLive = await guestPage.waitForSelector("#view-transcribe:not([hidden]) #tr-reader #tr-text .tr-seg", { timeout: 30000 }).catch(() => null);
  check("...or into My files, kept on the device, where it opens", Boolean(guestLive)
    && (await guestPage.locator("#tr-text").textContent()).includes("בפרק"));

  // A file, transcribed on the device.
  await guestPage.click("#tabs button[data-view='transcribe']");
  await guestPage.click(".tr-back").catch(() => {});
  await guestPage.waitForSelector("#tr-list:not([hidden]) .tr-device-note", { timeout: 15000 }).catch(() => null);
  const noted = await guestPage.locator(".tr-device-note").textContent().catch(() => "");
  check("signed out, Transcribe is My files on this device, saying so, with the way to sign in", noted.includes("במכשיר הזה בלבד")
    && (await guestPage.locator(".tr-device-note button:has-text('Google')").count()) === 1
    && (await guestPage.locator("#tr-feed .tr-file").count()) === 1, noted.slice(0, 80));
  const HEBREW = path.join(ROOT, "store/fixtures/hebrew-12s.ogg");
  await guestPage.setInputFiles("#tr-input", HEBREW);
  await guestPage.waitForSelector("#sheet[open] .tr-new", { timeout: 5000 }).catch(() => null);
  const guestSheet = await guestPage.locator("#sheet .tr-new").textContent().catch(() => "");
  await guestPage.click("#sheet .tr-new button[type=submit]");
  const guestFile = await guestPage.waitForSelector(`#tr-feed .tr-file.openable:has-text('${path.basename(HEBREW)}')`, { timeout: 120000 }).catch(() => null);
  check("...a file is transcribed on the device, Hebrew only, into it", Boolean(guestFile) && guestSheet.includes("במכשיר הזה")
    && (await guestPage.locator("#tr-feed .tr-file.openable").count()) === 2, guestSheet.slice(0, 80));
  if (guestFile) await guestFile.click();
  await guestPage.waitForSelector("#tr-reader #tr-text .tr-seg", { timeout: 15000 }).catch(() => null);
  check("...and opens, with its words and its recording, and no donating", (await guestPage.locator("#tr-text").textContent().catch(() => "")).includes("בפרק")
    && (await guestPage.locator("#tr-audio").count()) === 1 && (await guestPage.locator("#tr-reader button:has(use[href='#i-heart'])").count()) === 0);
  await guestPage.screenshot({ path: path.join(OUT, "bt-8h-file-signed-out.png") });

  // Signed in with Drive (the server's test login stands in for Google): offered to move them there.
  const beforeToc = (await server("/appdata/toc")).body?.entries ?? [];
  const liveBefore = beforeToc.filter((e) => e.origin === "live").length;
  const madeHereBefore = beforeToc.filter((e) => e.source_filename === path.basename(HEBREW) && e.engine).length;
  await guestPage.evaluate((session) => localStorage.setItem("app_session", JSON.stringify({ ...session, renewed_at: Date.now() })), info.session);
  await guestPage.goto(`${origin}/__test/login?email=dana@example.com&sub=dana-sub&to=/%23transcribe`);
  const askedAgain = await guestPage.waitForSelector("dialog[open] #confirm-ok", { timeout: 8000 }).catch(() => null);
  if (askedAgain) await askedAgain.click();
  const offer = await guestPage.waitForSelector(".tr-device-note button.primary", { timeout: 30000 }).catch(() => null);
  const offerText = await guestPage.locator(".tr-device-note").textContent().catch(() => "");
  check("signed in, what was kept on the device is offered to move to Drive", Boolean(offer) && offerText.includes("2"), offerText.slice(0, 80));
  if (offer) await offer.click();
  await guestPage.waitForFunction(() => !document.querySelector(".tr-device-note"), null, { timeout: 60000 }).catch(() => null);
  const afterToc = (await server("/appdata/toc")).body?.entries ?? [];
  const liveAfter = afterToc.filter((e) => e.origin === "live").length;
  check("...and moved, they are in Drive and gone from the device", liveAfter === liveBefore + 1
    && afterToc.filter((e) => e.source_filename === path.basename(HEBREW) && e.engine).length === madeHereBefore + 1
    && (await guestPage.evaluate(async () => (await import("/transcription/device.js")).count())) === 0, `${liveBefore} → ${liveAfter}`);
  await anon.close();

  // --- a recording, sent with a single "transcribe"
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(`${origin}/#transcribe`);
  await page.waitForSelector("#tr-list:not([hidden])", { timeout: 20000 }).catch(() => null);
  await page.click("#tr-list button:has(use[href='#i-mic'])");
  await page.click("#sheet .tr-choice:has(use[href='#i-mic'])");
  await page.waitForSelector("#sheet button:has(use[href='#i-stop'])", { timeout: 10000 }).catch(() => null);
  await page.waitForTimeout(2500);
  await page.click("#sheet button:has(use[href='#i-stop'])");
  await page.waitForSelector("#sheet[open] .tr-new .tr-take audio", { timeout: 15000 }).catch(() => null);
  await page.waitForTimeout(800);
  await page.click("#sheet .tr-new button[type=submit]");
  let recorded = null;
  for (let i = 0; i < 40 && !recorded; i++) {
    await page.waitForTimeout(1500);
    const toc = await server("/appdata/toc");
    recorded = toc.body?.entries?.find((e) => String(e.source_filename || "").startsWith("recording_")) ?? null;
  }
  check("a recording goes to be transcribed with one click on Transcribe", Boolean(recorded)
    && (await page.locator("#tr-recovered .tr-recovered").count()) === 0);

  // --- several files waiting at once (the hub runs them one after another)
  const twoA = path.join(OUT, "first-of-two.ogg");
  const twoB = path.join(OUT, "second-of-two.ogg");
  (await import("node:fs")).copyFileSync(SAMPLE, twoA);
  (await import("node:fs")).copyFileSync(SAMPLE, twoB);
  await page.setInputFiles("#tr-input", [twoA, twoB]);
  await page.waitForSelector("#sheet[open] .tr-new", { timeout: 5000 }).catch(() => null);
  const listedTwo = await page.locator("#sheet .tr-new .list-row").count();
  await page.click("#sheet .tr-new button[type=submit]");
  let both = [];
  for (let i = 0; i < 40 && both.length < 2; i++) {
    await page.waitForTimeout(1500);
    const toc = await server("/appdata/toc");
    both = (toc.body?.entries ?? []).filter((e) => /-of-two\.ogg$/.test(e.source_filename || ""));
  }
  check("two files sent together both wait their turn, neither refused", listedTwo === 2 && both.length === 2, `${listedTwo} ${JSON.stringify(both.map((e) => e.status))}`);

  // --- in the phone app (the native shell faked): notifications, Sources, back, saving
  const phone = await browser.newContext({ viewport: { width: 390, height: 800 }, locale: "he-IL", isMobile: true, hasTouch: true });
  await phone.addInitScript((session) => {
    if (!localStorage.getItem("app_session")) localStorage.setItem("app_session", JSON.stringify({ ...session, renewed_at: Date.now() }));
    const fake = (window.__fake = { asked: 0, minimized: 0, saved: null, staged: {}, settings: 0, listeners: {} });
    fake.status = { available: true, permission: "default", popup: true, importance: 4, platform: "android", features: ["saveFiles", "appSettings"] };
    const on = (plugin) => (event, fn) => ((fake.listeners[`${plugin}:${event}`] ||= []).push(fn), Promise.resolve({ remove() {} }));
    fake.fire = (plugin, event, data) => (fake.listeners[`${plugin}:${event}`] || []).forEach((fn) => fn(data));
    const plugins = {
      IvritNative: {
        notificationStatus: async () => fake.status,
        requestPermission: async () => {
          fake.asked++;
          // A phone that will no longer ask answers at once, nothing granted.
          if (!fake.wontAsk) fake.status = { ...fake.status, permission: "granted" };
          return fake.status;
        },
        pushRegistration: async () => (fake.registrations = (fake.registrations || 0) + 1, { transport: "fcm", token: "phone-token-0123456789abcdef", key: "A".repeat(43) }),
        openNotificationSettings: async () => void fake.settings++,
        configure: async () => ({}),
        takeOpened: async () => ({}),
        sharedFiles: async () => ({ files: [] }),
        stageFile: async () => {
          const id = crypto.randomUUID();
          fake.staged[id] = 0;
          return { id };
        },
        appendStaged: async ({ id, data }) => void (fake.staged[id] += atob(data).length),
        discardStaged: async () => ({}),
        saveStaged: async ({ id, name, type }) => ((fake.saved = { name, type, size: fake.staged[id] }), { saved: "downloads" }),
        authorizeDrive: async (options) => ((fake.drive = options), { code: "drive-code" }),
        // Kept where a reload (signing out) does not lose it.
        forgetGoogle: async () => localStorage.setItem("fake-forgot-google", "1"),
        addListener: on("IvritNative"),
      },
      SystemBars: { setStyle: async ({ style }) => void (fake.bars = style) },
      Browser: { open: async ({ url }) => void (fake.browsed = url) },
      App: {
        getInfo: async () => ({ version: "1.0", build: "999" }),
        getLaunchUrl: async () => ({}),
        minimizeApp: async () => void fake.minimized++,
        addListener: on("App"),
      },
    };
    window.Capacitor = {
      isNativePlatform: () => true,
      nativePromise: (plugin, method, options) =>
        method === "addListener" || !plugins[plugin]?.[method]
          ? Promise.reject(Object.assign(new Error(`${plugin}.${method} not implemented`), { code: "UNIMPLEMENTED" }))
          : Promise.resolve(plugins[plugin][method](options)),
      addListener: (plugin, event, callback) => (plugins[plugin].addListener(event, callback), { remove() {} }),
    };
  }, info.session);
  const app = await phone.newPage();
  app.on("pageerror", (e) => errors.push(`app: ${e}`));
  const fake = (expr) => app.evaluate(expr);
  const pressBack = (canGoBack = false) => app.evaluate((canGoBack) => window.__fake.fire("App", "backButton", { canGoBack }), canGoBack);
  // Drive, as the app connects it (the server's sign-in for this phone).
  await app.goto(`${origin}/__test/login?email=dana@example.com&sub=dana-sub&to=/`);
  await app.waitForSelector("#tr-list:not([hidden])", { timeout: 20000 }).catch(() => null);
  if (await app.locator("#confirm[open]").count()) await app.click("#confirm-ok");
  await app.waitForTimeout(800);
  const bar = await app.evaluate(() => ({
    tabs: [...document.querySelectorAll("#tabs button")].map((b) => b.dataset.view),
    banner: document.querySelectorAll("#notify-banner, #preprompt").length,
  }));
  check("in the app, Sources is not a tab (it is reached from Messages), nor Settings (the account circle's), and no notifications banner asks",
    !bar.tabs.includes("sources") && bar.tabs.join() === "transcribe,live,inbox" && bar.banner === 0 && (await fake(() => window.__fake.asked)) === 0, JSON.stringify(bar));
  const chrome = await app.evaluate(() => ({
    bar: document.querySelector(".bar").getBoundingClientRect().height,
    barCircle: Boolean(document.querySelector("#account-bar").offsetParent),
    rowCircle: Boolean(document.querySelector("#tr-list .tr-head .account-btn")?.offsetParent),
    wide: document.documentElement.scrollWidth > innerWidth,
  }));
  check("on a phone the bar folds away, the account circle is in Transcribe's own row, and nothing is wider than the screen",
    chrome.bar === 0 && !chrome.barCircle && chrome.rowCircle && !chrome.wide, JSON.stringify(chrome));
  await app.click("#tr-list .tr-head .account-btn");
  await app.screenshot({ path: path.join(OUT, "bt-9a-app-account-menu.png") });
  await app.click("#account-scrim");
  check("the phone's status bar follows the theme (dark icons on the light one)", (await fake(() => window.__fake.bars)) === "LIGHT");

  await pressBack();
  check("back on the main screen sends the app to the background, as any app's first screen", (await fake(() => window.__fake.minimized)) === 1);
  await openSettings(app);
  await pressBack();
  check("back elsewhere returns to the main screen", await app.locator("#view-transcribe").isVisible() && (await fake(() => window.__fake.minimized)) === 1);

  await app.click("#tabs button[data-view='inbox']");
  const linkCard = await app.waitForSelector("#link-card .link-card", { timeout: 10000 }).catch(() => null);
  check("Messages offers to link WhatsApp, in a card above the messages", Boolean(linkCard) && (await linkCard.textContent()).includes("קישור וואטסאפ"));
  await app.click("#open-sources");
  await app.waitForSelector("#sources .source-card", { timeout: 10000 }).catch(() => null);
  check("Messages opens Sources, with the Messages tab still lit", await app.locator("#view-sources").isVisible()
    && (await app.locator("#tabs button.active").getAttribute("data-view")) === "inbox");
  await app.click("#sources .source-card .btn.primary");
  const code = await app.waitForSelector("#sheet[open] .code-box .code", { timeout: 8000 }).catch(() => null);
  check("linking goes straight to the code: no notifications step in the way", Boolean(code) && (await fake(() => window.__fake.asked)) === 0);
  await pressBack();
  check("back closes an open sheet first", (await app.locator("#sheet[open]").count()) === 0 && await app.locator("#view-sources").isVisible());
  await pressBack();
  check("back from Sources returns to Messages", await app.locator("#view-inbox").isVisible());
  // The card opens linking itself: open WhatsApp, send the message that's ready, come back.
  await app.click("#link-card .btn.primary");
  const message = await (await app.waitForSelector("#sheet[open] .link-steps .code-box .code", { timeout: 8000 })).textContent();
  const sheetShown = await app.evaluate(() => ({
    title: document.getElementById("sheet-title").textContent,
    steps: document.querySelectorAll("#sheet .link-steps > li").length,
    whatsapp: document.querySelector("#sheet .link-steps .methods a.btn.primary")?.getAttribute("href") ?? "",
    note: Boolean(document.querySelector("#sheet .link-note")),
    glyph: Boolean(document.querySelector("#sheet-avatar img.glyph")),
    focused: document.activeElement?.id,
  }));
  check("...the card opens linking WhatsApp, in three steps, the message ready in WhatsApp and to copy",
    sheetShown.title === "קישור וואטסאפ" && sheetShown.steps === 3 && /^link \S+$/.test(message)
    && sheetShown.whatsapp.startsWith("https://wa.me/") && sheetShown.note && sheetShown.glyph, JSON.stringify([message, sheetShown]));
  await app.keyboard.press("Tab");
  const tabbed = await app.evaluate(() => Boolean(document.activeElement?.closest("#sheet")) && document.activeElement.id !== "sheet-title");
  check("...its title has focus when it opens (no ring on the close button), and Tab reaches its controls", sheetShown.focused === "sheet-title" && tabbed, JSON.stringify([sheetShown.focused, tabbed]));
  const linking = await comm.call("POST", "/api/source/v1/links", { bearer: eliezer.json.key, origin: null, body: { code: message.split(" ").at(-1).replace(/[^0-9A-Z]/gi, ""), subject: "972500000000", label: "WhatsApp +972…000" } });
  await app.waitForSelector("#sheet[open] .success", { timeout: 15000 }).catch(() => null);
  await app.waitForTimeout(1500);
  check("once linked, the phone's own question about notifications, asked once", (await fake(() => window.__fake.asked)) === 1
    && (await fake(() => localStorage.getItem("device_id"))) !== null, JSON.stringify([linking.status, linking.json, await fake(() => window.__fake.asked)]));
  if (await app.locator("#sheet[open]").count()) await pressBack();
  check("...and the card is gone", await app.locator("#view-inbox").isVisible() && (await app.locator("#link-card .link-card").count()) === 0);
  await openSettings(app);
  const linkedRow = await app.waitForSelector("#whatsapp-panel:not([hidden]) .list-row", { timeout: 10000 }).catch(() => null);
  check("Settings shows the WhatsApp number linked, first after the account", Boolean(linkedRow) && (await linkedRow.textContent()).includes("WhatsApp +972…000")
    && (await app.evaluate(() => [...document.querySelectorAll("#view-settings > .panel:not([hidden])")].slice(0, 2).map((p) => p.id).join())) === "account,whatsapp-panel");
  await app.click("#tabs button[data-view='inbox']");

  // --- an admins' broadcast (this phone has notifications now): a pop-up, once, the
  // links in its text live; received, read and clicked counted for the admins
  const broadcast = await comm.call("POST", "/api/admin/broadcasts", { cookie: admin.cookie, body: {
    source_id: "ivrit-app-server",
    he: { title: "עדכון חשוב", body: "יש גרסה חדשה. פרטים ב-https://www.ivrit.ai/news ותודה." },
    en: { title: "Big news", body: "A new version. Details: https://www.ivrit.ai/news" },
  } });
  await app.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  const popped = await app.waitForSelector("#broadcast[open]", { timeout: 10000 }).catch(() => null);
  const shown = await app.evaluate(() => ({
    title: document.getElementById("broadcast-title").textContent,
    links: [...document.querySelectorAll("#broadcast a")].map((a) => [a.textContent, a.getAttribute("href"), a.target]),
  }));
  check("an admins' broadcast pops up in the app, the link in its text live",
    broadcast.status < 300 && Boolean(popped) && ["עדכון חשוב", "Big news"].includes(shown.title) && shown.links.length === 1
    && shown.links.some(([text, href, target]) => href === "https://www.ivrit.ai/news" && text === href && target === "_blank"),
    JSON.stringify([broadcast.status, broadcast.json, shown]));
  await app.screenshot({ path: path.join(OUT, "bt-phone-broadcast.png") });
  // The link opens in the phone's browser (Capacitor's Browser), not in the app.
  await app.click("#broadcast a").catch(() => null);
  await app.waitForTimeout(800);
  const afterClick = (await comm.call("GET", "/api/admin/broadcasts", { cookie: admin.cookie })).json?.[0];
  check("...a click on it opens the phone's browser and is counted, and the pop-up stays until closed",
    (await fake(() => window.__fake.browsed)) === "https://www.ivrit.ai/news"
    && afterClick?.clicked === 1 && (await app.locator("#broadcast[open]").count()) === 1, JSON.stringify([afterClick, await fake(() => window.__fake.browsed)]));
  await app.click("#broadcast button[value='ok']").catch(() => null);
  await app.waitForTimeout(1200);
  const counted = (await comm.call("GET", "/api/admin/broadcasts", { cookie: admin.cookie })).json?.[0];
  check("...closed, it is read: the admins see it received, read and clicked",
    !(await app.locator("#broadcast[open]").count()) && counted?.received >= 1 && counted?.read === 1 && counted?.clicked === 1, JSON.stringify(counted));
  await app.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await app.waitForTimeout(1500);
  check("...and it does not pop up again", !(await app.locator("#broadcast[open]").count()));
  // Its message in the inbox: the link in its text live there too; tapping its
  // notification shows the pop-up again, read or not.
  await app.click("#tabs button[data-view='inbox']");
  // Its push, as the phone tells the page: the inbox syncs.
  await app.evaluate(() => window.__fake.fire("IvritNative", "push", {}));
  await app.waitForTimeout(1500);
  const inInbox = await app.evaluate((title) => {
    // In the language its pop-up was in (the account's, when it was sent).
    const node = [...document.querySelectorAll(".msg")].find((m) => m.querySelector(".msg-title")?.textContent === title);
    return {
      id: node?.id?.replace(/^m-/, ""),
      links: [...(node?.querySelectorAll(".msg-body a") ?? [])].map((a) => a.getAttribute("href")),
      view: document.querySelector("#tabs button.active")?.dataset.view,
      titles: [...document.querySelectorAll(".msg .msg-title")].map((t) => t.textContent).slice(0, 8),
    };
  }, shown.title);
  check("...in the inbox, the link in its text is live", inInbox.links.includes("https://www.ivrit.ai/news"), JSON.stringify(inInbox));
  await app.evaluate((id) => window.__fake.fire("IvritNative", "opened", { id }), inInbox.id);
  const tapped = await app.waitForSelector("#broadcast[open]", { timeout: 8000 }).catch(() => null);
  check("...and tapping its notification shows its pop-up again, in the same language", Boolean(tapped) && (await app.locator("#broadcast-title").textContent()) === shown.title);
  await app.click("#broadcast button[value='ok']").catch(() => null);

  await app.evaluate(() => (window.__fake.status = { ...window.__fake.status, popup: false, importance: 3 }));
  await openSettings(app);
  // As on coming back from the phone's settings, where it was changed.
  await app.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await app.waitForSelector("#permission-help .quiet-note", { timeout: 8000 }).catch(() => null);
  const quiet = await app.evaluate(() => ({
    note: document.querySelector("#permission-help .quiet-note p")?.textContent ?? "",
    warning: document.querySelectorAll("#permission-help .help h3").length,
    permission: document.querySelector("#permission")?.hidden,
  }));
  await app.click("#permission-help .quiet-note button", { timeout: 5000 }).catch(() => null);
  check("notifications that arrive without popping up: a quiet line in Settings, with the way to the phone's setting",
    quiet.note.includes("בשקט") && quiet.warning === 0 && quiet.permission === false && (await fake(() => window.__fake.settings)) === 1, JSON.stringify(quiet));

  // Asked again, and the phone answers at once without asking (turned down
  // before): Enable opens its settings, and once allowed there, coming back
  // registers this phone.
  await app.evaluate(() => {
    window.__fake.status = { ...window.__fake.status, permission: "default", popup: true, importance: 4 };
    window.__fake.wontAsk = true;
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await app.waitForSelector("#enable:not([hidden])", { timeout: 8000 }).catch(() => null);
  const registeredBefore = await fake(() => window.__fake.registrations || 0);
  await app.click("#enable", { timeout: 5000 }).catch(() => null);
  await app.waitForFunction(() => window.__fake.settings === 2, null, { timeout: 5000 }).catch(() => null);
  const sentToSettings = await fake(() => window.__fake.settings);
  // Back in the app: the WebView is not told (no visibilitychange), the app's resume is.
  await app.evaluate(() => {
    window.__fake.status = { ...window.__fake.status, permission: "granted" };
    window.__fake.fire("App", "resume", {});
  });
  await app.waitForFunction((n) => (window.__fake.registrations || 0) > n, registeredBefore, { timeout: 8000 }).catch(() => null);
  await app.waitForSelector("#enable[hidden]", { state: "attached", timeout: 5000 }).catch(() => null);
  const allowed = await app.evaluate(() => ({ registrations: window.__fake.registrations || 0, enable: document.getElementById("enable").hidden }));
  check("when the phone will not ask, Enable opens its notification settings; allowed there, back in the app this phone is registered",
    sentToSettings === 2 && allowed.registrations > registeredBefore && allowed.enable, JSON.stringify([sentToSettings, registeredBefore, allowed]));

  // Opened updated (asked before, in vain, by an app that could not ask): once,
  // a word that notifications work now, and the phone's question.
  await app.reload();
  await app.waitForSelector("#confirm[open]", { timeout: 15000 }).catch(() => null);
  const announced = await app.locator("#confirm-text").textContent().catch(() => "");
  const askedBefore = await fake(() => window.__fake.asked);
  await app.click("#confirm-ok", { timeout: 5000 }).catch(() => null);
  await app.waitForFunction(() => (window.__fake.registrations || 0) > 0, null, { timeout: 8000 }).catch(() => null);
  const afterAnnounce = await fake(() => [window.__fake.asked, window.__fake.registrations || 0]);
  await app.reload();
  await app.waitForTimeout(2500);
  const announcedAgain = await app.locator("#confirm[open]").count();
  check("updated, the app says once that notifications work now, and asks", announced.includes("ההתראות עובדות עכשיו")
    && afterAnnounce[0] === askedBefore + 1 && afterAnnounce[1] > 0 && announcedAgain === 0, JSON.stringify([announced, askedBefore, afterAnnounce, announcedAgain]));

  // (A new address, not only a new #: the page loads again.)
  await app.goto(`${origin}/?phone=1#t/${ready?.results_id}`);
  await app.waitForSelector("#tr-reader #tr-text .tr-seg", { timeout: 20000 }).catch(() => null);
  await app.screenshot({ path: path.join(OUT, "bt-9-app-transcript.png") });
  await app.click(".tr-toolbar button:has(use[href='#i-download'])", { timeout: 8000 }).catch(() => null);
  await app.click("#sheet .tr-choice:has-text('SRT')", { timeout: 5000 }).catch(() => null);
  await app.waitForFunction(() => window.__fake.saved, null, { timeout: 8000 }).catch(() => null);
  const savedFile = await fake(() => window.__fake.saved);
  const toastText = await app.locator("#toast").textContent().catch(() => "");
  check("export in the app: the phone saves the file (Downloads), and says so", savedFile?.name === "sample.srt" && savedFile.size > 20
    && toastText.includes("נשמר בהורדות"), JSON.stringify([savedFile, toastText]));
  await pressBack(false);
  await app.waitForTimeout(600);
  check("back from a transcript returns to the list", await app.locator("#tr-list").isVisible() && !app.url().includes("#t/"), app.url());
  const top = await app.evaluate(() => ({
    bar: document.querySelector(".bar").getBoundingClientRect().height,
    brand: Boolean(document.querySelector(".bar .brand").offsetParent),
    title: document.querySelector("#tr-list h2").getBoundingClientRect().top,
    tabs: document.getElementById("tabs").getBoundingClientRect().height,
  }));
  check("on a phone, no bar above the page holding only the mark: the page starts at the top, the tabs at the bottom",
    top.bar === 0 && !top.brand && top.title < 40 && top.tabs > 0, JSON.stringify(top));
  await app.screenshot({ path: path.join(OUT, "bt-9b-app-list.png") });
  await app.evaluate((url) => window.__fake.fire("App", "appUrlOpen", { url }), `${origin}/#t/${ready?.results_id}`);
  const linked = await app.waitForSelector("#tr-reader #tr-text .tr-seg", { timeout: 20000 }).catch(() => null);
  await app.screenshot({ path: path.join(OUT, "bt-10-app-link.png") });
  check("a link to app.ivrit.ai opened by the phone opens the transcript in the app", Boolean(linked), app.url());

  // Drive asked for on the phone is the signed-in account's; if Google answers for
  // another, the way to switch is right there: signing out.
  await app.route("**/auth/drive", (route) => route.fulfill({ status: 409, contentType: "application/json", body: '{"error":"different_account"}' }));
  await app.evaluate(() => document.getElementById("connect-drive").click());
  await app.waitForSelector("#toast:not([hidden]) #toast-action:not([hidden])", { timeout: 8000 }).catch(() => null);
  const driveAsked = await fake(() => window.__fake.drive);
  const otherAccount = await app.evaluate(() => [document.getElementById("toast-text").textContent, document.getElementById("toast-action").textContent]);
  check("in the app, Drive is asked for the signed-in account, and another account's Drive offers signing out",
    driveAsked?.email === "dana@example.com" && otherAccount[0].includes("חשבון Google אחר") && otherAccount[1] === "התנתקות",
    JSON.stringify([driveAsked, otherAccount]));
  const loggedOut = app.waitForRequest((r) => r.url().endsWith("/logout"), { timeout: 10000 }).catch(() => null);
  // Then the app starts again.
  const reloaded = app.waitForEvent("load", { timeout: 15000 }).catch(() => null);
  await app.click("#toast-action", { timeout: 5000 }).catch(() => null);
  await app.click("#confirm-ok", { timeout: 5000 }).catch(() => null);
  const signedOut = Boolean(await loggedOut);
  await reloaded;
  check("signing out from there forgets the phone's Google account and the server's sign-in",
    signedOut && (await app.evaluate(() => localStorage.getItem("fake-forgot-google"))) === "1");
  await phone.close();

  // --- the iPhone's app, which cannot transcribe a shared recording itself: with
  // transcribing on the device only, the page reads it from the phone in pieces
  // and transcribes it here, into My files, and the phone lets it go. The model
  // comes from the app (scripts/fetch-model.sh's files), not downloaded.
  await server("/settings", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ localOnly: true }) });
  const iphone = await browser.newContext({ viewport: { width: 390, height: 800 }, locale: "he-IL", isMobile: true, hasTouch: true });
  const fs = await import("node:fs");
  const shared = fs.readFileSync(path.join(ROOT, "store/fixtures/hebrew-12s.ogg")).toString("base64");
  (await import("node:child_process")).execFileSync(path.join(ROOT, "scripts/fetch-model.sh"), { stdio: "inherit" });
  await iphone.exposeFunction("__readModel", (name, offset, length) => {
    const fd = fs.openSync(path.join(ROOT, "shell/bundled/model", path.basename(name)), "r");
    try {
      const buf = Buffer.alloc(length);
      return buf.subarray(0, fs.readSync(fd, buf, 0, length, offset)).toString("base64");
    } finally {
      fs.closeSync(fd);
    }
  });
  await iphone.addInitScript(([session, shared]) => {
    if (!localStorage.getItem("app_session")) localStorage.setItem("app_session", JSON.stringify({ ...session, renewed_at: Date.now() }));
    const bytes = atob(shared);
    const fake = (window.__fake = { discarded: [], reads: 0, modelReads: 0 });
    const status = { available: true, permission: "granted", popup: true, platform: "ios", features: ["saveFiles", "appSettings", "readShared", "bundledModel"] };
    const files = [{ id: "share-1", name: "voice-note.ogg", type: "audio/ogg", size: bytes.length, durationMs: 12000, origin: "whatsapp", uploadId: "" }];
    const on = () => () => Promise.resolve({ remove() {} });
    const plugins = {
      IvritNative: {
        notificationStatus: async () => status,
        requestPermission: async () => status,
        pushRegistration: async () => ({ transport: "apns", token: "ab".repeat(32), key: "A".repeat(43), environment: "sandbox" }),
        configure: async () => ({}),
        takeOpened: async () => ({}),
        sharedFiles: async () => ({ files: files.filter((f) => !fake.discarded.includes(f.id)) }),
        discardShared: async ({ id }) => void fake.discarded.push(id),
        readShared: async ({ offset, length }) => (fake.reads++, { data: btoa(bytes.slice(offset, offset + length)) }),
        readModel: async ({ name, offset, length }) => (fake.modelReads++, { data: await window.__readModel(name, offset, length) }),
        addListener: on(),
      },
      SystemBars: { setStyle: async () => {} },
      App: { getInfo: async () => ({ version: "1.0", build: "999" }), getLaunchUrl: async () => ({}), addListener: on() },
    };
    window.Capacitor = {
      isNativePlatform: () => true,
      nativePromise: (plugin, method, options) =>
        method === "addListener" || !plugins[plugin]?.[method]
          ? Promise.reject(Object.assign(new Error(`${plugin}.${method} not implemented`), { code: "UNIMPLEMENTED" }))
          : Promise.resolve(plugins[plugin][method](options)),
      addListener: () => ({ remove() {} }),
    };
  }, [info.session, shared]);
  const ios = await iphone.newPage();
  ios.on("pageerror", (e) => errors.push(`iphone: ${e}`));
  const downloads = [];
  iphone.on("request", (r) => r.url().includes("zipformer2-66m-streaming-he") && downloads.push(r.url()));
  await ios.goto(`${origin}/__test/login?email=dana@example.com&sub=dana-sub&to=/`);
  const fromShare = await ios.waitForSelector("#tr-feed .tr-file.openable .msg-title:text-is('voice-note.ogg')", { timeout: 240000 }).catch(() => null);
  await ios.waitForFunction(() => window.__fake.discarded.length > 0, null, { timeout: 10000 }).catch(() => null);
  const iosFake = await ios.evaluate(() => window.__fake);
  await ios.screenshot({ path: path.join(OUT, "bt-11-iphone-shared.png") });
  check("on iPhone, a recording shared with transcribing on the device only is transcribed in the page, into My files, and let go",
    Boolean(fromShare) && iosFake.reads > 0 && iosFake.discarded.includes("share-1"), JSON.stringify(iosFake));
  check("the model the app carries is read from it, and nothing is downloaded", iosFake.modelReads >= 5 && downloads.length === 0,
    JSON.stringify({ modelReads: iosFake.modelReads, downloads }));
  await iphone.close();
  await server("/settings", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ localOnly: false }) });

  // --- the admin page: Turbo against the small model. Eliezer's edges report short
  // recordings transcribed by both (numbers only); an admin sets how short and reads them.
  // The server takes ada (its cookie) for the admin, in a browser of her own.
  const adminContext = await browser.newContext({ viewport: { width: 1280, height: 900 }, locale: "he-IL" });
  await adminContext.addInitScript((session) => {
    if (!localStorage.getItem("app_session")) localStorage.setItem("app_session", JSON.stringify({ ...session, renewed_at: Date.now() }));
  }, info.session);
  const adminPage = await adminContext.newPage();
  adminPage.on("pageerror", (e) => errors.push(`admin: ${e}`));
  await adminPage.goto(`${origin}/__test/login?email=ada@example.com&sub=ada-sub&to=/`);
  const comparison = (device, audioSeconds, words, otherWords, edits) => adminPage.evaluate((body) => fetch("/compare", {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
  }).then((r) => r.status), { platform: "edge", app: "ivrit 0.2.10", device, model: "ivrit-ai/whisper-large-v3-turbo-ct2",
    processor: "gpu", gpu: "Tesla T4", otherModel: "ivrit-ai/zipformer2-66m-streaming-he", audioSeconds, seconds: 10, otherSeconds: 1.5,
    words, otherWords, edits });
  const kept = [await comparison("azure-1-t4", 24, 40, 38, 6), await comparison("azure-1-t4", 50, 100, 100, 0),
    await comparison("azure-2-t4", 8, 10, 4, 7)];
  await adminPage.goto(`${origin}/#admin/compare`);
  const adminText = await adminPage.waitForFunction(() => document.querySelector(".tr-usage .tr-figures")?.closest("#tr-screen, body")?.innerText, null, { timeout: 20000 })
    .then((h) => h.jsonValue()).catch(() => "");
  await adminPage.screenshot({ path: path.join(OUT, "bt-12-admin-compare.png"), fullPage: true });
  check("the admin page shows Turbo against the small model: how many, how far apart, by edge",
    kept.every((s) => s === 204) && adminText.includes("טורבו מול המודל הקטן") && adminText.includes("azure-1-t4")
      && adminText.includes("azure-2-t4") && /הקלטות\s*3/.test(adminText) && adminText.includes("70%"),
    `${kept} ${adminText.slice(0, 300)}`);
  // A first sign-in asks whether to keep short recordings in Drive: no.
  if (await adminPage.isVisible("#confirm[open]")) await adminPage.click("#confirm button:not(#confirm-ok)");
  await adminPage.fill("section.card input[type=number]", "30");
  await adminPage.click("section.card form button[type=submit]");
  await adminPage.waitForFunction(() => fetch("/admin/compare").then((r) => r.json()).then((b) => b.seconds === 30), null, { timeout: 10000, polling: 500 }).catch(() => null);
  const told = await adminPage.evaluate(() => fetch("/admin/compare").then((r) => r.json()));
  check("...and sets how short a recording is for it", told.seconds === 30, JSON.stringify({ seconds: told.seconds }));
  await adminContext.close();

  // --- deleting the account, from Settings, where push is missing as in Android's web view:
  // this server forgets it, Communicator deletes it and refuses the session from before
  // (another device's, say), and the app is left
  await page.goto(`${origin}/`);
  await page.waitForSelector("#account-bar:not([hidden])", { timeout: 20000 });
  await page.evaluate(() => delete ServiceWorkerRegistration.prototype.pushManager);
  await openSettings(page);
  await page.click("#delete-account");
  await page.click("#confirm-ok");
  await page.waitForSelector("body.signed-out", { timeout: 20000 }).catch(() => null);
  const bootAfter = await server("/transcribe/boot");
  const meAfter = await comm.call("GET", "/api/me", { bearer: info.session.token });
  check("deleting the account clears this server's records and its sign-in, and Communicator's account, even without push",
    bootAfter.body?.signedIn === false && meAfter.status === 401
      && (await page.evaluate(() => localStorage.getItem("app_session"))) === null,
    JSON.stringify([bootAfter.body, meAfter.status]));

  const realErrors = errors.filter((e) => !/favicon|ERR_|Failed to load resource/.test(e));
  check("no script errors", realErrors.length === 0, realErrors.join(" | ").slice(0, 600));
} finally {
  await browser.close();
  stack.kill();
  await comm.stop?.();
  await fcm.close?.();
}
console.log(`\n${results.filter(Boolean).length}/${results.length} passed`);
process.exit(results.every(Boolean) ? 0 : 1);
