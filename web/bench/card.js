// The on-device benchmark's result, as the Lab page (just run) and /bench/ (shared)
// show it: a run's report (server/bench.py: what Benchmark.java sent, scored here)
// as a card, the leaderboard (each device's best) and every measurement as tables.
// Hebrew, as these pages are.

const esc = (t) => String(t ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);

export const clock = (seconds) => {
  const s = Math.round(seconds);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
};

// How many seconds of speech a second of work: over 1, faster than it was spoken.
export const speed = (run) => run.audioSeconds / run.seconds;

export const phone = (run) => [run.device?.manufacturer, run.device?.model].filter(Boolean).join(" ");

const where = (run) =>
  run.run?.processor === "gpu"
    ? `מעבד גרפי${run.run.backend ? ` (${run.run.backend}${run.run.chose === "webgpu" ? ", מנוע חדש" : ""})` : ""}${run.run.decoderCpu ? ", מפענח במעבד" : ""}`
    : "מעבד";

// Android's thermal status (0 none … 6 shutdown): from 2, moderate, the phone slows itself down.
const HOT = 2;
const hottest = (run) => Math.max(run.conditions?.start?.thermalStatus ?? 0, run.conditions?.end?.thermalStatus ?? 0);
const THERMAL = ["רגיל", "חם קצת", "חם (מאט)", "חם מאוד (מאט)", "חם מאוד (מאט)", "חם מאוד (מאט)", "חם מאוד (מאט)"];

function conditions(run) {
  const s = run.conditions?.start, e = run.conditions?.end;
  if (!s || !e) return "";
  const temp = (c) => (c?.batteryC == null ? "?" : `${c.batteryC.toFixed(0)}°`);
  return `<dt>חום</dt><dd>${esc(THERMAL[hottest(run)] ?? "?")} · סוללה ${temp(s)} ← ${temp(e)}</dd>
    <dt>בטעינה</dt><dd>${s.charging ? "כן" : "לא"}</dd>
    <dt>מסך דלוק</dt><dd>${s.screenOn || e.screenOn ? "כן" : "לא"}</dd>`;
}

export function card(run, url) {
  const accuracy = run.wer == null ? "—" : `${((1 - run.wer) * 100).toFixed(1)}%`;
  const stages = run.stages || {};
  const stage = (label, key) => (stages[key] ? `<dt>${label}</dt><dd>${stages[key].toFixed(1)} שנ׳</dd>` : "");
  return `<div class="bench-card">
    <div class="bench-big">${clock(run.seconds)}</div>
    <div class="bench-sub">5 דקות של עברית, פי ${speed(run).toFixed(2)} ממהירות הדיבור</div>
    <div class="bench-verified ${run.verified ? "ok" : ""}">${run.verified ? "✓ מאומת על ידי Google Play" : "לא מאומת"}</div>
    ${hottest(run) >= HOT ? `<div class="bench-hot">הטלפון התחמם במהלך הבדיקה והאט את עצמו: התוצאה איטית מהרגיל.</div>` : ""}
    <dl class="bench-facts">
      <dt>דיוק</dt><dd>${accuracy}</dd>
      <dt>דוברים</dt><dd>${esc(run.speakersFound ?? "—")}</dd>
      <dt>${run.device?.android ? "טלפון" : "מכשיר"}</dt><dd>${esc(phone(run))}</dd>
      ${run.device?.soc ? `<dt>שבב</dt><dd>${esc(run.device.soc)}</dd>` : ""}
      <dt>רץ על</dt><dd>${esc(where(run))}</dd>
    </dl>
    <details class="bench-more"><summary>פרטים</summary>
      <dl class="bench-facts">
        ${stage("הכנה", "prepare")}${stage("טעינת המודל", "load")}${stage("תמלול", "transcribe")}${stage("טביעות קול", "prints")}${stage("זיהוי דוברים", "cluster")}
        ${stage("בדיקת המעבד הגרפי (פעם ראשונה)", "check")}${stage("כיוון התהליכונים (פעם ראשונה)", "tune")}
        <dt>מודל</dt><dd>${esc(run.engine)}</dd>
        <dt>גרסה</dt><dd>${esc(run.app)}</dd>
        ${run.run?.gpu ? `<dt>מעבד גרפי</dt><dd>${esc(run.run.gpu)}</dd>` : ""}
        <dt>תהליכונים</dt><dd>${esc(run.run?.threads)} / מפענח ${esc(run.run?.decodeThreads)}</dd>
        ${run.device?.android ? `<dt>Android</dt><dd>${esc(run.device.android)}</dd>` : ""}
        ${conditions(run)}
      </dl>
    </details>
    ${url ? `<p class="bench-link"><a href="${esc(url)}">${esc(url)}</a></p>` : ""}
  </div>`;
}

// The leaderboard: each phone's fastest run, fastest first.
export function board(runs, versions) {
  const rows = runs.map((r, i) => `<tr>
    <td class="n">${i + 1}</td>
    <td><a href="/bench/?id=${encodeURIComponent(r.id)}">${esc(phone(r))}</a>${r.verified ? ` <span title="מאומת על ידי Google Play">✓</span>` : ""}${r.device?.soc ? `<div class="bench-soc">${esc(r.device.soc)}</div>` : ""}
      ${versions ? `<div class="bench-soc">${esc(r.engine)} · ${esc(r.app)}</div>` : ""}<div class="bench-soc bench-narrow">${esc(where(r))}</div></td>
    <td class="n">${clock(r.seconds)}</td>
    <td class="n">${speed(r).toFixed(2)}×</td>
    <td class="n">${r.wer == null ? "—" : `${((1 - r.wer) * 100).toFixed(1)}%`}</td>
    <td>${esc(where(r))}</td>
  </tr>`);
  return `<table class="bench-board"><thead><tr><th>#</th><th>מכשיר</th><th>זמן</th><th>מהירות</th><th>דיוק</th><th>רץ על</th></tr></thead>
    <tbody>${rows.join("")}</tbody></table>`;
}

// Every measurement, by the column chosen (a header's button; again, the other way).
const day = new Intl.DateTimeFormat("he-IL", { day: "numeric", month: "numeric", year: "2-digit" });
export const COLUMNS = [
  { key: "device", label: "מכשיר", value: (r) => phone(r), text: true },
  { key: "date", label: "תאריך", value: (r) => r.created_at },
  { key: "seconds", label: "זמן", value: (r) => r.seconds },
  { key: "speed", label: "מהירות", value: (r) => speed(r) },
  { key: "accuracy", label: "דיוק", value: (r) => (r.wer == null ? -1 : 1 - r.wer) },
  { key: "where", label: "רץ על", value: (r) => where(r), text: true },
];

export function measurements(runs, sort, versions) {
  const column = COLUMNS.find((c) => c.key === sort.key) || COLUMNS[2];
  const sign = sort.ascending ? 1 : -1;
  const sorted = [...runs].sort((a, b) => {
    const x = column.value(a), y = column.value(b);
    return sign * (column.text ? String(x).localeCompare(String(y), "he") : x - y);
  });
  const head = COLUMNS.map((c) => `<th><button type="button" class="bench-sort" data-sort="${c.key}" aria-sort="${
    c.key === column.key ? (sort.ascending ? "ascending" : "descending") : "none"}">${c.label}${c.key === column.key ? (sort.ascending ? " ▲" : " ▼") : ""}</button></th>`);
  const rows = sorted.map((r) => `<tr>
    <td><a href="/bench/?id=${encodeURIComponent(r.id)}">${esc(phone(r))}</a>${r.verified ? ` <span title="מאומת על ידי Google Play">✓</span>` : ""}${r.device?.soc ? `<div class="bench-soc">${esc(r.device.soc)}</div>` : ""}
      ${versions ? `<div class="bench-soc">${esc(r.engine)} · ${esc(r.app)}</div>` : ""}<div class="bench-soc bench-narrow">${esc(where(r))}</div></td>
    <td class="n">${r.created_at ? day.format(r.created_at * 1000) : "—"}</td>
    <td class="n">${clock(r.seconds)}</td>
    <td class="n">${speed(r).toFixed(2)}×</td>
    <td class="n">${r.wer == null ? "—" : `${((1 - r.wer) * 100).toFixed(1)}%`}</td>
    <td>${esc(where(r))}</td>
  </tr>`);
  return `<table class="bench-board"><thead><tr>${head.join("")}</tr></thead><tbody>${rows.join("")}</tbody></table>`;
}

export const STYLE = `
  .bench-card { padding: 18px; border-radius: 16px; background: var(--card); border: 1px solid var(--line); margin: 12px 0; }
  .bench-big { font: 700 56px/1 var(--font-display); direction: ltr; text-align: center; font-variant-numeric: tabular-nums; }
  .bench-sub { text-align: center; color: var(--ink-2); margin: 6px 0 6px; }
  .bench-verified { text-align: center; font-size: 13px; color: var(--muted); margin: 0 0 14px; }
  .bench-verified.ok { color: var(--ok); }
  .bench-hot { text-align: center; font-size: 13px; color: var(--danger); margin: -8px 0 14px; }
  .bench-facts { display: grid; grid-template-columns: max-content 1fr; gap: 6px 14px; margin: 8px 0; font-size: 15px; }
  .bench-facts dt { color: var(--muted); }
  .bench-facts dd { margin: 0; overflow-wrap: anywhere; }
  .bench-more summary { cursor: pointer; color: var(--muted); }
  .bench-link { font-size: 14px; direction: ltr; text-align: left; overflow-wrap: anywhere; }
  .bench-board { width: 100%; border-collapse: collapse; font-size: 14px; margin-top: 8px; }
  .bench-board th, .bench-board td { padding: 8px 4px; border-top: 1px solid var(--line-soft); text-align: start; vertical-align: top; }
  .bench-board td.n { direction: ltr; text-align: end; font-variant-numeric: tabular-nums; }
  .bench-soc { font-size: 12px; color: var(--muted); }
  .bench-sort { all: unset; cursor: pointer; font-weight: 600; }
  .bench-sort:focus-visible { outline: 2px solid var(--accent, currentColor); outline-offset: 2px; }
  .bench-views { display: flex; gap: 8px; margin: 8px 0; flex-wrap: wrap; }
  .bench-views button { font: inherit; padding: 6px 14px; border-radius: 999px; border: 1px solid var(--line); background: none; color: inherit; cursor: pointer; }
  .bench-views button[aria-pressed="true"] { background: var(--ink, currentColor); color: var(--card, #fff); border-color: transparent; }
  .bench-wide { overflow-x: auto; }
  .bench-narrow { display: none; }
  @media (max-width: 560px) {
    .bench-board th:last-child, .bench-board td:last-child { display: none; }
    .bench-narrow { display: block; }
  }
`;
