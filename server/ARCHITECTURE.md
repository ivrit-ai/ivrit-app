# Architecture

ivrit.ai is a Hebrew-focused audio transcription service built as a non-profit project. It supports multiple languages (Hebrew, Yiddish, English, French, Spanish, German, Chinese) with special optimization for Hebrew via custom Whisper models.

## Tech Stack

### Backend
- **Framework:** FastAPI (async Python)
- **Server:** Uvicorn (ASGI)
- **Speech Recognition:** Custom Whisper models via the `ivrit` package, with CTranslate2 (cloud) and GGML/whisper-cpp (local) backends
- **Speaker Diarization:** PyTorch-based pipeline for identifying speakers
- **Audio Processing:** ffmpeg for transcoding, julius for audio analysis
- **Storage:** Google Drive (cloud mode) or local filesystem (local mode)
- **Authentication:** Google OAuth 2.0 with a Fernet-encrypted, 30-day sliding session cookie (cloud and dev); none in local mode (fixed local user)
- **Compute:** RunPod serverless GPU endpoints (cloud mode) or local GPU
- **Analytics:** PostHog for event tracking
- **Models:** Hosted on Hugging Face, downloaded via huggingface-hub

### Frontend
- Vanilla JavaScript single-page application, server-rendered with Jinja2
- Responsive app shell (sticky header, bottom tab bar on phones) with a web app manifest
- CSS variables for dark/light theming
- Lucide icons (SVG)
- Libraries: html-docx-js (DOCX export), Chart.js (statistics), diff (text diffing), TipTap 2 (transcript editor; ES modules from esm.sh)
- Full internationalization (i18n) support

## Features

### Transcription
- Multi-language audio transcription with language-specific Whisper models
- Automatic speaker diarization (who said what)
- Timestamped segments
- Files up to 20 hours, 3GB
- Chunked uploads (50MB per chunk)
- Real-time progress tracking with queue position and ETA

### Result Management
- Save, rename, delete transcriptions
- Transcript editing (text, speaker names, speaker reassignment) stored as a per-transcript overlay; see Transcript Editing
- Per-transcript statistics with Chart.js visualizations
- Export formats: plain text, timestamped text, VTT, SRT, DOCX, JSON, speaker-separated text

### Completion Notifications (Web Push)
- Jobs outlive the tab that started them, so completion is pushed rather than polled
- Opt-in is offered when a job is submitted, never on page load
- Notification text is rendered by the service worker, in the language the subscription
  was registered with, and names the file
- Entirely optional: with the VAPID keys unset the feature is invisible and inert
- See [Web Push](#web-push) for the mechanics

### Sharing Files In
- Installed, the app is a share target for audio and video: a file shared from any other app
  arrives in the picker as if it had been chosen there
- Not available on iOS, which does not implement Web Share Target
- See [Web Share Target](#web-share-target) for the mechanics

### User Quota System
- Token-bucket rate limiting with configurable weekly minute credits (default 420 min/week)
- Daily credit replenishment
- Three job queues: short (<=20 min), long (>20 min), private (custom RunPod credentials)
- Users can bring their own RunPod API key to bypass shared quotas. The key is pasted once in settings, stored Fernet-encrypted in the user's Google Drive app folder (`runpod_key.enc`), loaded into the encrypted session cookie at login and re-read at each daily renewal, and never returned to the browser (only a last-4 hint). See [RunPod Key Storage](#runpod-key-storage).
- Quota is debited before transcription and refunded if the job never delivers a transcript
- See [Failed Jobs](#failed-jobs) for what a user sees when a job dies

### Shared Files
- Anyone signed in shares a recording with ivrit.ai (a dataset contribution, with a link for volunteers to correct it): kept in the app's bucket (`S3_*`), not the user's Drive (`shared_files.py`)
- Shared when uploading (transcribed as any file, in the same queue, charged to the same weekly quota), or afterwards from a transcript in Drive or on the device, as it is (`POST /appdata/share`, `POST /shared/device`; this replaced Donate)
- Admins (`ADMIN_EMAILS`) raise one person's weekly quota cap (the hub's bucket, or `quota_buckets` without a hub), turn links off or replace them, and export
- Each file opens by a link (`/s/<code>`) for anyone signed in; every save is a new version, merged with others' entry by entry
- Admins turn links off, replace them, and export files to another bucket (`EXPORT_S3_*`)
- Decisions in `docs/shared-files.md` (repo root)

### App Usage (Android)
- The Android app reports its opens (a start, or a return after 30 minutes away) and its notifications shown and tapped (which kind, never the content) to `POST /usage`, under a random install id, with its session when signed in (`usage.py`). Builds before the native counting (`"usage"` not in its features) have their opens counted by the page instead (`countOpens` in `web/app.js`); the native side adopts the page's install id so an upgraded install stays one
- Kept here as the record (`usage_events`, dated in Israel's time); each event is also mirrored to PostHog under the account's pseudonym or the install id, never the email, so PostHog can be left without losing anything
- After 13 months (`RETENTION_DAYS`) a day's events become totals with no one in them (`usage_daily`, rolled up by the history prune); a deleted account's events go with it, including what its installs recorded signed out
- Admins (`ADMIN_EMAILS`) see it at `GET /admin/usage`, drawn on the admin page (`web/transcription/admin.js`)

### Deployment Modes
- **Cloud:** Google OAuth + Google Drive storage + RunPod GPU compute
- **Local/On-Premise:** Local filesystem storage + local GPU inference, no OAuth required
- **macOS Installer:** Native .app bundle for Apple Silicon (arm64), installed via shell script
- **PyInstaller Bundles:** Standalone executables for Windows/macOS

## Project Structure

```
app.py                    Main FastAPI application (routes, job queue, quota logic)
run.py                    Uvicorn launcher with CLI argument parsing
config.json               Language and model configuration

db.py                     SQLite/Postgres access layer (quota, stats, push subscriptions)
alembic/                  Database migrations

gdrive_auth.py            Google OAuth token management
gdrive_file_utils.py      Google Drive storage backend
runpod_key_store.py       Fernet-encrypted storage of users' RunPod keys on their Drive
session_cookie.py         Encrypted client-side session cookie and OAuth state cookie
local_file_utils.py       Local filesystem storage backend
file_utils.py             Abstract storage interface

templates/
  index.html              Main single-page app UI
  login.html              Google OAuth login page
  close_window.html       OAuth callback handler
  server-down.html        Error/maintenance page

static/
  i18n.js                 Internationalization string tables
  sw.js                   Service worker (push notifications, share target; served from /sw.js)
  theme.css               Colour tokens shared by index.html and login.html
  manifest.webmanifest    Web app manifest (PWA)
  favicon.png             App icon
  badge.png               Notification badge: the app glyph as an alpha-only
                          silhouette, because Android masks the badge to its
                          alpha channel

installers/osx/
  install-osx.sh          macOS installer script
  launch.sh               App launcher

build_bundle.py           PyInstaller bundling script
```

## API Surface

| Category | Key Endpoints |
|----------|--------------|
| Transcription | `POST /upload`, `POST /upload/precheck`, `POST /upload/youtube`, `GET /download/{job_id}` |
| Audio | `GET /appdata/audio/{id}`, `GET /appdata/audio/stream/{id}` |
| Data | `GET /appdata/toc`, `GET /appdata/results/{id}`, `GET`/`POST /appdata/edits/{id}` |
| Management | `POST /appdata/rename`, `POST /appdata/delete`, `POST /appdata/share` (shared files, below) |
| Auth & Account | `GET /login`, `GET /authorize`, `GET /login/authorized`, `POST /logout`, `GET /quota`, `GET /balance` (RunPod balance for the session's stored key) |
| RunPod key | `POST /runpod_key` (verify, store, use for this browser's session), `DELETE /runpod_key`, `GET /runpod_key/status` (with the failure it last refused a job with), `POST /runpod_key/check` (Settings' key check: the saved key, or a typed one) |
| Push | `GET /sw.js` (unauthenticated), `GET /push/config`, `POST /push/subscribe` |
| Share target | `POST /share-target` (unauthenticated fallback; the worker normally answers it) |
| System | `GET /languages`, `POST /client_heartbeat`, `GET /stats` (unauthenticated: aggregates only, transcripts made on phones included as `on_device`; the app site's page is `/nerds/`, web/nerds/) |
| Shared files (`shared_files.py`, app site only) | `GET /shared/whoami`, `GET /shared/mine`, `GET /shared/{code}`, `GET|HEAD /shared/{code}/audio` (signed link, ranges), `GET /shared/{code}/results`, `GET /shared/{code}/edits`, `POST /shared/{code}/versions`, `POST /consents/dataset-license`; `POST /shared/device` (a device transcript, multipart); admins: `GET /admin/quota`, `GET`/`POST /admin/quota/{email}` (a weekly cap, `{hours}` or `null`), `GET /admin/shared`, `POST /admin/shared/{id}/link`, `POST /admin/export`; a shared upload is `POST /upload` with `shared=true`, `rights_confirmed=true` |
| On-device benchmark (`bench.py`, app site only, unauthenticated) | `POST /bench/results` (a phone's run of ivrit-ai/turbo-benchmark: stored in `bench_results`, its transcript scored here against `bench/benchmark-he.txt`), `GET /bench/results/{id}`, `GET /bench/top` (each phone's fastest run); pages at `/bench/` (web/bench/) and the app's Lab page |

## Job Queue

Three queue types with configurable parallelism:
- **Short** (<=20 min): max 1 parallel, 20 queued
- **Long** (>20 min): max 1 parallel, 20 queued
- **Private** (custom RunPod): max 1000 parallel, 5000 queued

Jobs go through: upload -> pre-transcoding (ffmpeg to OPUS) -> queue -> RunPod/local inference -> results.

**Hub mode** (`HUB_URL` and `APP_SERVER_TOKEN` set; `hub.py`): Eliezer's hub schedules the jobs
instead of these queues. Each transcoded file is registered there; the hub grants a credit; the
server runs the job (on RunPod, or as an edge task when the credit is from the "edges" pool),
renews the credit with `/credits/progress` and returns it with `/credits/done`. A credit whose
server dies lapses after the hub's lease (5 min) and is granted again with the backend's job id,
so a restarted server reattaches (`hub.attach_runpod`, `hub.transcribe_on_edge(attach=True)`)
rather than starting over.

On the stop signal (a deploy: SIGTERM, then uvicorn's lifespan shutdown) `hand_back_credits()`
spares the new instance that wait. It cancels every job still waiting on its backend, granted
but not started included, as a distinct outcome (`hub.stopping`): no refund, no Failed entry, no
RunPod cancel (`_ReportingRunPodJob.cancel` declines while stopping), no edge-task cancel, the
bucket copy kept, no `/credits/done`. Once a job has stopped, its credit is released
(`/credits/release`, after a last `/credits/progress` carrying its RunPod job id), so the new
instance is granted it at once and reattaches. A job whose outcome is settled (delivering its
transcript, failing, or returning its credit: `finishing` in its `hub_running` entry, where it
stays until `/credits/done` has returned) is never moved: the handback waits for it, and if it
is still unfinished when the server exits, it is cut off and returns its credit with the outcome
it reached (done once its transcript is delivered, else failed, as any failed job). It can be
delivered twice only if that `/credits/done` never reaches the hub (the hub unreachable, or
the process killed first): then its credit lapses and the job is granted again, as after a
crash. The credit loop's `/credits/wait` is cancelled first; a grant already on its way back
in that answer at that instant is lost and lapses. The whole handback is bounded by
`HUB_HANDBACK_SECONDS`: xhostd kills a public instance 5 s after the signal, and `launch.sh`
has uvicorn wait at most 2 s of those for open requests (`--timeout-graceful-shutdown 2`). A
credit not handed back in time lapses, as after a crash. Files still uploading or transcoding,
not yet registered at the hub, are lost on deploy as before.

## Configuration

### CLI Arguments (`app.py` / `run.py`)

| Flag | Default | Description |
|------|---------|-------------|
| `--host` | `0.0.0.0` | Host to bind to (run.py only) |
| `--port` | `4500` (`4600` in dev) | Server port (run.py only) |
| `--max-minutes-per-week` | `180` (app.py) / `420` (run.py) | Weekly quota credit grant per user |
| `--local` | off | Local mode: use local filesystem + local GPU, no OAuth |
| `--data-dir` | `local_data` | Storage directory (local mode) |
| `--models-dir` | (none) | Directory containing model files (local mode) |
| `--config` | `config.json` | Path to language/model configuration JSON |
| `--dev` | off | Development mode (port 4600, relaxed auth) |
| `--dev-user-email` | `local@example.com` | Override user email in dev mode |
| `--dev-https` | off | Enable HTTPS with self-signed certs in dev mode |
| `--dev-cert-folder` | (none) | Path to folder with cert.pem and key.pem |
| `--staging` | off | Staging mode |
| `--hiatus` | off | Emergency shutdown mode (returns maintenance page) |
| `--verbose` | off | Verbose logging |

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `GOOGLE_CLIENT_ID` | (empty) | Google OAuth client ID |
| `GOOGLE_CLIENT_SECRET` | (empty) | Google OAuth client secret |
| `GOOGLE_REDIRECT_URI` | `https://transcribe.ivrit.ai/login/authorized` | OAuth callback URL |
| `GOOGLE_ACCESS_TOKEN_EXPIRY_SECONDS` | `3600` | Google access token cache lifetime |
| `GOOGLE_DRIVE_FOLDER_NAME` | `transcribe.ivrit.ai` | App folder name in Google Drive |
| `GOOGLE_ANALYTICS_TAG` | (empty) | Google Analytics tag (optional) |
| `RUNPOD_API_KEY` | (required in cloud) | Default RunPod API key |
| `RUNPOD_ENDPOINT_ID` | (required in cloud) | Default RunPod endpoint ID |
| `RUNPOD_TEMPLATE_ID` | (none) | RunPod template ID for auto-creating user endpoints |
| `PLAY_INTEGRITY_PROJECT` | (none) | The Google Cloud project number linked to the Android app in the Play Console (App integrity), which the app asks Play Integrity with for the benchmark (`bench.py`); with the next, results Play vouches for are verified, and only those make the leaderboard |
| `PLAY_INTEGRITY_SERVICE_ACCOUNT` | (none) | That project's service account key (its JSON), which decodes the app's Play Integrity tokens |
| `RUNPOD_KEY_ENCRYPTION_KEY` | (required outside local mode) | Fernet key encrypting users' stored RunPod keys. Startup fails if unset or malformed. Generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Changing it makes every stored key unreadable (users are asked to re-enter theirs) |
| `SESSION_ENCRYPTION_KEY` | (required outside local mode) | Fernet key encrypting the session cookie (email, Google refresh token, RunPod key). Startup fails if unset or malformed. Generate the same way as `RUNPOD_KEY_ENCRYPTION_KEY` but use a distinct value. Changing it signs every user out once; nothing stored is lost. Must be set before deploying code that requires it |
| `BASE_URL` | (required in cloud) | Public base URL of the service |
| `POSTHOG_API_KEY` | (none) | PostHog analytics key (optional, analytics disabled if unset) |
| `TS_HIATUS_MODE` | `0` | Set to `1` to enable hiatus mode via env |
| `TS_USER_EMAIL` | `local@example.com` | User email override (dev/local mode) |
| `VAPID_PUBLIC_KEY` | (none) | Web Push application server key, base64url. Push is off unless all three VAPID vars are set |
| `VAPID_PRIVATE_KEY` | (none) | Web Push signing key, base64url |
| `VAPID_SUBJECT` | (none) | Contact for push services: `mailto:...` or an https URL |
| `TOC_CACHE_MAX_SIZE` | `100` | Max entries in the TOC LRU cache |
| `TOC_VER` | `1.0` | TOC format version |
| `ADMIN_EMAILS` | (empty) | Comma-separated addresses of the app's admins (shared files, quota caps) |
| `SHARED_MAX_HOURS` | `3` | Longest shared file, in hours |
| `S3_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_REGION` | (injected by xhost) | The app's bucket, for shared files; without them shared files are off |
| `EXPORT_S3_ENDPOINT`, `EXPORT_S3_BUCKET`, `EXPORT_S3_PREFIX`, `EXPORT_S3_ACCESS_KEY_ID`, `EXPORT_S3_SECRET_ACCESS_KEY`, `EXPORT_S3_REGION` | (none) | Where admins export shared files; export is off without them |
| `HUB_APP` | (empty) | This app server's name at the hub when several share it (staging); empty for production. Set only once the hub has the app partition |

### `config.json` (Language & Model Configuration)

Defines available languages and their Whisper model variants:

```json
{
  "languages": {
    "<lang_code>": {
      "ct2_model": "<model_name>",       // CTranslate2 model for cloud/server mode
      "ggml_model": "<model_name>",       // GGML model for local mode
      "general_availability": true/false,  // Whether shown to all users
      "enabled": true/false                // Whether the language is active
    }
  },
  "quota_increase_url": "<url>"            // Link shown to users who exhaust quota
}
```

### Hardcoded Constants (`app.py`)

These are compile-time constants in `app.py` that require a code change to tune:

| Constant | Value | Description |
|----------|-------|-------------|
| `MAX_PARALLEL_SHORT_JOBS` | 1 | Concurrent short transcription jobs |
| `MAX_PARALLEL_LONG_JOBS` | 1 | Concurrent long transcription jobs |
| `MAX_PARALLEL_PRIVATE_JOBS` | 1000 | Concurrent private (custom RunPod) jobs |
| `MAX_PARALLEL_TRANSCODES` | 4 | Concurrent ffmpeg transcoding operations |
| `MAX_QUEUED_JOBS` | 20 | Max queued jobs per queue (short/long) |
| `MAX_QUEUED_PRIVATE_JOBS` | 5000 | Max queued private jobs |
| `SHORT_JOB_THRESHOLD` | 20 min (1200s) | Audio duration cutoff between short and long queues |
| `SPEEDUP_FACTOR` | 8 (macOS local) / 15 (cloud) | Real-time-to-transcription speed ratio for ETA |
| `TRANSCODING_SPEEDUP` | 100 | Transcoding speed ratio for ETA |
| `SUBMISSION_DELAY` | 15s | Extra seconds added to ETA estimates |
| `MAX_AUDIO_DURATION_IN_HOURS` | 20 | Maximum audio file length |
| `MAX_FILE_SIZE` | 3 GB | Upload limit (cloud mode; local mode is unlimited) |
| `UPLOAD_CHUNK_SIZE` | 50 MB | Chunked upload size |
| `DRIVE_FILE_ID_CACHE_SIZE` | 1000 | LRU cache size for Google Drive file ID lookups |
| `QUEUE_SAMPLE_BUCKET_SECONDS` | 15 min (900s) | Width of each queue-depth history bucket |
| `QUEUE_SAMPLE_INTERVAL_SECONDS` | 60s | How often queue depths are sampled into the current bucket |
| `QUEUE_SAMPLE_RETENTION_DAYS` | 30 | How long queue-depth samples are kept before pruning |
| `JOB_EVENT_RETENTION_DAYS` | 90 | How long finished-job events are kept before pruning |
| `HISTORY_PRUNE_INTERVAL_SECONDS` | 3600s | How often expired history rows are deleted |
| `HISTORY_QUEUE_BUCKETS` | 96 | Queue-depth buckets served by `/stats` (24h at 15 min) |
| `HISTORY_HOURLY_BUCKETS` | 48 | Hourly job buckets served by `/stats` (48h) |
| `HISTORY_DAILY_BUCKETS` | 30 | Daily job buckets served by `/stats` (30d) |
| `HISTORY_LANGUAGE_DAYS` | 7 | Window for the per-language breakdown on `/stats` |
| `HUB_HANDBACK_SECONDS` | 2s | Hub mode: how long the stop signal's handback of credits may take (`hand_back_credits`) |
| `HISTORY_PRIVATE_VS_FREE_DAYS` | 30 | Recent window for the private (own RunPod key) vs free audio split on `/stats`; the since-launch column counts from the `stats_since` row that migration 0004 writes (2026-07-09 on prod, when its counters started) |

## External Services

- **Google OAuth 2.0** - User authentication (scopes: openid, userinfo, drive.file)
- **Google Drive** - Transcript and TOC storage in an app-specific folder; also users' encrypted RunPod keys (`runpod_key.enc`)
- **RunPod** - Serverless GPU compute. Endpoint management (list/find/create/delete,
  worker updates, template lookup) uses REST API v2 (`api.runpod.io/v2`), which selects GPUs by *pool*
  (`RUNPOD_GPU_POOLS` in `app.py`) rather than by card name, and judges endpoint
  up-to-dateness by comparing the endpoint's resolved image/pools/flashboot against the
  desired config (v2 does not echo template IDs). RunPod cuts max workers on idle endpoints
  (to 0 = paused after 7 days), so an up-to-date endpoint below `RUNPOD_ENDPOINT_WORKERS_CAP`
  has its max raised back (bounded by the account's free concurrency) before each paid upload;
  after un-pausing from 0 the check polls the job gateway with an empty-body `/run` probe
  (409 while paused, 400 once active; never queues a job) for up to
  `RUNPOD_UNPAUSE_TIMEOUT_SECONDS`. The account's balance and limits are v2 too
  (`GET /billing/balance`: `balanceAmount`, `billingMode`, 404 for an organization with no
  billing account of its own; `GET /account/limits`: `serverlessWorkers.limit`, the cap on the
  sum of max workers, and `spendRate {limit, current}`, 403 for organizations, which then get
  `workersMax=2`); nothing calls RunPod's GraphQL API, which it retires in early 2027. Job
  submission goes through the separate `api.runpod.ai/v2/<endpoint>` queue API via the
  `ivrit` package.
- **Hugging Face** - Model hosting and downloading
- **PostHog** - Analytics and event tracking

## Frontend Internals

### Static Asset Versioning
`theme.css` and `i18n.js` are linked with `?v={{ backend_version }}` — the random id
regenerated at each startup and published as a Jinja **global**
(`templates.env.globals["backend_version"]`, set in `lifespan`). It is a global rather
than a per-response context entry because every template linking either asset needs it,
and one that quietly omits it serves a stale copy — which is exactly how
`close_window.html` was missed once already.

This is not cosmetic. The templates are rendered per request and are always current,
but `/static` is a Starlette `StaticFiles` mount, which sends `ETag` and
`Last-Modified` and **no `Cache-Control`**. With no explicit freshness directive a
browser caches heuristically and reuses the stored copy *without revalidating*, so the
`ETag` never gets consulted. A fresh page then asks a stale `i18n.js` for keys it does
not have, and `I18N.t()` falls back to `|| key` — the user sees key names like
`fileSelected` until a hard refresh. Versioning the URL changes the cache key, so a
restart makes a stale copy unreachable.

Only these two are versioned: they are the assets the page reads as code. Images and
`manifest.webmanifest` are deliberately left alone — a stale copy of those is harmless,
and churning the manifest URL disturbs PWA installs. `server-down.html` links neither
and needs nothing; `close_window.html` links `i18n.js` and translates a live key
(`errorDrivePermissionsRequired`), so it is versioned too.

### App Shell
The page is `header.app-header` → `main.app-main` → `footer.app-footer`, all direct
children of a flex-column `body`. `.app-header` is sticky and holds the app bar
(title, quota pill, language/settings/theme buttons) plus the `nav.tabs` tab strip;
`.app-main` holds the four `.tab-content` panels.

- **Never** apply `transform`, `filter`, `backdrop-filter` or `contain` to `body`,
  `.app-header`, `.app-main` or `.app-footer`. Any of them turns the shell into a
  containing block for the `position: fixed` modals, toasts and overlays nested
  inside it, and they all mis-position.
- z-index: `.app-header` is 120 and forms a stacking context, so the mobile tab bar's
  100 and the language dropdown's 200 only order those two against each other — at
  page level both rank as 120. `#viewer-sticky-header` is 90 (below the app header);
  modals and overlays are 1000+ and are siblings of the shell, so they cover it.
- `--app-header-h` is written from a `ResizeObserver` on `.app-header` and is what
  `#viewer-sticky-header` offsets against; the header's height changes when the
  quota pill wraps and when the tab strip moves to the bottom on phones.
- Colour tokens live in `static/theme.css` (`:root` / `[data-theme="dark"]`), linked
  by both `index.html` and `login.html`: `--bg-color`, `--container-bg`,
  `--text-color`, `--border-color`, `--primary-color`, `--secondary-color`,
  `--input-bg`. JS reads several of these by name, so they are a public API —
  repoint them rather than renaming them. `index.html` adds the layout-only
  `--shell-max` (1100px) and `--app-header-h` inline.
- `login.html` is the PWA launch screen for anonymous visitors (`/` 303s to
  `/login`), so it links the same tokens and manifest and restores `data-theme`
  from localStorage before first paint. `server-down.html` is a standalone
  maintenance interstitial and deliberately keeps its own styling.
- Component primitives: `.panel` (card surface) on the transcribe/files/viewer tabs
  and `.icon-btn` (36px round icon button) in the app bar. The stats tab supplies its
  own dark `.nerd` surface and is `dir="ltr"`.
- Inline `style="display: ..."` is load-bearing (JS toggles it); every other
  declaration belongs in a class.
- One breakpoint, 640px: the tab strip becomes a fixed bottom bar, the quota pill
  wraps to its own row, and paddings tighten.

### PWA
`static/manifest.webmanifest` (standalone display, RTL/Hebrew, 512px icon) is linked
from `<head>` alongside `theme-color`, `apple-touch-icon` and `viewport-fit=cover`.
`updateThemeChrome()` rewrites the `theme-color` meta from `--container-bg` on every
theme change. There is a service worker (see [Web Push](#web-push) and
[Web Share Target](#web-share-target)); it caches no page or asset, so the app cannot be
used offline. Chrome installs it anyway.

`#install-btn` is a labelled pill in the header, hidden until the browser proves the app
can be installed: it is revealed when `beforeinstallprompt` fires (whose default banner is
suppressed in its favour), and clicking it calls that saved event. The event cannot be
prompted with twice, so the button hides the moment it is spent — the browser fires a fresh
one on a later visit if the user declined. That keeps the invariant the click handler
depends on: a visible button with no saved event means iOS and nothing else.

Safari fires no event and exposes no install API, so on iOS the button is revealed by
`'standalone' in navigator` — a WebKit-on-iOS-only property, and therefore a capability
probe rather than a user-agent parse — and opens `#install-modal` describing the
Share → "Add to Home Screen" gesture. The line saying installation is the only route to
notifications on iPhone is hidden unless `/push/config` reported push enabled, so a
keyless deployment does not promise what it cannot send. Nothing is offered at all once
`display-mode: standalone` or `navigator.standalone` says the app is already installed.

### Web Push

Transcription jobs keep running after the tab closes, so completion is delivered by push
rather than polling.

**Service worker.** `static/sw.js` is served from the root route `GET /sw.js` so its scope
covers the whole app; the `/static` mount would scope it to `/static/` and it could never
receive the app's pushes. That route is deliberately **unauthenticated** —
`require_google_login` answers 401 without a session, and a non-script response fails
worker registration. The file contains no secrets, and nothing user-specific may ever
be templated into it.

It handles `install` (`skipWaiting`), `activate` (`clients.claim`), `push`,
`notificationclick` and — solely for the share target — `fetch`.

The worker **must never cache a page or an asset**. The app busts its own caches with a
backend version identifier and a caching worker would fight it, so the `fetch` handler is
held to a narrow rule, stated at the top of `sw.js`: respond only to `POST /share-target`,
return without calling `respondWith()` for anything else, and touch no cache other than the
share inbox. Never intercept a `GET`, never call `caches.match`, `cache.add` or
`cache.addAll`.

Registration lives in `serviceWorkerReady`, outside the push module, because the share
target needs the worker in deployments that have no VAPID keys.

**Where the text lives.** All notification copy is a table inside `sw.js`, not in `app.py`
and not in `static/i18n.js` — the latter assigns to `window`, which does not exist in a
worker. The payload therefore carries a `lang`, which is why the subscription row stores
one: the server builds the payload at job completion, when no browser is around to ask.

**`push_subscriptions` table** (Alembic revision `0003`):

| Column | Notes |
|--------|-------|
| `endpoint` | Primary key, so a device re-subscribing upserts instead of duplicating |
| `user_email` | Indexed; scopes both sending and pruning |
| `p256dh`, `auth` | Encryption keys from `PushSubscription.toJSON()` |
| `lang` | UI language at subscribe time; refreshed on load, on language change, and on submit |
| `created_at` | Unix seconds |

**Flow.** `initPushNotifications()` awaits `serviceWorkerReady` and sets `pushReady` only
once `/push/config` reports `enabled`, the browser exposes the API, and a registration
exists. Everything downstream gates on that one flag: a worker now exists wherever service
workers do, so a registration no longer implies push works — an iOS Safari tab has one and
no `Notification` at all. It reads `/push/config` *before* testing `pushSupported()`,
deliberately: that same iOS tab is exactly where the install modal needs to know whether
this deployment sends notifications. `maybeAskForPushPermission()` runs when a job is submitted — never on page load —
and shows the opt-in modal unless the user already answered. Accepting subscribes and
`POST`s to `/push/subscribe`; declining with "don't ask again" writes `never` to the
`push_prompt` localStorage key. Once opted in, `refreshPushSubscription()` re-`POST`s the
current subscription on load, on language change and on submit, which is what actually
keeps rows healthy: it keeps `lang` current,
and if the browser dropped the subscription while the app was closed it re-subscribes
silently (permission is already granted) so the user does not go quietly un-notified. It
also compares the subscription's `applicationServerKey` against the current public key and
tears the subscription down when they differ, which is the only way to recover from a key
rotation — the browser otherwise hands back the same, permanently rejected subscription
forever. The orphaned row is pruned when its endpoint next answers 403 or 410.

There is deliberately no `pushsubscriptionchange` handler: a worker cannot read
localStorage, so it could only guess at `lang`, and support for the event is uneven. The
load-time refresh is the guarantee instead.

`notify_job_finished()` fires from every terminal path of `transcribe_job` — including the
results-upload and TOC-upload failures, where the job is dead from the user's point of view
— and never raises, because a failed notification must not change a job's outcome. Sends
are gathered rather than serialised: the job's queue slot is not released until this
returns, and the queues allow very little concurrency. A 403, 404 or 410 from the push
service deletes the row; anything else is logged and the row kept.

Clicking a notification reuses an open window via `postMessage({type: 'open-results'})`, or
opens `/?results=<id>`; both land in `openResultsById()`.

### Failed Jobs

A job in flight has no durable record: `/appdata/toc` synthesises its "Queued" / "Being
processed" entry from the in-memory queues, and only success ever writes to the user's TOC.
So a failure used to erase the job — the synthetic entry disappeared with the queue entry
and nothing replaced it — while the quota debited up front stayed spent.

`handle_failed_job()` closes both gaps. It runs from `transcribe_job`'s cleanup path rather
than from the exception handlers, because failure arrives by four routes: the `TimeoutError`
and `Exception` handlers, the early `return` when the results upload fails, and the handler
around the TOC update. A `transcript_delivered` flag set at the single success point is what
distinguishes them. Like `notify_job_finished()`, it never raises.

It refunds `consumed_seconds` — zero for jobs on the user's own RunPod credentials, which
never touch the quota — re-reading the bucket via `get_user_quota()` rather than reusing the
one `consume()` was called on, which is minutes stale by then and may have been superseded
by a concurrent job. The refund is capped at `max_seconds`, so one that lands after the
bucket has refilled cannot lift a user above their allowance.

It then appends a durable TOC entry with `status: "Failed"`, `quota_refunded: bool` and
`failure_reason` — an i18n key naming the cause: `errorDriveStorageFull`,
`errorTranscriptSaveFailed` (any other failure to save to Drive), `errorTranscriptionTimeout`,
`errorRunpodEndpointNotFound` (the user's own RunPod key has no endpoint),
`errorRunpodKeyRefused` (RunPod answered the user's own key 401 or 403: `job_failure_reason()`),
`errorTranscriptionFailed` (any other transcription error) or `errorMediaLost` (hub mode).
The two RunPod key causes (`RUNPOD_KEY_FAILURES`) also give the failed file a button to
Settings' RunPod section, and are remembered for the key (see [RunPod Key Storage](#runpod-key-storage)).
Entries written before these keys existed have none, and show the generic `statusError`. The entry carries a real `results_id` purely so it can be dismissed through
`/appdata/delete` like any other; no results file will ever exist under it, which that path
already tolerates. It is written *after* the queue cleanup, so the synthetic entry is gone
before the durable one replaces it. The frontend renders it with a red `.status-failed` dot,
no click-through, a delete button, the translated `failure_reason` in place of the generic
"failed" text, and — only when `quota_refunded` — the `quotaRefunded` reassurance.

Jobs whose completion the server never records at all (the process is killed mid-job; job
state is in-memory only) still produce nothing. That is unchanged. In hub mode a job the stop
signal moves to the next server (see [Job Queue](#job-queue)) has not failed: `transcribe_job`
skips `handle_failed_job` and `note_runpod_key_outcome` for it.

### Full Google Drive

Transcripts are stored in the user's own Drive, so a full Drive meant the GPU ran, the quota
was spent, and the result was discarded with no user-facing signal at all — users retried and
paid again. Drive reports this as a `403` whose `reason` is `storageQuotaExceeded`, which is
indistinguishable from a permission `403` by status alone; `_raise_write_error()` in
`gdrive_file_utils.py` inspects the body and raises `DriveStorageFullError` (a
`GoogleDriveError` subclass) from both `upload_file` and `update_file`.

Two things act on it:

- **Pre-flight.** `validate_upload_request_metadata()` calls
  `file_storage_backend.get_available_storage_bytes()` and rejects with
  `errorDriveStorageFull` / `507` when free space is `<= 0`, before any GPU work is
  dispatched. The probe returns `None` — meaning "unknown", never "full" — when the account
  has no `limit` (unlimited Workspace plans), when the token is missing, or when
  `drive/v3/about` fails; the local backend returns `None` too, so the check is inert outside
  cloud mode. Because a probe that silently stops working would make the pre-flight silent
  dead code, rejections are counted as `gdrive_error_storage_full_precheck` and shown on the
  stats panel next to the write-time `gdrive_error_storage_full` — if the first stays at zero
  while the second climbs, the probe is broken.
- **Detection.** A Drive that fills up between the check and the write is caught by an
  `except DriveStorageFullError` ahead of the generic handler in `transcribe_job`, which sets
  `failure_reason` and counts `gdrive_error_storage_full`. In local mode
  `DriveStorageFullError` is bound to a stand-in class that nothing raises — deliberately not
  to `Exception`, unlike the neighbouring `GoogleDriveError` alias, or it would shadow the
  generic handler and swallow every failure.

  Reaching the user at this point is genuinely hard, and worth being precise about. The
  upload stream is already gone — `upload_event_generator` terminates on
  `transcoding_complete`, which is emitted the moment the job joins the transcription queue,
  minutes before any Drive write — so `emit_upload_error()` from `transcribe_job` is a no-op
  by construction, for this handler and the generic ones alike. And the durable record is
  written to the very Drive that is out of space, so `handle_failed_job()`'s TOC append will
  usually fail the same way. That leaves the push notification as the channel that actually
  survives, with the TOC entry as best-effort: it lands once the user frees space, or on the
  next write that fits.

**Caveats.**
- Rotating the VAPID key pair invalidates every stored subscription: the push service
  answers 403, not 410. Recovery is automatic but not instant — each user is re-subscribed
  by the load-time refresh on their next visit, so jobs finishing before that visit go
  un-notified.
- iOS delivers Web Push only to home-screen-installed PWAs. Feature detection handles this:
  `Notification`/`PushManager` are undefined in a plain Safari tab, so nothing is offered.
- Payloads are encrypted end to end, but the endpoint and the timing of each push are
  visible to Google/Apple, and the filename appears on the device's lock screen.

### Sessions

The session lives entirely in the browser; the server keeps no session state, so restarts and
deploys do not sign anyone out. In hub mode running jobs move to the new instance on deploy
(see [Job Queue](#job-queue)); without the hub they still die, as do files still uploading or
transcoding.

- **Cookie.** `AuthCookies` (`session_cookie.py`) Fernet-encrypts a JSON payload
  `{v, user_email, refresh_token, runpod_token, runpod_key_load_failed}` with
  `SESSION_ENCRYPTION_KEY`. Encrypted, not just signed: it carries the Google refresh token.
  Named `__Host-session` (HttpOnly, Secure, SameSite=Lax, Path=/, host-only, Max-Age 30 days);
  in dev, where there may be no TLS, `session` without Secure. `__Host-` stops sibling
  subdomains from setting or shadowing it. A cookie that is missing, tampered, older than 30
  days (enforced server-side via the Fernet timestamp, not just Max-Age), or of another payload
  version is treated as no session.
- **Renewal.** Sliding, on the document load `GET /` only: once the token is a day old it is
  re-issued, after re-reading the RunPod key from Drive so a key removed or replaced on another
  device reaches this one within a day. If that read fails, renewal is skipped and retried on
  the next load. A session whose Google access was revoked therefore cannot be renewed.
- **OAuth state.** `/authorize` puts a random state in a separate 10-minute `__Host-oauth_state`
  cookie; `/login/authorized` compares and clears it. SameSite=Lax is what lets it arrive on the
  redirect back from Google.
- **Accessors.** Handlers use `get_session`, `get_user_email`, `get_refresh_token`,
  `get_session_runpod_token`; only `/login/authorized`, `POST`/`DELETE /runpod_key`, `/`
  (renewal) and `POST /logout` write or clear the cookie.
- **Modes.** Dev and staging always report `FIXED_USER_EMAIL` (`--dev-user-email` /
  `TS_USER_EMAIL`) and skip `require_google_login`; the cookie supplies only the Drive refresh
  token after OAuth. Local mode has no cookie and no OAuth.
- **Losing a session.** No session → `require_google_login` answers 401 and the page's fetch
  wrapper goes to `/login`. A refresh token Google rejects with `invalid_grant` (user revoked
  access, token expired) raises `GoogleAuthRevokedError`, which the app answers with the same
  401 and clears the cookie; transient Google failures stay 5xx.
- **Trade-offs.** No server-side revocation: a stolen cookie works until 30 idle days pass.
  The levers are revoking the app at Google (Drive calls fail, renewal stops) and rotating
  `SESSION_ENCRYPTION_KEY` (signs everyone out). Logout clears only this browser's cookie; it
  does not revoke at Google, which would cut every device and running job off from Drive.
- **Constants** (`session_cookie.py`): `SESSION_MAX_AGE_SECONDS` 30 days,
  `SESSION_RENEW_AFTER_SECONDS` 1 day, `OAUTH_STATE_MAX_AGE_SECONDS` 600,
  `SESSION_PAYLOAD_VERSION` 1.

### RunPod Key Storage

A user's own RunPod key is held by the server, never by the browser. The page receives only
`runpod_key_status` (`has_key`, the last 4 characters as `hint`, `load_failed`, and, from
`/transcribe/boot`, `/runpod_key/status` and saving or removing the key, `refused`); the settings
input is for entering a new key and always opens empty.

- **Storage.** `RunpodKeyStore` (`runpod_key_store.py`) encrypts the key with
  `RUNPOD_KEY_ENCRYPTION_KEY` (Fernet) and writes it as `runpod_key.enc` in the user's visible
  app Drive folder, next to `toc.json.gz` — no extra OAuth scope. Neither the Drive file nor the
  server alone recovers the key. Local mode has no store (`runpod_key_store is None`) and no
  RunPod keys.
- **Load.** `/login/authorized` decrypts it into the session cookie at login and again at each
  daily renewal (see [Sessions](#sessions)). A Drive failure or undecryptable file (`InvalidToken`, e.g. after rotating the
  encryption key) degrades to "no key" and sets `runpod_key_load_failed`; login always
  completes, and the page toasts `runpodKeyLoadFailed` asking the user to re-enter the key.
- **Save** (`POST /runpod_key`): verify via balance → endpoint check/creation →
  encrypt → Drive write → session cookie. **Remove** (`DELETE /runpod_key`): delete every
  `runpod_key.enc` in the folder (concurrent first saves can leave duplicates) → session
  cookie. In both, the cookie changes only after Drive succeeds, so the session never claims a
  key that Drive disagrees with. Another device picks up a saved, replaced or removed key at its
  next daily renewal. An empty input on Save keeps the current key; removal is the
  dedicated button or "clear settings".
- **Use.** `validate_upload_request_metadata()`, `/balance` and the batch limit read the
  key from the session cookie; no request body carries it. Having a key is what makes a user "paid" (private
  queue, no quota). Jobs already submitted keep the key they were submitted with, even if the
  user removes or replaces it.
- **Refused.** A job on the user's own key failing for one of `RUNPOD_KEY_FAILURES` writes a
  `runpod_key_refusals` row (one per account: the key's SHA-256, never the key, the reason and
  when). `refused` in the key's status is that reason while the session's key hashes the same;
  the upload sheet asks `/runpod_key/status` before sending on a key and, when refused, offers
  the key check, "send anyway" or cancel. The row goes when a job on that key succeeds, when a
  key is saved or removed, and with the account (`delete_user`). The failure's inbox message
  carries the reason under the file name and links to `#settings/runpod`.
- **Check** (`POST /runpod_key/check`, `diagnose_runpod_key()`): reads only, never logs or returns
  the key. In order: the key's characters (no `rpa_` prefix: a warning, older keys still work);
  REST v2 `GET /billing/balance` (401: RunPod does not know the key, the rest skipped; 403: it
  may not read billing, which saving needs) and the balance (a prepaid account at zero starts no
  workers, so jobs sit in the queue); `GET /account/limits` (at the hourly spend cap, no new
  worker starts); listing endpoints; the `autogenerated-endpoint-transcribe-ivrit-ai-*`
  endpoint and its image against `RUNPOD_TEMPLATE_ID`'s; its max workers (0: paused, which the
  next upload's endpoint check undoes); the empty-body `POST /run` probe (400 accepts jobs, 403
  read only or restricted, 409 paused; it never queues a job); `GET /health`. Each line is
  `ok`, `problem`, `warning` or `skipped`, with a `reason` and what it found, worded by the page
  (`runpodCheck_<check>_<reason|state>`). A REST v2 403 names the permission the key lacks
  ("this token does not grant billing:read"): reason `scope` with `scope` and `access`, worded
  as the row and box to tick in the key's Developer API section. A key's two sections are
  separate: Developer API (`api.runpod.io/v2`) sets the endpoint up, Serverless endpoints
  (`api.runpod.ai`, `/run` and `/health`) sends it jobs; RunPod's default key grants neither,
  and a key with the first alone fails every job with 403 (`errorRunpodKeyRefused`). Settings
  shows the steps to make a key with both (open while none is saved), and checks a key right
  after it is saved, or when saving it fails.
- **Missing permission.** The check reads only, so it cannot see a key that may read endpoints
  but not make one (Serverless Write). The endpoint check behind saving a key and each upload
  (`check_runpod_endpoint()`) can: a REST v2 403 naming a permission while reading the template,
  making the endpoint or waking a paused one answers 400 `errorRunpodKeyScope`, the permission in `i18n_vars`
  and as `scope`/`access`, and Settings draws its box instead of running the check. Its other
  failures stay `errorEndpointCheckFailed` (ours or RunPod's: try again later).
- **Legacy cookie migration.** Keys used to live in a `runpod_token` cookie.
  `migrateRunpodCookie()` runs once per page load: no cookie → nothing; server already has a
  key → delete the cookie; otherwise `POST /runpod_key` with it. 2xx → delete the cookie;
  4xx (other than 401) → the key was rejected, delete the cookie and toast
  `runpodKeyMigrationFailed`; 401/5xx/network → keep the cookie and retry next load. An
  endpoint-check failure after the key passed verification is a `502`, so RunPod or config
  trouble is retried rather than discarding a good key. Remove it once legacy cookies have
  expired (they were set for 1 year).

### Web Share Target

Installed, the app appears in the OS share sheet for audio and video, and a file shared
into it lands exactly where the file picker lands.

`share_target` in the manifest declares `POST` / `multipart/form-data` with a `media` field
accepting `audio/*` and `video/*`. Its `action` is the absolute `/share-target`: the
manifest is served from `/static/`, so a relative action would resolve to
`/static/share-target` — in scope, but swallowed by the static mount rather than routed.

The OS POSTs the files to that URL and the worker's `fetch` handler answers. It cannot hand
them to the page directly — the page may not be running — so it writes each file into the
`ivrit-share-inbox` cache under `/__shared__/<timestamp>-<index>`, keyed by arrival so a
batch keeps its order and a second share does not overwrite the first. A `Response` carries
no filename, so it travels in an `X-Share-Filename` header, percent-encoded because header
values are latin-1 and these filenames are usually Hebrew. The worker then redirects to a
bare `/`.

The page calls `drainSharedFiles()` on every load, not off a redirect parameter: an expired
session sends that redirect through `/login` and back, and a parameter would not survive the
round trip. It empties the cache and passes the files to `handleFiles()`, which owns the
size limits, the batch cap and the toasts — a shared file is treated exactly like a picked
one.

`POST /share-target` also exists as a FastAPI route. It is only reached when no worker
intercepted the POST, in which case the file cannot be recovered and the best available
outcome is landing the user in the app rather than on a 405. It is unauthenticated for the
same reason `/sw.js` is.

The Cache API is used rather than the `ivrit-recordings` IndexedDB store: it has the same
API in worker and window, no version or upgrade path to coordinate, and no `onblocked`
state — `openRecordingDb()` *rejects* on `onblocked`, so sharing a file into a second tab
would break recording persistence.

**Caveat.** WebKit does not implement Web Share Target, so this does nothing on iOS. Push
and installation still work there.

### Transcript Editing

The viewer's edit mode edits an overlay; the results file is never modified.

- **Storage:** `{results_id}.edits.json.gz` next to the results file, via `GET`/`POST /appdata/edits/{id}`,
  shaped `{edits: {segmentIndex: text}, speakerNames: {SPEAKER_XX: name}, speakerSwaps: {segmentIndex: SPEAKER_XX}}`.
  `POST` replaces the file and the client always sends the full state, so empty maps are how a full
  revert is saved. Last writer wins; there is no cross-tab or cross-device concurrency control. Drive's
  `find_file_by_name` orders by `modifiedTime desc`, so a duplicate left by a past race resolves to the
  newest copy for both reads and updates.
- **State:** `currentEdits`, `speakerNameMappings`, `speakerSegmentSwaps` hold the open file's overlay
  (`serializeEditState()` is the `POST` body); `getEffectiveTranscriptionData()` applies them.
  `savedEditsLoaded` is true only when `loadEdits()` got a 200 or 404. Any other outcome leaves the maps
  empty and edit mode unavailable, since saving from that state would overwrite edits the user can't see.
- **Session:** while editing, the TipTap document (`tiptapEditor`) is the source of truth;
  `extractEditsFromTipTap()` syncs it into the maps before a save, before speaker rename/swap rebuild
  the editor, and for dirty checks. `editModeSnapshot` is the JSON baseline taken right after the editor
  is built and extracted once (so it is in the editor's normalized form); `hasUnsavedEdits()` compares
  against it.
- **Extraction invariant** (`computeSegmentEdits()`, pure): every character in the document belongs to
  exactly one segment, and a segment missing from the document is recorded as emptied. Text outside an
  owning segment node — typed between segments, pasted segment copies (pasted nodes get index -1 on
  purpose), a repeat of an already-seen index — goes to the preceding segment in its block, else the next
  one; with no segment left at all it goes to segment 0.
- **Leaving:** everything that closes or replaces the open transcript (Back, and `viewSavedFileFromTOC()`,
  which covers the file list, the processing poll and `openResultsById()`) calls `leaveEditSession()`
  first: it confirms unsaved changes, then `exitEditMode(false)` restores the snapshot. Save ends the
  session only after a 2xx; the button is disabled and the spinner shown while it is in flight.
- **Unload and drafts:** `beforeunload` warns on unsaved edits. When the page is hidden
  (`visibilitychange`/`pagehide`), unsaved state goes to `localStorage` under `editDraft:{results_id}`;
  `exitEditMode()` deletes it and opening the file offers to restore it. This exists because a lost
  session (30 idle days, sign-out, or Google access revoked) makes the fetch wrapper redirect to
  `/login` mid-edit. The draft keeps transcript text on the device until it is saved, discarded or declined.
- **No fallback editor:** if TipTap has not loaded, edit mode refuses with a toast. Edit mode disables the
  display toggles but never changes `displaySettings`.
- Transcript and speaker-name text interpolated into viewer HTML goes through `escapeHtml()`; the TipTap
  editor renders through ProseMirror and needs none.

### Key DOM Elements
- `drop-area`, `file-input` — file drag/drop and picker
- `youtube-url-input`, `youtube-paste-btn` — YouTube URL input and paste button
- `transcribe-btn`, `language-select` — transcription controls
- `progress-bar`, `progress-status`, `progress-container` — upload/transcoding progress
- `file-preview`, `file-name` — selected file display
- `transcribe-setup` — wraps everything in the transcribe tab that a live capture replaces;
  new controls in that tab belong **inside** it, or they stay clickable mid-recording
- `recording-interface`, `recorded-audio-preview`, `recovered-recording` — recorder UI, the
  finished take, and the banner offering a recording restored from IndexedDB
- `push-optin-modal`, `push-dont-ask-checkbox` — notification opt-in prompt
- `install-btn`, `install-modal` — the install offer and its iOS-only instructions
- `runpod-token`, `runpod-key-status`, `remove-runpod-key` — settings: new-key input (always
  starts empty), the "saved key ending in …" hint, and the remove button

### Key JS State Variables
- `selectedFiles` — array of File objects pending upload
- `pendingYoutubeUrl` — URL awaiting rights confirmation
- `currentJobId`, `activeTranscription` — active job tracking
- `transcriptionSegments` — current transcription result segments
- `uploadPhase` — `"idle"` | `"upload"` | `"transcoding"` | `"done"`
- `runpodKeyStatus` — `{has_key, hint, load_failed}` rendered into the page; the only thing
  the browser knows about the user's RunPod key. Updated from `POST`/`DELETE /runpod_key` responses

### Key JS Functions
- `handleFiles()` — validates and queues files for upload
- `uploadBatch()` — orchestrates sequential file uploads
- `sendStreamingUpload()` — XHR POST to `/upload` with NDJSON streaming
- `uploadYoutubeUrl(url)` — fetch POST to `/upload/youtube` with NDJSON streaming
- `showProgressUI()` / `hideProgressUI()` — toggle progress bar visibility
- `setProgressStatusText(key, vars)` — update progress status with i18n
- `resetUploadState()` — clear all upload-related UI state; the batch-upload path calls it
  only when nothing is left selected
- `resetUploadProgressOnly()` — hide progress UI but keep `selectedFiles`, so a rejected
  batch is one click away from a retry
- `beginRecording()` / `finishRecording()` — shared recorder entry/exit for all capture modes
- `restoreUnsentRecording()` — startup recovery + retention sweep of the IndexedDB store
- `maybeAskForPushPermission()` — called on job submit; runs alongside the upload, never gates it
- `refreshPushSubscription()` — idempotent re-`POST` of the current subscription on load and
  on language change
- `openResultsById(id)` — opens a transcript from a clicked notification, either route
- `serviceWorkerReady` — the single registration of `/sw.js`, awaited by push; the share
  target needs a worker even where push is unconfigured
- `drainSharedFiles()` — empties the share inbox into `handleFiles()` on every load
- `showError()`, `showToast()` — user notifications
- `switchTab(tabName)` — navigate between tabs (wrapped later in the file to lazy-load
  the stats tab, so always call it by name rather than capturing a reference)
- `updateThemeChrome(theme)` — swaps the sun/moon icon and the `theme-color` meta
- `translateServerError(err)` — convert server error objects to i18n strings
- `checkBalance()` — refresh the balance display: RunPod balance via `GET /balance` (session
  key) when `runpodKeyStatus.has_key`, otherwise the free quota
- `migrateRunpodCookie()` — one-time move of a legacy `runpod_token` cookie to server-side
  storage, awaited at startup before the indicator and balance render

### Browser Recording Store (IndexedDB)

In-browser recordings survive tab crashes and rejected jobs; their lifetime is deliberately
independent of the transcription job's fate.

- Database `ivrit-recordings`, two stores: `recordings` (keyPath `id`, holds
  `{filename, mimeType, startedAt, lastFlushAt, status}`) and `chunks`
  (compound keyPath `[recordingId, seq]`).
- `chunks` is append-only (`recordings` holds one mutable row per session). Flushes are
  serialized on a promise chain; every `RECORDING_FLUSH_MS` (5s) the pending `MediaRecorder`
  blobs are concatenated into one `chunks` record and `audioChunks` is **cleared**, so the
  heap stays flat and the normal stop path reassembles via `assembleRecordingParts()` — the
  same read the crash-recovery path makes through `assembleRecording()`. `audioChunks`
  therefore holds only the tail a failed flush left behind, and stored parts + that tail
  are the whole recording.
- All three capture modes (mic, screen, mic+screen) share `beginRecording()` /
  `finishRecording()`; they differ only in how they acquire the `MediaStream`.
  Everything a capture replaces lives in `#transcribe-setup`, hidden as one unit, so no
  stale control can act on a live recording.
- **Retention:** an entry is deleted when the upload yields a `transcoding_complete` event,
  when a retake supersedes it, when the user removes the file or discards the banner, or
  when it is swept after `RECORDING_RETENTION_MS` (7 days) on page load. Note
  `sendStreamingUpload()` also resolves
  on a *truncated* stream, which deliberately does **not** delete. Every rejection path —
  including a late transcription-queue rejection, which arrives as a stream `error` — leaves
  the recording intact.
- **Recovery:** `restoreUnsentRecording()` runs at startup and offers the newest entry in the
  `#recovered-recording` banner, skipping `status: 'recording'` entries whose `lastFlushAt` is
  newer than `RECORDING_STALE_MS` (15s). That threshold is what keeps one tab from hijacking
  another tab's live recording; a `'complete'` entry has no recorder behind it and is always
  eligible.
- **Degradation:** if IndexedDB is unavailable (private browsing) or a flush hits
  `QuotaExceededError`, `recordingPersistenceFailed` is set, the recorder falls back to
  accumulating in memory, and the user is toasted once. A recording is never aborted because
  persistence failed.

### Upload Pipeline
- **Client:** precheck → XHR POST `/upload` → NDJSON streaming events
- **Server:** `validate_upload_request_metadata()` → create temp file → queue to `transcoding_queue` → `StreamingResponse`
- **Background:** `submit_next_transcoding_task()` → `handle_transcoding()` → `transcode_to_opus()` → `queue_job()` → `transcribe_job()`

### YouTube Upload Pipeline
- **Client:** validate URL → show rights modal → fetch POST `/upload/youtube` → NDJSON streaming events
- **Server:** validate URL + rights → `download_youtube_audio()` (yt-dlp in executor) → queue to `transcoding_queue` → `StreamingResponse`
- **Background:** same transcoding pipeline as file upload

### Streaming Upload Events (NDJSON)
- `transcoding_waiting` — job queued for transcoding
- `transcoding_started` — transcoding in progress
- `transcoding_progress` — transcoding percent update
- `transcoding_complete` — terminal success event
- `queue_position` — position in transcription queue
- `eta` — estimated time to transcription start
- `youtube_download_started` — YouTube download began
- `youtube_download_progress` — YouTube download percent
- `youtube_download_complete` — YouTube download finished
- `error` — terminal error event: `{error, i18n_key, status_code, i18n_vars?}`, an i18n key the
  page puts into words. Never an exception's text: that goes to the log only, and the clients
  show no raw error strings (`serverError`, `translateServerError`)

Events are pushed via `upload_event_streams` dict (job_id → asyncio.Queue), emitted with `emit_upload_event()`, and streamed to client via `upload_event_generator()`.

### Modal/Dialog Patterns
- CSS: `.modal` (hidden) + `.modal.show` (visible), fixed position, z-index 1000, dark backdrop
- HTML: `.modal > .modal-content > .modal-header + .form-group + .modal-buttons`
- Existing modals: `settings-modal`, `speaker-rename-modal`, `youtube-rights-modal`
- Checkbox-gated submit: checkbox change toggles submit button `disabled` state

### i18n Pattern
- HTML: `data-i18n` attribute on elements, `data-i18n-title` for title/aria-label
- JS: `window.I18N.t(key, vars)` for dynamic strings
- String tables in `static/i18n.js` with `he`, `yi`, `en` objects
