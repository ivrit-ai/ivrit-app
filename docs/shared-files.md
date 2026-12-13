# Shared files

ivrit.ai runs transcription correction campaigns with volunteers. The campaign
itself (who works on which file, due dates, review) is managed outside the app,
in a Google Sheet. The app does what a sheet cannot:

1. **Anyone signed in shares a recording with ivrit.ai**: a contribution to its
   dataset, kept in ivrit.ai's own storage, not in anyone's Drive. Either while
   uploading it, or afterwards, a transcript they already have (in Drive or on
   their device), as it is.
2. Each shared file has a **link** (`app.ivrit.ai/s/<code>`). Anyone signed in
   who opens it corrects the transcript in the usual transcript screen; every save
   is a new **version**, and nothing is ever overwritten.
3. Admins raise someone's **weekly quota cap** when a campaign needs it, and
   **export** shared files to external storage for the dataset.

No cutting audio into pieces, no file status, no assignment, no locking, no
notifications: those stay in the sheet.

## Status (2026-12-04)

Built on the `shared-files` branch: server (`server/shared_files.py`, migration
0009), web app (`web/transcription/shared.js`, `admin.js`, the reader's sources),
the Android app-link change (needs a Play release), and the hub's app partition
and set-cap endpoint (ivrit-ai/eliezer#7, not deployed; eliezer-status mirrors
eliezer's `status_site/`, so the change lands there too). Tested with
`server/tests/test_shared_files.py` (the real server, Postgres, an S3 server),
`server/tests/test_shared_hub.py` (through the real hub with that branch, fake
edges) and `server/tests/test_shared_merge.py`. The consent texts (`licenseText`,
`sharedRights` in `strings.js`) are drafts for ivrit.ai to approve.

The first design (an uploader role with a balance of hours, and a hub lane of its
own on the edges' idle time) was simplified after review into decisions 9-11.

## Decisions

1. **Shared files are their own module, not a storage backend.** Drive's
   `FileStorageBackend` is per user and per folder (a TOC, a readable Doc, a search
   index); a shared file has none of these. `shared_files.py` keeps its own small
   S3 layer and is called from a handful of explicit branches in the upload and
   job path (`job_desc.shared_id`).
2. **Storage is the app's xhost bucket** (`S3_*`, injected by xhost into every
   environment, versioning always on), laid out as
   `shared/<id>/audio.opus`, `shared/<id>/results.json.gz` (the format of Drive's
   results file) and `shared/<id>/versions/<uuid>.json.gz`. Without `S3_*` shared
   files are off, not broken.
3. **The bucket stays private; the server serves the audio.** xhost's S3 endpoint
   is on its private network, and outside access is a switch only a person can
   turn on, with presigned URLs, ranges and CORS undocumented. RunPod and the edges
   fetch by the existing signed `/download/<job_id>` link; the transcript screen
   plays `/shared/<code>/audio?t=<HMAC, 1 hour>`, which streams ranges from S3 in
   1 MB chunks. Turning a link off stops playback at once.
4. **A shared job survives a restart.** Its audio is in the bucket before the job
   is queued; `transcribe_job` brings it back to a temporary file when the
   server's copy is gone (a deploy), so `/download` and local transcription work
   as for any job. `run_granted` does not fail it as "media lost", and
   `rebuild_job_desc` needs no Drive grant for it (only to read the user's own
   RunPod key, if the job is on it).
5. **The database row of an uploaded file exists only once its job is queued.**
   Length and storage are checked first; a refusal at any step deletes the
   uploaded audio, so no file is ever stuck as "transcribing". (A crash between
   the upload and the insert can leave an audio object with no row: a few MB,
   harmless.)
6. **Every save is a write-once object; the primary key orders them.** The object
   is written under a uuid first, then `INSERT ... ON CONFLICT DO NOTHING` claims
   the next version number. No transactions and no locks, the same on Postgres and
   SQLite. A save that loses the race merges again (up to three tries).
7. **Saves merge sentence by sentence.** A save carries the version it started
   from (`base`). The server compares each entry of the overlay (a sentence's
   text, a speaker's name, a sentence's speaker) in base, latest and mine: an entry
   only one side changed takes that side's value. Only both sides changing the
   same entry differently is a conflict (409, listing theirs and mine), settled by
   re-sending with `resolve: "mine" | "theirs"`. A local draft remembers its base,
   so yesterday's draft merges with everything saved since. There is no "discard
   mine and open the latest".
8. **Saved edits are checked as the editor writes them.** Sentence indexes below
   the transcript's length; speakers `SPEAKER_NN` up to 99 (the editor offers one
   new speaker beyond those present); names up to 100 characters, at most 100;
   text up to 10,000 characters; the body up to 2 MB. One save per person per file
   every 3 seconds, 120 an hour.
9. **Sharing is open to everyone signed in.** There is no uploader role: a share
   is a contribution with the rights to it confirmed (`rights_confirmed_at`,
   `rights_text_version`), and the same limits as any file bound it.
10. **A shared upload is transcribed as any file is.** Registered at the hub under
    its owner (`e:<email>`), in the usual lanes, charged to their weekly quota and
    refunded if it fails; it counts toward their batch limit, and runs on their
    own RunPod key if they have one. Only where the transcript goes differs: to
    the bucket, listed in "Shared by me", not in My files.
11. **Admins raise one person's weekly cap** (`POST /admin/quota/<email>`). The cap
    is the bucket's own (the hub's `custom_cap`, or `quota_buckets.max_seconds`
    without a hub); raising it gives the difference at once, lowering it takes
    away what is above it, and the refill rate stays everyone's. `quota_caps`
    keeps the list, with who set each and why.
12. **Share replaces Donate.** Donate wrote an archive to the server's local disk,
    which xhost does not keep. Sharing a transcript one has copies its audio,
    transcript and edits so far (as version 1) to the bucket, nothing transcribed
    again and no quota spent: from Drive by `POST /appdata/share` (the entry then
    keeps `shared_code`), from the device by `POST /shared/device` (what moving it
    to Drive would send, signed in by the app's session). The user's own copy
    stays theirs.
13. **Staging can share the production hub.** `HUB_APP` names an app server's
    jobs at the hub, which grants each server only its own; production sets
    nothing. Set it on staging only once the hub has the change, or staging would
    take production's jobs.
14. **Files are at most 3 hours** (`SHARED_MAX_HOURS`). The transcript screen
    renders every sentence as its own element, which is slow on mid-range phones
    for much longer files. Raise it after the editor's upgrade.
15. **The link is 96 random bits**, `/s/<code>` with a 16-character code checked
    by pattern before any database read; 30 links that lead nowhere in an hour
    stop that person (429). Admins can turn a link off (410, "no longer active")
    and replace a leaked one with a new code (the old one: 404).
16. **The license is accepted as a file opens, once per license version**
    (`consents`), so a volunteer never learns of it after an hour's work; saves
    enforce it too.
17. **The service worker keeps none of it.** `/shared/` and `/admin/` are never
    cached, and `/s/` is fetched from the network (the cached app page only
    offline), so a link turned off never opens from a copy on a volunteer's phone.
18. **Exports stream files, never an archive in memory**, to a bucket set by
    `EXPORT_S3_*`, under `<prefix><id>/`: `<id>.opus`, `<id>.json.gz`,
    `<id>.edits.json.gz` (latest), `<id>.desc.json` (Donate's fields plus the
    rights and the editors), `<id>.versions.json`. People appear only as
    pseudonyms (`pseudonyms`, kept in the app's database). An export always
    writes the file's present state; the admin page shows "exported vN" and what
    changed since. It runs in the background; a deploy that interrupts it leaves
    the rest unmarked, and running it again finishes.
19. **A deleted account stays in the history under its pseudonym**: its versions
    and files are rewritten to it, its consents and cap deleted. Takedowns of a
    whole file are a manual operation for now.
20. **Restoring an earlier version waits.** Every version is kept; restoring will
    be "save version N as the new latest", through the same save.
21. **The link opens in the apps.** iOS already claims every path
    (`apple-app-site-association`). Android claims only `/`, and now `/s/` too:
    until that release is installed, Android opens links in the browser, where
    they work.

## Flows

- **Sharing a transcript one has:** its screen → Share → the rights confirmed →
  its link, to copy. Afterwards the screen offers "Copy link" instead. This is
  the only way in: nothing in Settings, and the upload sheet no longer offers a
  switch (2026-12-13), so a file is shared only once its transcript is there to
  see. The server still takes `shared` uploads (`/upload`, `/upload/precheck`);
  the app no longer sends them.
- **Volunteer corrects:** the link → sign in if needed → the license, once → the
  transcript and its audio → edit → save (merged with others' if they saved
  meanwhile; asked only about the same sentences).
- **Admin raises a cap:** Transcribe → the admin button (`#admin`) → look up the
  address → hours a week and why (or back to everyone's).
- **Admin turns a link off, or replaces it:** the admin page, per file.
- **Admin exports:** paste links or codes from the sheet, tick files, or all.

## API

| Route | What |
|---|---|
| `GET /shared/whoami` | `{email, enabled, admin, maxHours, licenseAccepted, licenseVersion}` |
| `POST /upload` with `shared=true`, `rights_confirmed=true` | As any upload; its stream adds `{"type":"shared","code"}` |
| `POST /appdata/share` | `{results_id, rights_confirmed}` (a Drive transcript) → `{code}`; 409 if shared already |
| `POST /shared/device` | multipart `meta`, `results`, `audio`, `edits` (a device transcript) → `{code}` |
| `GET /shared/mine` | The user's shared files |
| `GET /shared/<code>` | The file: `ready`, `version`, `audioUrl`, `licenseAccepted`; 404, 410 |
| `GET|HEAD /shared/<code>/audio?t=` | The audio, with ranges |
| `GET /shared/<code>/results`, `/edits` | The transcript (gzip), the latest edits with their version |
| `POST /shared/<code>/versions` | `{base, edits, speakerNames, speakerSwaps, resolve?}` → 201 merged, 200 unchanged, 409 conflicts |
| `POST /consents/dataset-license` | `{version}` |
| `GET /admin/quota`, `GET /admin/quota/<email>` | Caps admins set; one person's numbers |
| `POST /admin/quota/<email>` | `{hours, note}`, or `{hours: null}` for everyone's cap |
| `GET /admin/shared`, `POST /admin/shared/<id>/link` | Every file; `{enabled}` or `{newCode: true}` |
| `POST /admin/export` | `{codes: [...]}` or `{all: true}` → 202 |
| `GET /s/<code>` | The app's page |

## Configuration

`ADMIN_EMAILS` (comma-separated), `SHARED_MAX_HOURS` (default 3), `S3_*` (xhost),
`EXPORT_S3_ENDPOINT`, `EXPORT_S3_BUCKET`, `EXPORT_S3_PREFIX`,
`EXPORT_S3_ACCESS_KEY_ID`, `EXPORT_S3_SECRET_ACCESS_KEY` (a secret),
`EXPORT_S3_REGION`, and on staging only, `HUB_APP`.
