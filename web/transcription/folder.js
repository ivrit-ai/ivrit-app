// A copy of what My files keeps on this device, in a folder the user picks on this
// computer (the File System Access API: Chrome and Edge on a computer; Safari and
// Firefox have none): each transcript as text, and as JSON with its words, times
// and speakers, and its recording where it is kept. Written as each is saved
// (device.js save); the folder's handle is kept in IndexedDB. In a later visit
// the browser asks again before letting the page write there, and asking needs
// the user's click: ask() when they start transcribing, and Settings' button.
//
// In the Android app, a folder on the phone instead (Android's folder picker,
// through the app: usePhone, the shell's "phoneFiles"), written by the app itself,
// also with the app closed for what the phone transcribes in the background.

const DB_NAME = "ivrit-folder";
const KEY = "folder";

const inShell = Boolean(self.Capacitor?.isNativePlatform?.());
// The app's folder ({available, state, choose, forget, write(blob, name)}: web/app.js), or null.
let phone = null;
export const usePhone = (impl) => (phone = impl);
const onPhone = () => Boolean(phone?.available());
export const supported = () => onPhone() || (!inShell && typeof self.showDirectoryPicker === "function" && Boolean(self.indexedDB));

function handles(mode, fn) {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open(DB_NAME, 1);
    open.onupgradeneeded = () => open.result.createObjectStore("handles");
    open.onerror = () => reject(open.error);
    open.onsuccess = () => {
      const db = open.result;
      const tx = db.transaction("handles", mode);
      const request = fn(tx.objectStore("handles"));
      tx.oncomplete = () => {
        db.close();
        resolve(request?.result);
      };
      tx.onerror = () => {
        db.close();
        reject(tx.error);
      };
    };
  });
}

// The folder chosen, or null.
export async function chosen() {
  if (!supported()) return null;
  return (await handles("readonly", (s) => s.get(KEY)).catch(() => null)) || null;
}

// {name, access: "granted" | "prompt" | "denied"} of the folder chosen, or null.
export async function state() {
  if (onPhone()) {
    const now = await phone.state().catch(() => null);
    return now?.name ? { name: now.name, access: now.writable ? "granted" : "denied" } : null;
  }
  const dir = await chosen();
  if (!dir) return null;
  return { name: dir.name, access: await dir.queryPermission({ mode: "readwrite" }).catch(() => "denied") };
}

// The browser's folder picker (a click's): the folder kept, or null if none was picked.
export async function choose() {
  if (onPhone()) return phone.choose().catch(() => null);
  let dir;
  try {
    dir = await self.showDirectoryPicker({ id: "ivrit-files", mode: "readwrite", startIn: "documents" });
  } catch {
    return null;
  }
  await handles("readwrite", (s) => s.put(dir, KEY));
  return dir;
}

export const forget = () => (onPhone() ? phone.forget() : handles("readwrite", (s) => s.delete(KEY))).catch(() => {});

// Access to the folder again, where the browser wants to be asked (within a click). Whether it is had.
export async function ask() {
  if (onPhone()) return Boolean((await state())?.access === "granted");
  const dir = await chosen();
  if (!dir) return false;
  try {
    if ((await dir.queryPermission({ mode: "readwrite" })) === "granted") return true;
    return (await dir.requestPermission({ mode: "readwrite" })) === "granted";
  } catch {
    return false;
  }
}

// A name the file system takes, and one not taken yet in the folder ("name (2).txt").
const clean = (name) => name.replace(/[\\/:*?"<>|\u0000-\u001f]/g, "_").trim() || "transcript";

async function free(dir, name) {
  const dot = name.lastIndexOf(".");
  const [stem, ext] = dot > 0 ? [name.slice(0, dot), name.slice(dot)] : [name, ""];
  for (let n = 1; ; n++) {
    const candidate = n === 1 ? name : `${stem} (${n})${ext}`;
    try {
      await dir.getFileHandle(candidate);
    } catch (err) {
      if (err?.name === "NotFoundError") return candidate;
      throw err;
    }
  }
}

async function write(dir, name, blob) {
  const file = await dir.getFileHandle(await free(dir, name), { create: true });
  const out = await file.createWritable();
  await out.write(blob);
  await out.close();
}

// The transcript (and its recording) into the folder, if one is chosen and may be
// written to. Whether it was.
export async function copy(meta, segments, audio) {
  let put;
  if (onPhone()) {
    if ((await state())?.access !== "granted") return false;
    // The app names them (Android adds " (1)" where a name is taken).
    put = (name, blob) => phone.write(blob, name);
  } else {
    const dir = await chosen();
    if (!dir || (await dir.queryPermission({ mode: "readwrite" }).catch(() => "denied")) !== "granted") return false;
    put = (name, blob) => write(dir, name, blob);
  }
  const base = clean((meta.filename || "").replace(/\.[^.]{1,5}$/, ""));
  const text = segments.map((s) => (s.text || "").trim()).filter(Boolean).join("\n") + "\n";
  await put(`${base}.txt`, new Blob([text], { type: "text/plain" }));
  const doc = { source_filename: meta.filename || "", language: meta.language || "he", duration_seconds: meta.duration_seconds ?? null, engine: meta.engine || null, made: meta.made || null, segments };
  await put(`${base}.json`, new Blob([JSON.stringify(doc, null, 1)], { type: "application/json" }));
  if (audio) await put(clean(audio.name || meta.filename || "recording"), audio);
  return true;
}
