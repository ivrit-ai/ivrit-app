// The admins' page (#admin) (server/shared_files.py): weekly quota caps raised for
// someone (a person looked up, their cap set or put back to everyone's); every shared
// file, with its link, where it came from, its state and who saved it last; turning a
// link off or on, replacing a leaked one; and exporting files to the export bucket -
// those ticked, those pasted from the campaign's sheet (links, codes or ids), or all. Admins are named by the server's ADMIN_EMAILS.

import { serverError, tr } from "./strings.js";
import { copyLink } from "./shared.js";
import { clock } from "./transcript.js";

let host = null;
let body = null;

const day = (seconds) => (seconds ? new Date(seconds * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" }) : "");
const when = (seconds) => (seconds ? new Date(seconds * 1000).toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "");

export function open(hostApi, showScreen, back) {
  host = hostApi;
  const { el, icon } = host;
  body = el("div", { class: "stack" }, [el("p", { class: "muted", text: tr("loadingFile") })]);
  showScreen(el("div", { class: "tr-reader tr-admin", id: "tr-reader" }, [
    el("button", { class: "btn quiet small tr-back", type: "button", onclick: back }, [icon("back"), el("span", { text: tr("back") })]),
    el("h2", { class: "title", text: tr("adminTitle") }),
    body,
  ]));
  load();
}

async function load() {
  const { el } = host;
  try {
    const [caps, files] = await Promise.all([host.server("/admin/quota"), host.server("/admin/shared")]);
    body.replaceChildren(quotas(caps), sharedFiles(files));
  } catch (err) {
    body.replaceChildren(el("p", { class: "muted", text: serverError(err.data, "adminLoadError") }));
  }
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
