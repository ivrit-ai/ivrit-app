// The admins' panel (#admin/<section>), a sidebar of sections:
// - usage: the Android app's (server/usage.py): people and opens over a day, a week, a
//   month and more, day by day, and which notifications are tapped;
// - compare: short recordings transcribed with Turbo and the small model too, on
//   Eliezer's edges (server/compare.py): how long a recording may be for it, and how far
//   apart the two came out, overall, by length, by edge, by model and processor, by day;
//   every row saved as CSV;
// - messages: one-time pop-ups to everyone (Communicator's broadcasts), a test to
//   oneself first, and each one sent with its own history (#admin/messages/<id>);
// - quotas: weekly quota caps raised for someone (a person looked up, their cap set or
//   put back to everyone's);
// - shared: every shared file (server/shared_files.py), with its link, where it came
//   from, its state and who saved it last; turning a link off or on, replacing a
//   leaked one; and exporting files to the export bucket - those ticked, those pasted
//   from the campaign's sheet (links, codes or ids), or all.
// Admins are named by the server's ADMIN_EMAILS (and, for messages, Communicator's).

import { serverError, tr } from "./strings.js";
import { copyLink } from "./shared.js";
import { clock } from "./transcript.js";

let host = null;
let screen = null; // the panel, while shown
let nav = null;
let body = null;
let path = "";

const day = (seconds) => (seconds ? new Date(seconds * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" }) : "");
const when = (seconds) => (seconds ? new Date(seconds * 1000).toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "");

const SECTIONS = ["usage", "compare", "messages", "quotas", "shared"];

// path: what follows #admin/ ("", "usage", "messages/<id>"...). The panel stays as it
// is from one section to another; only its body changes.
export function open(hostApi, showScreen, back, at) {
  host = hostApi;
  const { el, icon } = host;
  path = at;
  if (!screen?.isConnected) {
    nav = el("nav", { class: "tr-admin-nav", "aria-label": tr("adminTitle") }, SECTIONS.map((section) =>
      el("a", { href: `#admin/${section}`, "data-section": section, text: tr(`adminNav_${section}`) })));
    body = el("div", { class: "stack tr-admin-body" });
    screen = el("div", { class: "tr-reader tr-admin", id: "tr-reader" }, [
      el("button", { class: "btn quiet small tr-back", type: "button", onclick: back }, [icon("back"), el("span", { text: tr("back") })]),
      el("h2", { class: "title", text: tr("adminTitle") }),
      el("div", { class: "tr-admin-panel" }, [nav, body]),
    ]);
    showScreen(screen);
  }
  load();
}

// The section the address names (the first, by default), drawn from its own answers.
async function load() {
  const { el } = host;
  const [section, id] = path.split("/");
  const current = SECTIONS.includes(section) ? section : SECTIONS[0];
  for (const link of nav.children) {
    if (link.dataset.section === current) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const shown = path;
  body.classList.add("loading");
  try {
    const node = await draw(current, id);
    if (path !== shown) return; // another section was chosen meanwhile
    body.replaceChildren(node);
  } catch (err) {
    if (path === shown) body.replaceChildren(el("p", { class: "muted", text: serverError(err.data, "adminLoadError") }));
  } finally {
    if (path === shown) body.classList.remove("loading");
  }
}

async function draw(section, id) {
  const { el } = host;
  if (section === "usage") return usage(await host.server("/admin/usage"));
  if (section === "compare") return comparisons(await host.server("/admin/compare"));
  if (section === "quotas") return quotas(await host.server("/admin/quota"));
  if (section === "shared") return sharedFiles(await host.server("/admin/shared"));
  // Messages are Communicator's, which has its own ADMIN_EMAILS.
  const refused = (err) => {
    if (err?.status === 401 || err?.status === 403) return null;
    throw err;
  };
  if (id) {
    const one = await host.communicator(`/api/admin/broadcasts/${encodeURIComponent(id)}`).catch(refused);
    return one ? broadcastHistory(one) : el("p", { class: "muted", text: tr("adminNotCommunicatorAdmin") });
  }
  const [sent, sources] = await Promise.all([
    host.communicator("/api/admin/broadcasts").catch(refused),
    host.communicator("/api/admin/sources").catch(refused),
  ]);
  if (!sent || !sources) return el("p", { class: "muted", text: tr("adminNotCommunicatorAdmin") });
  return broadcasts(sent, sources.sources.filter((x) => x.enabled));
}

async function act(run, done) {
  try {
    await run();
    if (done) host.toast(tr(done));
    await load();
  } catch (err) {
    host.toast(serverError(err.data, "adminActionError"));
  }
}

// ------------------------------------------------------------------ the Android app's usage

const count = (n) => Number(n || 0).toLocaleString();
// A day ("YYYY-MM-DD", Israel's) so many days before another.
const daysBefore = (dayText, days) => {
  const date = new Date(`${dayText}T12:00:00Z`);
  date.setUTCDate(date.getUTCDate() - days);
  return date.toISOString().slice(0, 10);
};
const shortDay = (dayText) => new Date(`${dayText}T12:00:00Z`).toLocaleDateString(undefined, { day: "numeric", month: "short", timeZone: "UTC" });
const percent = (part, whole) => (whole ? `${Math.round((100 * part) / whole)}%` : "–");
const SVG = "http://www.w3.org/2000/svg";

// Every day from one to another, as the server counted it or as nothing at all: the
// server lists only days something happened, and a chart's days must not skip.
function everyDay(days, from, to) {
  const counted = new Map(days.map((d) => [d.day, d]));
  const out = [];
  for (let d = from; d <= to; d = daysBefore(d, -1)) out.push(counted.get(d) ?? { day: d, installs: 0, accounts: 0, opens: 0, shown: 0, tapped: 0 });
  return out;
}

// A round top for the y axis: 1, 2 or 5 times a power of ten.
function niceMax(value) {
  if (value <= 0) return 1;
  const power = 10 ** Math.floor(Math.log10(value));
  return [1, 2, 5, 10].map((m) => m * power).find((m) => m >= value);
}

// Numbers in rows, the first column a name and the rest numbers.
function table(head, rows) {
  const { el } = host;
  return el("table", { class: "tr-table" }, [
    el("thead", {}, el("tr", {}, head.map((h, i) => el("th", { class: i ? "num" : "", text: h })))),
    el("tbody", {}, rows.map((r) => el("tr", {}, r.map((c, i) => el("td", { class: i ? "num" : "", text: c }))))),
  ]);
}

// Every number a chart draws is also in a table, for whoever cannot read the chart.
function asTable(head, rows) {
  return host.el("details", { class: "tr-usage-table" }, [host.el("summary", { class: "muted", text: tr("usageTable") }), table(head, rows)]);
}

function usage(u) {
  const { el } = host;
  const title = el("h3", { text: tr("usageTitle") });
  if (!u.since) return el("section", { class: "card stack" }, [title, el("p", { class: "muted", text: tr("usageNone") })]);
  const days = everyDay(u.days, u.since > daysBefore(u.today, 89) ? u.since : daysBefore(u.today, 89), u.today);
  // Opens a day per device that opened the app that day, over the last 30 days.
  const month = days.slice(-30);
  const activeDays = month.reduce((sum, d) => sum + d.installs, 0);
  const perDay = activeDays ? (month.reduce((sum, d) => sum + d.opens, 0) / activeDays).toFixed(1) : "–";
  const windowName = (w) => (w.days === 1 ? tr("usageToday") : tr("usageDays", { days: w.days }));
  return el("section", { class: "card stack tr-usage" }, [
    title,
    el("p", { class: "muted", text: tr("usageSince", { day: shortDay(u.since) }) }),
    el("div", { class: "tr-figures" }, u.windows.map((w) => el("div", { class: "tr-figure" }, [
      el("span", { class: "muted", text: windowName(w) }),
      el("b", { text: count(w.installs) }),
      el("span", { text: tr("usageInstalls") }),
      el("span", { class: "muted", text: tr("usageTileLine", { accounts: count(w.accounts), opens: count(w.opens) }) }),
    ]))),
    el("p", { text: tr("usagePerDay", { n: perDay }) }),
    lineChart(tr("usageActiveDaily"), days, [
      { key: "installs", name: tr("usageInstalls"), short: tr("usageDevicesShort") },
      { key: "accounts", name: tr("usageAccounts"), short: tr("usageAccountsShort") },
    ]),
    lineChart(tr("usageOpensDaily"), days, [{ key: "opens", name: tr("usageOpens") }]),
    lineChart(tr("usageNotificationsDaily"), days, [{ key: "shown", name: tr("usageShown") }, { key: "tapped", name: tr("usageTapped") }]),
    asTable(
      [tr("usageDate"), tr("usageAccounts"), tr("usageInstalls"), tr("usageOpens"), tr("usageShown"), tr("usageTapped")],
      days.slice().reverse().map((d) => [shortDay(d.day), count(d.accounts), count(d.installs), count(d.opens), count(d.shown), count(d.tapped)]),
    ),
    el("h3", { text: tr("usageNotifications") }),
    u.notifications.length
      ? kindBars(u.notifications)
      : el("p", { class: "muted", text: "–" }),
    u.notifications.length
      ? asTable(
          [tr("usageKind"), tr("usageShown"), tr("usageTapped"), tr("usageTapRate")],
          u.notifications.map((n) => [tr(`usageNotification_${n.notification}`), count(n.shown), count(n.tapped), percent(n.tapped, n.shown)]),
        )
      : null,
  ]);
}

// Lines over days, on one axis (every series counts the same kind of thing), each
// series in its fixed color (--series-N, by its place in the list), named in a legend
// and at its line's end. A crosshair follows the pointer (or the arrow keys) to the
// nearest day and reads out every series there.
function lineChart(title, days, series) {
  const { el } = host;
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("class", "tr-chart tr-usage-chart");
  svg.setAttribute("tabindex", "0");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", title);
  const tip = el("div", { class: "tr-tip", hidden: true });
  const box = el("div", { class: "tr-usage-plot", dir: "ltr" }, [svg, tip]);
  const card = el("div", { class: "stack tr-usage-card" }, [
    el("h4", { text: title }),
    series.length > 1
      ? el("div", { class: "tr-legend tr-legend-lines" }, series.map((s, i) => el("span", {}, [el("i", { class: `s${i + 1}` }), document.createTextNode(s.name)])))
      : null,
    box,
  ]);
  requestAnimationFrame(() => {
    const W = svg.clientWidth || 600, H = 180, L = 36, R = 10, T = 16, B = 22;
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    const n = days.length;
    const max = niceMax(Math.max(...series.flatMap((s) => days.map((d) => d[s.key]))));
    const x = (i) => L + (n === 1 ? (W - L - R) / 2 : (i / (n - 1)) * (W - L - R));
    const y = (v) => T + (H - T - B) * (1 - v / max);
    const add = (tag, attrs, text) => {
      const node = document.createElementNS(SVG, tag);
      for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
      if (text != null) node.textContent = text;
      svg.append(node);
      return node;
    };
    for (const v of [0, max / 2, max]) {
      add("line", { class: "axis", x1: L, x2: W - R, y1: y(v), y2: y(v) });
      add("text", { class: "axis-label", x: L - 6, y: y(v) + 3, "text-anchor": "end" }, count(v));
    }
    for (const i of [0, Math.floor((n - 1) / 2), n - 1]) {
      add("text", { class: "axis-label", x: x(i), y: H - 6, "text-anchor": i === 0 ? "start" : i === n - 1 ? "end" : "middle" }, shortDay(days[i].day));
    }
    series.forEach((s, k) => {
      add("polyline", { class: `line s${k + 1}`, points: days.map((d, i) => `${x(i).toFixed(1)},${y(d[s.key]).toFixed(1)}`).join(" ") });
    });
    // Each line's name at its end, above it; kept apart where the ends meet.
    const ends = series.map((s, k) => ({ k, s, at: y(days[n - 1][s.key]) })).sort((a, b) => a.at - b.at);
    ends.forEach((e, j) => {
      if (j && e.at - ends[j - 1].at < 12) e.at = ends[j - 1].at + 12;
      if (series.length > 1) add("text", { class: "end-label", x: W - R, y: Math.max(e.at - 6, 10), "text-anchor": "end" }, e.s.short ?? e.s.name);
    });
    const cross = add("line", { class: "crosshair", y1: T, y2: H - B, visibility: "hidden" });
    const dots = series.map((_, k) => add("circle", { class: `dot s${k + 1}`, r: 4, visibility: "hidden" }));
    let at = null;
    const show = (i) => {
      at = Math.max(0, Math.min(n - 1, i));
      const d = days[at];
      cross.setAttribute("x1", x(at));
      cross.setAttribute("x2", x(at));
      cross.setAttribute("visibility", "visible");
      series.forEach((s, k) => {
        dots[k].setAttribute("cx", x(at));
        dots[k].setAttribute("cy", y(d[s.key]));
        dots[k].setAttribute("visibility", "visible");
      });
      tip.replaceChildren(
        el("div", { class: "muted", text: shortDay(d.day) }),
        ...series.map((s, k) => el("div", { class: "tr-tip-row" }, [el("i", { class: `s${k + 1}` }), el("b", { text: count(d[s.key]) }), el("span", { class: "muted", text: s.name })])),
      );
      tip.hidden = false;
      const left = (x(at) / W) * box.clientWidth;
      tip.style.left = `${Math.min(Math.max(left - tip.offsetWidth / 2, 0), box.clientWidth - tip.offsetWidth)}px`;
    };
    const hide = () => {
      at = null;
      tip.hidden = true;
      cross.setAttribute("visibility", "hidden");
      dots.forEach((dot) => dot.setAttribute("visibility", "hidden"));
    };
    svg.addEventListener("pointermove", (e) => {
      const rect = svg.getBoundingClientRect();
      const px = ((e.clientX - rect.left) / rect.width) * W;
      show(Math.round(((px - L) / (W - L - R)) * (n - 1)));
    });
    svg.addEventListener("pointerleave", hide);
    svg.addEventListener("blur", hide);
    svg.addEventListener("focus", () => show(n - 1));
    svg.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      show((at ?? n - 1) + (e.key === "ArrowRight" ? 1 : -1));
    });
  });
  return card;
}

// Each kind of notification: how many were shown and how many tapped, as two bars from
// one baseline, with their numbers and the share tapped.
function kindBars(notifications) {
  const { el } = host;
  const max = Math.max(...notifications.map((n) => n.shown), 1);
  const bar = (value, k, name) => el("div", { class: "tr-bar-row" }, [
    el("div", { class: "tr-bar-track" }, [el("div", { class: `tr-bar s${k}`, style: `width:${Math.max((100 * value) / max, value ? 1 : 0)}%`, title: `${name}: ${count(value)}` })]),
    el("span", { class: "num", text: count(value) }),
  ]);
  return el("div", { class: "stack tr-usage-card" }, [
    el("div", { class: "tr-legend" }, [
      el("span", {}, [el("i", { class: "box s1" }), document.createTextNode(tr("usageShown"))]),
      el("span", {}, [el("i", { class: "box s2" }), document.createTextNode(tr("usageTapped"))]),
    ]),
    ...notifications.map((n) => el("div", { class: "tr-kind" }, [
      el("div", { class: "row spread" }, [
        el("span", { text: tr(`usageNotification_${n.notification}`) }),
        el("span", { class: "muted", text: tr("usageTappedShare", { rate: percent(n.tapped, n.shown) }) }),
      ]),
      bar(n.shown, 1, tr("usageShown")),
      bar(n.tapped, 2, tr("usageTapped")),
    ])),
  ]);
}

// ------------------------------------------------------------------ Turbo against the small model

const share = (x) => (x === null || x === undefined ? "–" : `${(100 * x).toFixed(x > 0 && x < 0.1 ? 1 : 0)}%`);
const pace = (x) => (x ? tr("comparePace", { pace: x.toFixed(2) }) : "–");

function comparisons(c) {
  const { el } = host;
  const t = c.total;
  const seconds = el("input", { class: "tr-input", type: "number", min: "0", max: String(c.max), step: "1", required: true, dir: "ltr", value: String(c.seconds) });
  const form = el("form", { class: "row" }, [
    el("label", { class: "tr-field grow" }, [el("span", { class: "muted", text: tr("compareSeconds", { max: c.max }) }), seconds]),
    el("button", { class: "btn primary small", type: "submit", text: tr("save") }),
  ]);
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    act(() => host.server("/admin/compare/settings", { method: "POST", body: { seconds: Number(seconds.value) } }), "compareSaved");
  });
  const setting = el("section", { class: "card stack" }, [
    el("h3", { text: tr("compareTitle") }),
    el("p", { class: "muted", text: tr("compareIntro") }),
    form,
    el("p", { class: "muted", text: c.setBy ? tr("compareSetBy", { who: c.setBy, when: when(c.setAt) }) : tr("compareDefault", { seconds: c.default }) }),
  ]);
  if (!t.count) return el("div", { class: "stack" }, [setting, el("section", { class: "card stack" }, [el("p", { class: "muted", text: tr("compareNone") })])]);
  // Each group's row: its name, then how many, the mean and median difference, how
  // many far apart, and each model's time against the recording's.
  const head = (name) => [name, tr("compareCount"), tr("compareMean"), tr("compareMedian"), tr("compareFarShort", { percent: share(c.far) }), tr("compareTurboPace"), tr("compareOtherPace")];
  const row = (name, g) => [name, count(g.count), share(g.mean), share(g.median), count(g.far), pace(g.pace), pace(g.otherPace)];
  const spread = c.wer.counts;
  const most = Math.max(...spread, 1);
  const spreadName = (i) => (i === 0 ? tr("compareSame")
    : i <= c.wer.edges.length ? tr("compareUpTo", { percent: share(c.wer.edges[i - 1]) }) : tr("compareOver", { percent: share(c.wer.edges.at(-1)) }));
  const lengthName = (g, i) => (g.upTo ? tr("compareLengthUpTo", { seconds: g.upTo }) : tr("compareLengthOver", { seconds: c.lengths[i - 1].upTo }));
  // Every day of the window, those with no comparison too, for the chart.
  const counted = new Map(c.days.map((d) => [d.key, d]));
  const days = [];
  for (let d = c.since; d <= c.days.at(-1).key; d = daysBefore(d, -1)) days.push({ day: d, count: counted.get(d)?.count ?? 0 });
  const save = async () => {
    try {
      const { columns, rows } = await host.server("/admin/compare/rows");
      // A cell a spreadsheet would run as a formula (a device names itself) stays text.
      const cell = (v) => {
        const text = v === null || v === undefined ? "" : String(v);
        const safe = /^[=+\-@]/.test(text) && typeof v === "string" ? `'${text}` : text;
        return /[",\n]/.test(safe) ? `"${safe.replaceAll('"', '""')}"` : safe;
      };
      const csv = [columns, ...rows].map((r) => r.map(cell).join(",")).join("\n") + "\n";
      await host.saveFile(new Blob([csv], { type: "text/csv" }), "turbo-and-small-model.csv");
    } catch (err) {
      host.toast(serverError(err.data, "adminActionError"));
    }
  };
  return el("div", { class: "stack" }, [
    setting,
    el("section", { class: "card stack tr-usage" }, [
      el("p", { class: "muted", text: tr("compareSince", { day: shortDay(c.since) }) }),
      el("div", { class: "tr-figures" }, [
        [tr("compareCount"), count(t.count), tr("compareMinutes", { minutes: (t.audioSeconds / 60).toFixed(1) })],
        [tr("compareMedian"), share(t.median), tr("compareMeanLine", { mean: share(t.mean), p90: share(t.p90) })],
        [tr("compareFar", { percent: share(c.far) }), count(t.far), percent(t.far, t.count)],
        [tr("compareTurboPace"), pace(t.pace), tr("compareOtherLine", { pace: pace(t.otherPace) })],
      ].map(([name, value, line]) => el("div", { class: "tr-figure" }, [
        el("span", { class: "muted", text: name }),
        el("b", { text: value }),
        el("span", { class: "muted", text: line }),
      ]))),
      el("h4", { text: tr("compareSpread") }),
      el("div", { class: "stack tr-usage-card" }, spread.map((n, i) => el("div", { class: "tr-kind" }, [
        el("div", { class: "row spread" }, [el("span", { text: spreadName(i) }), el("span", { class: "muted", text: percent(n, t.count) })]),
        el("div", { class: "tr-bar-row" }, [
          el("div", { class: "tr-bar-track" }, [el("div", { class: "tr-bar s1", style: `width:${Math.max((100 * n) / most, n ? 1 : 0)}%` })]),
          el("span", { class: "num", text: count(n) }),
        ]),
      ]))),
      asTable([tr("compareSpread"), tr("compareCount")], spread.map((n, i) => [spreadName(i), count(n)])),
      lineChart(tr("compareDaily"), days, [{ key: "count", name: tr("compareCount") }]),
      el("h4", { text: tr("compareByLength") }),
      table(head(tr("compareLength")), c.lengths.map((g, i) => row(lengthName(g, i), g))),
      el("h4", { text: tr("compareByDevice") }),
      table(head(tr("compareDevice")), c.devices.map((g) => row(g.key, g))),
      el("h4", { text: tr("compareByRun") }),
      table(head(tr("compareRun")), c.runs.map((g) => row(g.key, g))),
      el("h4", { text: tr("compareByDay") }),
      asTable(head(tr("usageDate")), c.days.slice().reverse().map((g) => row(shortDay(g.key), g))),
      el("h4", { text: tr("compareRecent") }),
      table(
        [tr("compareWhen"), tr("compareDevice"), tr("compareLength"), tr("compareWords"), tr("compareDifference")],
        c.recent.map((r) => [when(r.at), r.device, tr("compareSecondsShort", { seconds: r.audio_seconds.toFixed(1) }), `\u2066${r.words} / ${r.other_words}\u2069`, share(r.wer)]),
      ),
      el("div", { class: "row end" }, [el("button", { class: "btn small", type: "button", text: tr("compareCsv"), onclick: save })]),
    ]),
  ]);
}

// ------------------------------------------------------------------ broadcasts

// Links in a broadcast's text, live, found as the pop-up finds them (web/app.js).
const URL_IN_TEXT =
  /(?<![@\w.\/])(?:(?:https?:\/\/|www\.)[^\s<>"']*[^\s<>"'.,;:!?)\]]|[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.(?:ai|com|org|net|io|il)\b(?:\/[^\s<>"']*[^\s<>"'.,;:!?)\]])?)/gi;
function withLinks(text) {
  const { el } = host;
  const nodes = [];
  let at = 0;
  for (const match of text.matchAll(URL_IN_TEXT)) {
    if (match.index > at) nodes.push(document.createTextNode(text.slice(at, match.index)));
    const href = /^https?:\/\//i.test(match[0]) ? match[0] : `https://${match[0]}`;
    nodes.push(el("a", { href, text: match[0], target: "_blank", rel: "noopener noreferrer", dir: "ltr" }));
    at = match.index + match[0].length;
  }
  if (at < text.length) nodes.push(document.createTextNode(text.slice(at)));
  return nodes;
}

// A one-time pop-up to everyone with notifications on (browsers and phones), through
// Communicator, from one of its sources (the ivrit.ai app's, unless chosen otherwise);
// waiting 14 days for whoever has not opened the app. Links are part of its text. Each
// one sent, with its text, and how many got it, read it, and clicked a link in it.
function broadcasts(sent, sources) {
  const { el } = host;
  const field = (label, input) => el("label", { class: "tr-field" }, [el("span", { class: "muted", text: label }), input]);
  const heading = (lang) => el("input", { class: "tr-input", type: "text", required: true, maxlength: "120", dir: lang === "he" ? "rtl" : "ltr" });
  const text = (lang) => el("textarea", { class: "tr-input", rows: 4, required: true, maxlength: "4000", dir: lang === "he" ? "rtl" : "ltr" });
  const he = { title: heading("he"), body: text("he") };
  const en = { title: heading("en"), body: text("en") };
  const source = el("select", { class: "tr-select" }, sources.map((x) => el("option", { value: x.id, text: x.name })));
  source.value = (sources.find((x) => x.name === "ivrit.ai") ?? sources[0])?.id ?? "";
  const send = el("button", { class: "btn primary", type: "submit", text: tr("broadcastSend") });
  const test = el("button", { class: "btn", type: "button", text: tr("broadcastTest") });
  const form = el("form", { class: "stack" }, [
    field(tr("broadcastFrom"), source),
    el("h4", { text: tr("broadcastHebrew") }),
    field(tr("broadcastHeading"), he.title),
    field(tr("broadcastText"), he.body),
    el("h4", { text: tr("broadcastEnglish") }),
    field(tr("broadcastHeading"), en.title),
    field(tr("broadcastText"), en.body),
    el("p", { class: "muted", text: tr("broadcastTestHint") }),
    el("div", { class: "row" }, [test, send]),
  ]);
  const message = () => ({
    source_id: source.value,
    he: { title: he.title.value.trim(), body: he.body.value.trim() },
    en: { title: en.title.value.trim(), body: en.body.value.trim() },
  });
  const busy = async (run) => {
    send.disabled = test.disabled = true;
    try {
      await run();
    } catch (err) {
      host.toast(serverError(err.data, "adminActionError"));
    } finally {
      send.disabled = test.disabled = false;
    }
  };
  // To this admin alone (their own phone or browser, with notifications on): the
  // whole thing, pop-up and counts, before anyone else sees it.
  test.addEventListener("click", () => form.reportValidity() && busy(async () => {
    const reach = await host.communicator("/api/admin/broadcasts", { method: "POST", body: { ...message(), test: true, dry_run: true } });
    if (!reach.recipients) return host.toast(tr("broadcastTestNobody"));
    await host.communicator("/api/admin/broadcasts", { method: "POST", body: { ...message(), test: true } });
    host.toast(tr("broadcastTestSent"));
    await load();
  }));
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    busy(async () => {
      const reach = await host.communicator("/api/admin/broadcasts", { method: "POST", body: { ...message(), dry_run: true } });
      if (!reach.recipients) return host.toast(tr("broadcastNobody"));
      if (!(await host.ask(tr("broadcastConfirm", { recipients: count(reach.recipients), devices: count(reach.devices) }), { ok: tr("broadcastSend"), danger: true }))) return;
      const done = await host.communicator("/api/admin/broadcasts", { method: "POST", body: message() });
      host.toast(tr("broadcastSent", { recipients: count(done.recipients) }));
      await load();
    });
  });
  return el("div", { class: "stack" }, [
    el("section", { class: "card stack tr-usage" }, [
      el("h3", { text: tr("broadcastTitle") }),
      el("p", { class: "muted", text: tr("broadcastHint") }),
      form,
    ]),
    el("section", { class: "card stack tr-usage" }, [
      el("h3", { text: tr("broadcastSentList") }),
      sent.length ? el("div", { class: "stack tr-usage-card" }, [rateLegend(), ...sent.map((b) => broadcastSummary(b, true))]) : el("p", { class: "muted", text: tr("broadcastNone") }),
    ]),
  ]);
}

const rateLegend = () => host.el("div", { class: "tr-legend" }, [
  host.el("span", {}, [host.el("i", { class: "box s1" }), document.createTextNode(tr("broadcastReceived"))]),
  host.el("span", {}, [host.el("i", { class: "box s2" }), document.createTextNode(tr("broadcastRead"))]),
  host.el("span", {}, [host.el("i", { class: "box s3" }), document.createTextNode(tr("broadcastClicked"))]),
]);

// One message: its title (a link to its own page, from the list), when and by whom,
// its text with links live, and received, read and clicked as shares of its recipients.
function broadcastSummary(b, linked) {
  const { el } = host;
  const bar = (value, k, name) => el("div", { class: "tr-bar-row wide" }, [
    el("div", { class: "tr-bar-track" }, [el("div", { class: `tr-bar s${k}`, style: `width:${b.recipients ? Math.max((100 * value) / b.recipients, value ? 1 : 0) : 0}%`, title: `${name}: ${count(value)}` })]),
    el("span", { class: "num", text: `${count(value)} · ${percent(value, b.recipients)}` }),
  ]);
  const title = linked ? el("a", { href: `#admin/messages/${encodeURIComponent(b.id)}`, dir: "auto", text: b.he.title }) : el("b", { dir: "auto", text: b.he.title });
  return el("div", { class: "tr-kind" }, [
    el("div", { class: "row spread" }, [
      el("span", { class: "row" }, [title, b.test ? el("span", { class: "tag", text: tr("broadcastTestTag") }) : null]),
      el("span", { class: "muted", text: tr("broadcastRecipients", { n: count(b.recipients) }) }),
    ]),
    el("div", { class: "sub muted", dir: "auto", text: [when(Date.parse(b.created_at) / 1000), b.created_by].join(" · ") }),
    el("p", { class: "tr-broadcast-text", dir: "auto" }, withLinks(b.he.body)),
    bar(b.received, 1, tr("broadcastReceived")),
    bar(b.read, 2, tr("broadcastRead")),
    bar(b.clicked ?? 0, 3, tr("broadcastClicked")),
  ]);
}

// One message's own page: the summary, and how many had received, read and clicked it
// by each day since it was sent. Past 13 months only its totals are left.
function broadcastHistory(b) {
  const { el } = host;
  let received = 0, read = 0, clicked = 0;
  const days = (b.days ?? []).map((d) => ({
    day: d.day,
    received: (received += d.received),
    read: (read += d.read),
    clicked: (clicked += d.clicked),
  }));
  return el("section", { class: "card stack tr-usage" }, [
    el("a", { class: "btn quiet small tr-back", href: "#admin/messages" }, [host.icon("back"), el("span", { text: tr("broadcastAll") })]),
    rateLegend(),
    broadcastSummary(b, false),
    days.length > 1
      ? lineChart(tr("broadcastOverTime"), days, [
          { key: "received", name: tr("broadcastReceived") },
          { key: "read", name: tr("broadcastRead") },
          { key: "clicked", name: tr("broadcastClicked") },
        ])
      : el("p", { class: "muted", text: days.length ? tr("broadcastFirstDay") : tr("broadcastTotalsOnly") }),
    b.he.body !== b.en.body || b.he.title !== b.en.title
      ? el("div", { class: "stack" }, [
          el("h4", { text: tr("broadcastEnglish") }),
          el("b", { dir: "ltr", text: b.en.title }),
          el("p", { class: "tr-broadcast-text", dir: "ltr" }, withLinks(b.en.body)),
        ])
      : null,
  ]);
}

// ------------------------------------------------------------------ quotas

const hoursText = (q) => tr("adminQuotaLine", { left: q.remaining_hours.toFixed(2), cap: q.cap_hours.toFixed(2) });

function quotas({ caps }) {
  const { el } = host;
  const email = el("input", { class: "tr-input grow", type: "email", required: true, placeholder: tr("adminEmail"), dir: "ltr" });
  const find = el("form", { class: "row" }, [email, el("button", { class: "btn primary small", type: "submit", text: tr("adminLookUp") })]);
  find.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      capSheet(await host.server(`/admin/quota/${encodeURIComponent(email.value.trim())}`));
    } catch (err) {
      host.toast(serverError(err.data, "adminActionError"));
    }
  });
  return el("section", { class: "card stack" }, [
    el("h3", { text: tr("adminQuotas") }),
    el("p", { class: "muted", text: tr("adminQuotasHint") }),
    find,
    caps.length
      ? el("div", { class: "list" }, caps.map((q) => el("div", { class: "list-row" }, [
        el("div", { class: "grow" }, [
          el("div", { dir: "ltr", text: q.email }),
          el("div", { class: "sub", text: hoursText(q) }),
          el("div", { class: "sub", dir: "auto", text: [q.note, q.set_by, day(q.set_at)].filter(Boolean).join(" · ") }),
        ]),
        el("button", { class: "btn small", type: "button", text: tr("adminChange"), onclick: () => capSheet(q) }),
      ])))
      : el("p", { class: "muted", text: tr("adminNoCaps") }),
  ]);
}

// One person's cap: theirs (hours a week, and why), or everyone's again. Raising it
// gives them the difference at once.
function capSheet(q) {
  const { el } = host;
  const amount = el("input", { class: "tr-input", type: "number", step: "0.5", min: "0.5", max: "10000", required: true, dir: "ltr", value: q.custom ? String(q.cap_hours) : "" });
  const note = el("input", { class: "tr-input", type: "text", maxlength: "300", placeholder: tr("adminCapNote") });
  const setCap = (hours) => {
    host.sheet.close();
    act(() => host.server(`/admin/quota/${encodeURIComponent(q.email)}`, { method: "POST", body: { hours, note: note.value } }), "adminCapSaved");
  };
  const form = el("form", { class: "stack" }, [
    el("p", { dir: "ltr", text: q.email }),
    el("p", { class: "muted", text: hoursText(q) }),
    el("label", { class: "tr-field" }, [el("span", { class: "muted", text: tr("adminCapHours") }), amount]),
    el("label", { class: "tr-field" }, [el("span", { class: "muted", text: tr("adminCapWhy") }), note]),
    el("div", { class: "row end" }, [
      q.custom ? el("button", { class: "btn quiet", type: "button", text: tr("adminCapReset"), onclick: () => setCap(null) }) : null,
      el("button", { class: "btn primary", type: "submit", text: tr("save") }),
    ]),
  ]);
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    setCap(Number(amount.value));
  });
  host.sheet.open(tr("adminCapTitle"), form);
  amount.focus();
}

// ------------------------------------------------------------------ files

function sharedFiles({ files, exportConfigured }) {
  const { el, icon } = host;
  const ticked = new Set();
  const state = (f) => {
    if (f.failed) return el("span", { class: "tag danger", text: tr("statusFailed") });
    if (!f.ready) return el("span", { class: "tag", text: tr("sharedWaiting") });
    if (!f.link_enabled) return el("span", { class: "tag danger", text: tr("adminLinkOff") });
    return null;
  };
  const exported = (f) => f.export_error ? tr("adminExportFailed", { error: f.export_error })
    : f.exported_at ? tr("adminExportedAt", { version: f.exported_version ?? 0, when: when(f.exported_at) }) : "";
  const rows = files.map((f) => {
    const tick = el("input", { type: "checkbox", disabled: !f.ready, "aria-label": f.source_filename, onchange: () => (tick.checked ? ticked.add(f.code) : ticked.delete(f.code)) });
    return el("div", { class: "list-row tr-admin-file" }, [
      tick,
      el("div", { class: "grow" }, [
        el("div", { class: "row" }, [el("strong", { dir: "auto", text: f.source_filename }), state(f)]),
        el("div", { class: "sub", dir: "auto", text: [f.uploader_email, tr(`adminOrigin_${f.origin}`), day(f.created_at), clock(f.duration_seconds)].join(" · ") }),
        el("div", { class: "sub", text: f.version ? tr("adminLastSaved", { version: f.version, who: f.saved_by, when: when(f.saved_at) }) : tr("adminNotSaved") }),
        exported(f) ? el("div", { class: "sub", text: exported(f) }) : null,
      ]),
      f.ready ? el("button", { class: "icon-btn", type: "button", "aria-label": tr("sharedCopyLink"), title: tr("sharedCopyLink"), onclick: () => copyLink(f.code) }, [icon("copy")]) : null,
      el("button", { class: "btn small", type: "button", text: tr(f.link_enabled ? "adminTurnOff" : "adminTurnOn"), onclick: () =>
        act(() => host.server(`/admin/shared/${f.id}/link`, { method: "POST", body: { enabled: !f.link_enabled } }), f.link_enabled ? "adminLinkTurnedOff" : "adminLinkTurnedOn") }),
      el("button", { class: "btn quiet small", type: "button", text: tr("adminNewLink"), onclick: async () => {
        if (await host.ask(tr("adminNewLinkConfirm"), { ok: tr("adminNewLink"), danger: true })) {
          act(() => host.server(`/admin/shared/${f.id}/link`, { method: "POST", body: { newCode: true } }), "adminNewLinkMade");
        }
      } }),
    ]);
  });
  const pasted = el("textarea", { class: "tr-input", rows: 3, dir: "ltr", placeholder: tr("adminExportPaste") });
  const exportThese = async (payload) => {
    try {
      const answer = await host.server("/admin/export", { method: "POST", body: payload });
      host.toast(tr("adminExportStarted", { count: answer.total }));
      setTimeout(load, 5000);
    } catch (err) {
      host.toast(serverError(err.data, "adminActionError"));
    }
  };
  return el("section", { class: "card stack" }, [
    el("h3", { text: tr("adminFiles", { count: files.length }) }),
    files.length ? el("div", { class: "list" }, rows) : el("p", { class: "muted", text: tr("adminNoFiles") }),
    el("h3", { text: tr("adminExport") }),
    exportConfigured
      ? el("div", { class: "stack" }, [
        el("p", { class: "muted", text: tr("adminExportHint") }),
        pasted,
        el("div", { class: "row" }, [
          el("button", { class: "btn small", type: "button", text: tr("adminExportPasted"), onclick: () => {
            const codes = pasted.value.split(/[\s,]+/).filter(Boolean);
            if (codes.length) exportThese({ codes });
          } }),
          el("button", { class: "btn small", type: "button", text: tr("adminExportTicked"), onclick: () => ticked.size && exportThese({ codes: [...ticked] }) }),
          el("button", { class: "btn quiet small", type: "button", text: tr("adminExportAll"), onclick: () => exportThese({ all: true }) }),
        ]),
      ])
      : el("p", { class: "muted", text: tr("adminExportOff") }),
  ]);
}
