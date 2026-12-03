# Shared files

ivrit.ai runs transcription correction campaigns with volunteers. The campaign
itself (who works on which file, due dates, review) is managed outside the app,
in a Google Sheet. The app does what a sheet cannot:

1. **Uploaders**, a role admins grant, upload audio as a *shared file*: kept in
   ivrit.ai's own storage, not in anyone's Drive.
2. Each shared file has a **link** (`app.ivrit.ai/s/<code>`). Anyone signed in
   who opens it corrects the transcript in the usual transcript screen; every save
   is a new **version**, and nothing is ever overwritten.
3. Admins **export** shared files to external storage for the dataset.

No cutting audio into pieces, no file status, no assignment, no locking, no
notifications: those stay in the sheet.

## Status (2026-12-03)

Built on the `shared-files` branch: server (`server/shared_files.py`, migration
0009), web app (`web/transcription/shared.js`, `admin.js`, the reader's sources),
the Android app-link change (needs a Play release), and the hub's background lane
(ivrit-ai/eliezer#7, also on eliezer-status branch `app-background-lane`, not deployed; eliezer-status
mirrors eliezer's `status_site/`, so the change belongs upstream too). Tested with
`server/tests/test_shared_files.py` (65 checks: the real server, Postgres, an S3
server), `server/tests/test_shared_hub.py` (8: through the real hub with that
branch, fake edges and RunPod) and `server/tests/test_shared_merge.py` (27). The consent texts
(`licenseText`, `sharedRights` in `strings.js`) are drafts for ivrit.ai to
approve.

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
   `rebuild_job_desc` needs no Drive grant for it.
5. **The database row exists only once the job is queued.** Length, hours and
   storage are checked first; a refusal at any step refunds the hours and deletes
   the uploaded audio, so no file is ever stuck as "transcribing". (A crash between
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
9. **Uploaders spend a fixed balance of hours.** It starts at 0; admins add hours
   (or take them away, never below 0), each change recorded with who, when and why
   (`shared_hours_grants`). Uploads are charged in one statement
   (`UPDATE ... WHERE seconds_remaining >= ? RETURNING`), so two at once cannot
   spend the same hours; a failed job gives them back. Admins have a balance too.
   Not a leaky bucket: nothing refills on its own.
10. **Shared jobs run in the background, on Eliezer's edges.** They are registered
    with the hub under their own owner (`s:<email>`, so they neither count
    against nor show among the uploader's own files), uncharged, with
    `background: true`. The hub's background lane grants them only from the edges
    pool (the always-on GPUs, already paid for), only when no regular file waits,
    and keeps them up to 7 days: never RunPod, never ahead of anyone's own file.
    A hub without the lane treats them as any file (edges first, RunPod overflow),
    so the app and the hub ship in either order.
11. **Staging can share the production hub.** `HUB_APP` names an app server's
    jobs at the hub, which grants each server only its own; production sets
    nothing. Set it on staging only once the hub has the change, or staging would
    take production's jobs.
12. **Files are at most 3 hours** (`SHARED_MAX_HOURS`). The transcript screen
    renders every sentence as its own element, which is slow on mid-range phones
    for much longer files. Raise it after the editor's upgrade.
13. **The link is 96 random bits**, `/s/<code>` with a 16-character code checked
    by pattern before any database read; 30 links that lead nowhere in an hour
    stop that person (429). Admins can turn a link off (410, "no longer active")
    and replace a leaked one with a new code (the old one: 404).
14. **The license is accepted as a file opens, once per license version**
    (`consents`), so a volunteer never learns of it after an hour's work; saves
    enforce it too. The uploader confirms the right to share each file
    (`rights_confirmed_at`, `rights_text_version`).
15. **The service worker keeps none of it.** `/shared/` and `/admin/` are never
    cached, and `/s/` is fetched from the network (the cached app page only
    offline), so a link turned off never opens from a copy on a volunteer's phone.
16. **Exports stream files, never an archive in memory**, to a bucket set by
    `EXPORT_S3_*`, under `<prefix><id>/` with `donate_data`'s names:
    `<id>.opus`, `<id>.json.gz`, `<id>.edits.json.gz` (latest), `<id>.desc.json`
    (donate_data's fields plus the rights and the editors), `<id>.versions.json`.
    People appear only as pseudonyms (`pseudonyms`, kept in the app's database).
    An export always writes the file's present state; the admin page shows
    "exported vN" and what changed since. It runs in the background; a deploy
    that interrupts it leaves the rest unmarked, and running it again finishes.
17. **A deleted account stays in the history under its pseudonym**: its versions,
    files and grants are rewritten to it, its consents, balance and role deleted.
    Takedowns of a whole file are a manual operation for now.
18. **Restoring an earlier version waits.** Every version is kept; restoring will
    be "save version N as the new latest", through the same save.
19. **The link opens in the apps.** iOS already claims every path
    (`apple-app-site-association`). Android claims only `/`, and now `/s/` too:
    until that release is installed, Android opens links in the browser, where
    they work.

## Flows

- **Admin adds an uploader:** Transcribe → the admin button (`#admin`) → add the
  address → give it hours.
- **Uploader shares a file:** the upload sheet's "Share with ivrit.ai" switch
  (uploaders with My files in Drive), the rights confirmed → upload, transcode,
  audio to the bucket, hours charged, queued at the hub as a background job, the
  row and its code → "Shared by me" lists it, with a copy-link button once ready.
- **Volunteer corrects:** the link → sign in if needed → the license, once → the
  transcript and its audio → edit → save (merged with others' if they saved
  meanwhile; asked only about the same sentences).
- **Admin turns a link off, or replaces it:** the admin page, per file.
- **Admin exports:** paste links or codes from the sheet, tick files, or all.

## API

| Route | What |
|---|---|
| `GET /shared/whoami` | `{email, enabled, admin, uploader, remainingHours, maxHours, licenseAccepted, licenseVersion}` |
| `POST /upload` with `shared=true`, `rights_confirmed=true` | As any upload; its stream adds `{"type":"shared","code"}` |
| `GET /shared/mine` | The uploader's files |
| `GET /shared/<code>` | The file: `ready`, `version`, `audioUrl`, `licenseAccepted`; 404, 410 |
| `GET|HEAD /shared/<code>/audio?t=` | The audio, with ranges |
| `GET /shared/<code>/results`, `/edits` | The transcript (gzip), the latest edits with their version |
| `POST /shared/<code>/versions` | `{base, edits, speakerNames, speakerSwaps, resolve?}` → 201 merged, 200 unchanged, 409 conflicts |
| `POST /consents/dataset-license` | `{version}` |
| `GET, POST /admin/uploaders`, `DELETE /admin/uploaders/<email>` | Uploaders and their hours |
| `POST /admin/uploaders/<email>/hours` | `{hours, note}` |
| `GET /admin/shared`, `POST /admin/shared/<id>/link` | Every file; `{enabled}` or `{newCode: true}` |
| `POST /admin/export` | `{codes: [...]}` or `{all: true}` → 202 |
| `GET /s/<code>` | The app's page |

## Configuration

`ADMIN_EMAILS` (comma-separated), `SHARED_MAX_HOURS` (default 3), `S3_*` (xhost),
`EXPORT_S3_ENDPOINT`, `EXPORT_S3_BUCKET`, `EXPORT_S3_PREFIX`,
`EXPORT_S3_ACCESS_KEY_ID`, `EXPORT_S3_SECRET_ACCESS_KEY` (a secret),
`EXPORT_S3_REGION`, and on staging only, `HUB_APP`.
