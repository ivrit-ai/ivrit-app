from fastapi import (
    FastAPI,
    Request,
    Response,
    HTTPException,
    Depends,
    Form,
    File,
    UploadFile,
    status
)

import aiohttp
from pywebpush import webpush_async, WebPushException
from fastapi.responses import (
    JSONResponse,
    FileResponse,
    RedirectResponse,
    HTMLResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.security import HTTPBearer
import uvicorn
import os
import sys
import math
import time
import json
import uuid
import box
import dotenv
import random
import secrets
import tempfile
import shutil
import asyncio
import queue
import asyncio.subprocess
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin, urlencode
from functools import wraps
from typing import Dict, List, Optional, Tuple
from contextlib import asynccontextmanager
import dataclasses
from pathlib import Path

import glob
import traceback
import copy
import hashlib
import gzip

import posthog
import ffmpeg
import imageio_ffmpeg
import base64
import subprocess
import argparse
import re
import ivrit
import json as _json
from cachetools import LRUCache
import yt_dlp
from cryptography.fernet import InvalidToken

dotenv.load_dotenv()

# PyInstaller support: detect if running from a bundle
def get_base_path():
    """Get the base path for the application, handling PyInstaller bundles."""
    if getattr(sys, 'frozen', False):
        # Running in a PyInstaller bundle
        return Path(sys._MEIPASS)
    else:
        # Running as a normal Python script
        return Path(__file__).parent.absolute()

BASE_PATH = get_base_path()

# Import file storage backends (will be conditionally imported after args parsing)
from local_file_utils import LocalFileStorageBackend
from file_utils import GOOGLE_DOC, FileStorageBackend
import readable_doc
import search_index
import hub
import media_store
import app_site
import bench
import compare
import shared_files
import usage

# Parse CLI arguments for configuration
parser = argparse.ArgumentParser(description='Transcription service with rate limiting')
parser.add_argument('--max-minutes-per-week', type=int, default=180, help='Maximum credit grant in minutes per week (default: 420)')
parser.add_argument('--staging', action='store_true', help='Enable staging mode')
parser.add_argument('--hiatus', action='store_true', help='Enable hiatus mode')
parser.add_argument('--verbose', action='store_true', help='Enable verbose logging')
parser.add_argument('--debug', action='store_true', help='Enable DEBUG level logging on all components (including the ivrit package)')
parser.add_argument('--dev', action='store_true', help='Enable development mode')
parser.add_argument('--dev-user-email', help='User email for development mode')
parser.add_argument('--dev-https', action='store_true', help='Enable HTTPS in development mode with self-signed certificates')
parser.add_argument('--dev-cert-folder', help='Path to folder containing self-signed certificate files (cert.pem and key.pem)')
parser.add_argument('--local', action='store_true', help='Enable local mode')
parser.add_argument('--data-dir', dest='data_dir', default=None, help='Directory for storing data files (local storage, etc.)')
parser.add_argument('--models-dir', dest='models_dir', default=None, help='Directory containing model files for local mode')
parser.add_argument('--config', dest='config_path', default='config.json', help='Path to configuration JSON defining languages and models (default: config.json)')
parser.add_argument('--max-batch-local', type=int, default=100, help='Max parallel transcription jobs per user in local mode (default: 100)')
parser.add_argument('--max-batch-private', type=int, default=20, help='Max parallel transcription jobs per user with private RunPod key (default: 20)')
args, unknown = parser.parse_known_args()

in_dev = args.staging or args.dev
in_hiatus_mode = args.hiatus or os.environ.get("TS_HIATUS_MODE", "0") == "1"
verbose = args.verbose
in_local_mode = args.local

# xhost mode: a specialization of cloud/RunPod mode for single-container agent
# hosting. No local GPU, durable state in Postgres, operator-owned OAuth.
in_xhost_mode = os.environ.get("TS_XHOST_MODE", "0") == "1"
if in_xhost_mode and in_local_mode:
    raise RuntimeError("xhost mode is incompatible with --local (no local GPU)")
if in_xhost_mode:
    _missing = [
        k for k in (
            "DATABASE_URL", "RUNPOD_API_KEY", "RUNPOD_ENDPOINT_ID",
            "BASE_URL", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
        )
        if not os.environ.get(k)
    ]
    if _missing:
        raise RuntimeError(f"xhost mode requires env vars: {', '.join(_missing)}")

# Web Push. Optional everywhere: without all three keys the browser is never
# asked for notification permission and nothing is ever sent. Rotating the key
# pair invalidates every stored subscription.
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY")
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT")
PUSH_ENABLED = bool(VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY and VAPID_SUBJECT)
PUSH_TTL_SECONDS = 86400
PUSH_TIMEOUT_SECONDS = 10

# "Transcript ready", as a message in the app's inbox on every device the user has
# (browser, Android, iPhone), through Communicator: the app's own source there
# may message an account by its email (sources.addresses_accounts). Off without
# the source's key.
COMMUNICATOR_SOURCE_KEY = os.environ.get("COMMUNICATOR_SOURCE_KEY")

# Rate limiting configuration. CLI arg by default; overridable via env under
# xhost, where there are no CLI args.
_max_minutes_env = os.environ.get("TS_MAX_MINUTES_PER_WEEK")
MAX_MINUTES_PER_WEEK = (
    float('inf') if in_local_mode
    else float(_max_minutes_env) if _max_minutes_env
    else args.max_minutes_per_week
)  # Maximum credit grant per week
REPLENISH_RATE_MINUTES_PER_DAY = MAX_MINUTES_PER_WEEK / 7  # Automatically derive daily replenish rate
MAX_BATCH_LOCAL = args.max_batch_local
MAX_BATCH_PRIVATE = args.max_batch_private
# Free users: how many of their files may wait at once. With the hub, which runs
# each user's files one at a time and fairly, several can wait (recordings made one
# after another); without it, this server's own queues take one.
MAX_BATCH_FREE = int(os.environ.get("TS_MAX_BATCH_FREE", "10"))


def free_batch_limit() -> int:
    return MAX_BATCH_FREE if HUB_MODE else 1

# Under xhost the operator configures only BASE_URL; derive the OAuth redirect
# from it so gdrive_auth (which reads GOOGLE_REDIRECT_URI at import) picks it up.
if in_xhost_mode and not os.environ.get("GOOGLE_REDIRECT_URI"):
    os.environ["GOOGLE_REDIRECT_URI"] = os.environ["BASE_URL"].rstrip("/") + "/login/authorized"

# Import Google Drive backend only if not in local mode (to avoid requiring env vars)
if not in_local_mode:
    from gdrive_file_utils import GoogleDriveStorageBackend

# Initialize file storage backend based on mode
if in_local_mode:
    # Use custom data directory if provided, otherwise use default
    local_data_dir = args.data_dir if args.data_dir else "local_data"
    file_storage_backend: FileStorageBackend = LocalFileStorageBackend(base_dir=local_data_dir)
else:
    file_storage_backend: FileStorageBackend = GoogleDriveStorageBackend()

# Short clips (voice messages, recordings shared into the app) are kept, for users
# who choose to, in a Drive folder of their own, apart from the transcriptions.
CLIPS_FOLDER_NAME = os.environ.get("CLIPS_DRIVE_FOLDER_NAME", "ivrit.ai clips")
if in_local_mode:
    clips_storage_backend = None
else:
    clips_storage_backend = GoogleDriveStorageBackend(folder_name=CLIPS_FOLDER_NAME)

# Users' own RunPod keys are stored encrypted on their Drive; local mode never
# talks to RunPod, so it needs neither the store nor the encryption key.
if in_local_mode:
    runpod_key_store = None
else:
    from runpod_key_store import RunpodKeyStore

    runpod_key_store = RunpodKeyStore(os.environ.get("RUNPOD_KEY_ENCRYPTION_KEY"), file_storage_backend)

# Who the user is. Dev/staging and local report one fixed user; cloud and dev
# carry the signed-in user's session in an encrypted cookie (dev needs it for
# the Drive refresh token), local mode has no sign-in and so no cookie.
from session_cookie import AuthCookies

FIXED_USER_EMAIL = (
    (args.dev_user_email or os.environ.get("TS_USER_EMAIL", "local@example.com"))
    if (in_dev or in_local_mode)
    else None
)
auth_cookies = None if in_local_mode else AuthCookies(os.environ.get("SESSION_ENCRYPTION_KEY"), not in_dev)

# Durable state (quota buckets, stats counters): Postgres under xhost, SQLite
# everywhere else. Schema is applied by Alembic (DB_URL) in the lifespan startup,
# then the async pool (db) is connected.
from db import QUEUE_DEPTH_FIELDS, Database, run_migrations

if in_xhost_mode:
    DB_URL = os.environ["DATABASE_URL"]
    db = Database(backend="postgres", dsn=DB_URL)
else:
    _state_dir = args.data_dir if (in_local_mode and args.data_dir) else "local_data"
    _state_path = os.path.join(_state_dir, "state.db")
    DB_URL = "sqlite:///" + os.path.abspath(_state_path)
    db = Database(backend="sqlite", path=_state_path)

# Load language/model configuration (mandatory, after args are parsed)
CONFIG_PATH = args.config_path
# Handle PyInstaller: resolve relative paths relative to BASE_PATH
if not os.path.isabs(CONFIG_PATH):
    CONFIG_PATH = str(BASE_PATH / CONFIG_PATH)

APP_CONFIG = {}
with open(CONFIG_PATH, "r", encoding="utf-8") as _cfg_f:
    APP_CONFIG = _json.load(_cfg_f)

# Basic validation of configuration
if "languages" not in APP_CONFIG or not isinstance(APP_CONFIG["languages"], dict):
    raise RuntimeError("Invalid configuration: missing 'languages' dictionary")
for lang_key, lang_cfg in APP_CONFIG["languages"].items():
    if not isinstance(lang_cfg, dict):
        raise RuntimeError(f"Invalid configuration for language '{lang_key}': must be an object")
    
    # Require both ct2_model and ggml_model fields
    if "ct2_model" not in lang_cfg or not isinstance(lang_cfg["ct2_model"], str) or not lang_cfg["ct2_model"].strip():
        raise RuntimeError(f"Invalid configuration for language '{lang_key}': missing or invalid 'ct2_model'")
    if "ggml_model" not in lang_cfg or not isinstance(lang_cfg["ggml_model"], str) or not lang_cfg["ggml_model"].strip():
        raise RuntimeError(f"Invalid configuration for language '{lang_key}': missing or invalid 'ggml_model'")
    
    if "general_availability" not in lang_cfg or not isinstance(lang_cfg["general_availability"], bool):
        raise RuntimeError(f"Invalid configuration for language '{lang_key}': missing or invalid 'general_availability' (bool)")
    if "enabled" not in lang_cfg or not isinstance(lang_cfg["enabled"], bool):
        raise RuntimeError(f"Invalid configuration for language '{lang_key}': missing or invalid 'enabled' (bool)")

# Extract quota increase URL from config (mandatory)
if "quota_increase_url" not in APP_CONFIG:
    raise RuntimeError("Invalid configuration: missing 'quota_increase_url' field")
if not isinstance(APP_CONFIG["quota_increase_url"], str) or not APP_CONFIG["quota_increase_url"].strip():
    raise RuntimeError("Invalid configuration: 'quota_increase_url' must be a non-empty string")
QUOTA_INCREASE_URL = APP_CONFIG["quota_increase_url"]

# Configure logging EARLY - before any other imports that might create loggers.
# log_redaction snapshots the environment's secrets at import, so it must come
# after dotenv has loaded.
from log_redaction import RedactingFormatter, redact_handlers

LOG_FORMAT = "[%(asctime)s] [%(name)s] [%(levelname)s] %(message)s"
LOGGER_NAME = "transcribe_service"

# Determine log directory (use data directory in local mode, otherwise script directory)
if args.local and args.data_dir:
    # In local mode with data directory specified, write logs there
    log_dir = Path(args.data_dir)
    # Create log directory if it doesn't exist
    log_dir.mkdir(parents=True, exist_ok=True)
else:
    # Otherwise use script directory
    if getattr(sys, 'frozen', False):
        # Running in PyInstaller bundle - use script directory for logs
        log_dir = Path(sys.executable).parent
    else:
        log_dir = Path(__file__).parent.absolute()

LOG_FILE_PATH = str(log_dir / "app.log.gz")


class GzipRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that writes gzip-compressed data on the fly.

    The active log file and all rotated backups are gzip streams — there is no
    separate compress-after-rotation step. maxBytes is measured against the
    on-disk compressed size (i.e. what `ls -la` shows).

    flush() is a no-op: per-emit flushes would defeat the deflate window and
    hurt compression. Data is written when gzip's internal block buffer fills,
    on rotation, and on handler close (the trailer-writing path).
    """

    def _open(self):
        return gzip.open(self.baseFilename, mode="at", encoding=self.encoding or "utf-8")

    def flush(self):
        pass

    def shouldRollover(self, record):
        if self.stream is None:
            self.stream = self._open()
        if self.maxBytes > 0:
            # Bypass our no-op flush() and push pending bytes through the gzip
            # stream so the on-disk size check reflects real usage.
            try:
                if self.stream is not None:
                    self.stream.flush()
                if os.path.getsize(self.baseFilename) >= self.maxBytes:
                    return True
            except OSError:
                return False
        return False


root_logger = logging.getLogger()
root_log_level = logging.DEBUG if (args.debug or os.environ.get("TS_DEBUG") == "1") else logging.INFO
root_logger.setLevel(root_log_level)
root_logger.handlers.clear()

if in_xhost_mode:
    # The container filesystem is unreachable from outside and wiped on redeploy;
    # stdout is what the platform captures and retains, so log there instead.
    log_handler = logging.StreamHandler(sys.stdout)
else:
    # Log to app.log.gz (no console handler). Writes gzip-compressed on the fly;
    # default cap is 100MB of compressed bytes per file.
    log_handler = GzipRotatingFileHandler(
        filename=LOG_FILE_PATH, maxBytes=100 * 1024 * 1024, backupCount=20, encoding="utf-8"
    )
log_handler.setFormatter(RedactingFormatter(logging.Formatter(LOG_FORMAT)))
root_logger.addHandler(log_handler)

# uvicorn logs through its own handlers, bypassing ours; its access lines carry
# full query strings, which include OAuth codes on the login callback.
for _uvicorn_logger in ("uvicorn", "uvicorn.error", "uvicorn.access"):
    redact_handlers(logging.getLogger(_uvicorn_logger))

# Ensure the ivrit package's loggers propagate into our handler at the requested level.
# ivrit uses logging.getLogger(__name__) in each submodule, so configuring the parent
# 'ivrit' logger covers all of them via propagation.
logging.getLogger("ivrit").setLevel(root_log_level)

# Even in --debug mode, suppress noisy third-party DEBUG output that overwhelms the log
# (each multipart upload emits a "Calling on_part_data" line per chunk; urllib3 dumps
# connection pool internals on every request). Pin these to INFO regardless of root level.
logging.getLogger("urllib3.connectionpool").setLevel(logging.INFO)
logging.getLogger("python_multipart.multipart").setLevel(logging.INFO)

root_logger.info("Logging initialized")

logger = logging.getLogger(LOGGER_NAME)
logger.info(f"Logger configured for transcribe_service (level={logging.getLevelName(root_log_level)})")

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Handle application startup and shutdown"""
    global queue_locks, transcoding_lock, backend_version
    
    # Startup
    # Initialize locks
    queue_locks[SHORT] = asyncio.Lock()
    queue_locks[LONG] = asyncio.Lock()
    queue_locks[PRIVATE] = asyncio.Lock()
    transcoding_lock = asyncio.Lock()

    # Apply schema migrations (sync, via Alembic), then connect the async pool.
    await asyncio.to_thread(run_migrations, DB_URL)
    await db.connect()

    # Generate backend version identifier for cache busting
    backend_version = str(random.randint(100000000, 999999999))
    # A global rather than a per-response context entry: every template that links
    # theme.css or i18n.js needs it, and one that silently omits it serves a stale
    # asset (see ARCHITECTURE.md, Static Asset Versioning).
    templates.env.globals["backend_version"] = backend_version
    log_message(f"Backend version: {backend_version}")

    # Start background event loop
    asyncio.create_task(event_loop())
    if HUB_MODE:
        log_message(f"Hub mode: jobs are scheduled by {hub.HUB_URL}; files waiting are kept "
                    + (f"in the bucket {media_store.BUCKET} too" if media_store.ENABLED else "on this server only"))
        credit_task = asyncio.create_task(credit_loop())
        asyncio.create_task(media_sweep_loop())

    yield

    if HUB_MODE:
        await hand_back_credits(credit_task)
        await hub.client.close()
    await db.close()

# Create FastAPI app
app = FastAPI(title="Transcription Service", version="1.0.0", lifespan=lifespan)

# Mount static files (handle PyInstaller paths)
app.mount("/static", StaticFiles(directory=str(BASE_PATH / "static")), name="static")

# Templates (handle PyInstaller paths)
templates = Jinja2Templates(directory=str(BASE_PATH / "templates"))

# Backend version identifier for cache busting (set on startup)
backend_version = None


def get_session(request: Request) -> Optional[dict]:
    """Return the session carried by the request's cookie, or the one its app session
    token stands for (bearer_session, set by require_google_login); None otherwise
    (always None in local mode)."""
    session = auth_cookies.read_session(request) if auth_cookies else None
    return session or getattr(request.state, "session", None)


async def bearer_session(request: Request) -> Optional[dict]:
    """A session for a request with the app's own session token instead of the
    cookie: the Android app's background uploads (a watched folder), which run for
    months, past the cookie's 30 days. The Drive access and RunPod key are those the
    server keeps for the account; None without them."""
    header = request.headers.get("authorization", "")
    sessions = getattr(app.state, "app_sessions", None)
    if not sessions or not header.startswith("Bearer "):
        return None
    try:
        email = sessions.verify(header[7:])["email"]
    except Exception:
        return None
    refresh_token = await stored_refresh_token(email)
    if not refresh_token:
        return None
    runpod_token, failed = "", False
    try:
        runpod_token = await runpod_key_store.load(refresh_token) or ""
    except Exception as e:
        logger.warning("Could not load %s's RunPod key: %r", email, e)
        failed = True
    return {"user_email": email, "refresh_token": refresh_token, "runpod_token": runpod_token, "runpod_key_load_failed": failed}


def get_user_email(request: Request) -> Optional[str]:
    """Return the signed-in user's email (the fixed user in dev and local mode)."""
    if FIXED_USER_EMAIL:
        return FIXED_USER_EMAIL
    session = get_session(request)
    return session["user_email"] if session else None


def get_refresh_token(request: Request) -> Optional[str]:
    """Return the session's Google refresh token, or None if there is no session."""
    session = get_session(request)
    return session["refresh_token"] if session else None


def get_session_runpod_token(request: Request) -> str:
    """Return the user's own RunPod key held in the session, or "" if none."""
    session = get_session(request)
    return session["runpod_token"] if session else ""


def runpod_key_status(session: Optional[dict]) -> dict:
    """Describe the session's RunPod key for the browser, which never sees the key itself."""
    runpod_token = session["runpod_token"] if session else ""
    return {
        "has_key": bool(runpod_token),
        "hint": runpod_token[-4:],
        "load_failed": bool(session and session["runpod_key_load_failed"]),
    }


# Failures the user's own RunPod key is to blame for: the failed file offers Settings'
# RunPod section, and the next upload on that key is warned of (runpod_key_refusals).
RUNPOD_KEY_FAILURES = ("errorRunpodKeyRefused", "errorRunpodEndpointNotFound")


def runpod_key_hash(runpod_token: str) -> str:
    """Which key a refusal was on, without keeping the key."""
    return hashlib.sha256(runpod_token.encode()).hexdigest()


async def runpod_key_refusal(session: Optional[dict]) -> Optional[str]:
    """The failure (an i18n key) the session's RunPod key last failed a job with, until
    a job on it succeeds or the key is saved again or removed; None if it did not."""
    runpod_token = session["runpod_token"] if session else ""
    if not runpod_token:
        return None
    return await db.get_runpod_refusal(session["user_email"], runpod_key_hash(runpod_token))


async def require_google_login(request: Request):
    """Ensure the current request belongs to a signed-in Google user.

    Guards JSON and streaming endpoints only, so it answers 401 rather than
    redirecting: fetch() follows a redirect transparently and reads the login
    page as a 200, leaving the client unable to tell a lost session from a
    successful call. The page route at "/" does its own redirect instead.
    """
    if in_dev or in_local_mode:
        return

    if get_session(request) is None:
        session = await bearer_session(request)
        if session is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
        request.state.session = session

# Import Google OAuth constants only if not in local mode
# (gdrive_auth will be imported conditionally to avoid requiring env vars in local mode)
if not in_local_mode:
    from gdrive_auth import (
        refresh_google_access_token,
        get_access_token_from_refresh,
        GoogleAPIError,
        GoogleAuthRevokedError,
        GoogleDriveError,
        DriveStorageFullError,
        GOOGLE_CLIENT_ID,
        GOOGLE_CLIENT_SECRET,
        GOOGLE_REDIRECT_URI,
    )
else:
    # Dummy values for local mode (won't be used)
    GOOGLE_CLIENT_ID = None
    GOOGLE_CLIENT_SECRET = None
    GOOGLE_REDIRECT_URI = None
    GoogleDriveError = Exception

    # A distinct class rather than Exception: it is caught ahead of the generic
    # handler in transcribe_job, which would otherwise swallow every failure here.
    class DriveStorageFullError(Exception):
        """Never raised in local mode — local storage has no allowance to exhaust."""

# Required OAuth2 scopes for Google authentication
REQUIRED_OAUTH_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/drive.file"
]

def log_message(message):
    logger.info(f"{message}")

def get_user_identifier(refresh_token: Optional[str], user_email: Optional[str]) -> Optional[str]:
    """Get user identifier for file storage backend.

    In local mode: uses user_email
    In Google Drive mode: uses refresh_token
    """
    return user_email if in_local_mode else refresh_token


async def download_toc(refresh_token: Optional[str], user_email: Optional[str], folder: Optional[str] = None) -> dict:
    """Download a folder's TOC file (gzipped; the top folder's when folder is None),
    using cache if available."""
    user_identifier = get_user_identifier(refresh_token, user_email)
    cache_key = get_toc_cache_key(refresh_token) if not in_local_mode else user_email
    if cache_key and folder:
        cache_key = f"{cache_key}:{folder}"
    
    # Try to get from cache first (currently disabled)
    if TOC_CACHE_ENABLED and cache_key:
        cached_toc = toc_cache.get(cache_key)
        if cached_toc is not None:
            return copy.deepcopy(cached_toc)
    
    # Not in cache, download from storage
    file_id = await file_storage_backend.find_file_by_name("toc.json.gz", user_identifier, folder=folder)
    
    if not file_id:
        toc_data = {"entries": []}
    else:
        # Download raw bytes and decompress
        file_bytes = await file_storage_backend.download_file_bytes(file_id, user_identifier)
        if not file_bytes:
            toc_data = {"entries": []}
        else:
            file_bytes = gzip.decompress(file_bytes)
            toc_data = json.loads(file_bytes)
    
    # Store in cache
    if TOC_CACHE_ENABLED and cache_key:
        toc_cache[cache_key] = copy.deepcopy(toc_data)
    
    return toc_data

async def upload_toc(refresh_token: Optional[str], toc_data: dict, user_email: Optional[str], folder: Optional[str] = None) -> bool:
    """Upload a folder's TOC file (gzipped), updating existing one atomically or creating new one."""
    user_identifier = get_user_identifier(refresh_token, user_email)
    
    # Find existing toc.json.gz
    existing_id = await file_storage_backend.find_file_by_name("toc.json.gz", user_identifier, folder=folder)
    
    # Prepare data: compress JSON
    json_data = json.dumps(toc_data).encode('utf-8')
    file_data = gzip.compress(json_data)
    mime_type = "application/gzip"
    
    success = False
    if existing_id:
        # Update existing file atomically
        success = await file_storage_backend.update_file(existing_id, file_data, mime_type, user_identifier, user_email)
    else:
        # Create new file (gzipped)
        success = await file_storage_backend.upload_file("toc.json.gz", file_data, mime_type, user_identifier, user_email, folder=folder)
    
    # Invalidate cache if upload was successful
    if success:
        cache_key = get_toc_cache_key(refresh_token) if not in_local_mode else user_email
        if cache_key and folder:
            cache_key = f"{cache_key}:{folder}"
        if TOC_CACHE_ENABLED and cache_key:
            toc_cache.pop(cache_key, None)
    
    return success

def get_toc_lock(user_email: str, folder: Optional[str] = None) -> asyncio.Lock:
    """Get or create a lock for a user's TOC updates in one folder (the top folder's
    keeps its old key)."""
    key = f"{user_email}:folder:{folder}" if folder else user_email
    if key not in toc_locks:
        toc_locks[key] = asyncio.Lock()
    return toc_locks[key]

# PostHog configuration
ph = None
if "POSTHOG_API_KEY" in os.environ:
    ph = posthog.Posthog(project_api_key=os.environ["POSTHOG_API_KEY"], host="https://us.i.posthog.com")

def capture_event(distinct_id, event, props=None):
    global ph
    if not ph:
        return
    props = {} if not props else props
    # Which site, while both run on the same PostHog project.
    props["source"] = "app.ivrit.ai" if APP_SITE else "transcribe.ivrit.ai"
    ph.capture(distinct_id=distinct_id, event=event, properties=props)

# Queue type constants
SHORT = "short"
LONG = "long"
PRIVATE = "private"

MAX_PARALLEL_SHORT_JOBS = 1
MAX_PARALLEL_LONG_JOBS = 1
MAX_PARALLEL_PRIVATE_JOBS = 1 if in_local_mode else 1000
MAX_PARALLEL_JOBS_PER_USER = 1
MAX_PARALLEL_TRANSCODES = 4
MAX_QUEUED_JOBS = 20
MAX_TRANSCODING_QUEUED_JOBS = 400
MAX_QUEUED_PRIVATE_JOBS = 5000

# Per-pass ffmpeg wall-clock ceiling: max(floor, factor * known_duration).
# Both the transcode and the duration probe use this; if either runs longer,
# we kill ffmpeg and fail the job.
TRANSCODE_TIMEOUT_FLOOR_SECONDS = 60.0
TRANSCODE_TIMEOUT_FACTOR = 0.5


def transcode_timeout(duration_hint):
    return max(TRANSCODE_TIMEOUT_FLOOR_SECONDS, TRANSCODE_TIMEOUT_FACTOR * (duration_hint or 0.0))
SHORT_JOB_THRESHOLD = 20 * 60

# Set speedup factor based on mode and platform
if in_local_mode and sys.platform == "darwin":
    SPEEDUP_FACTOR = 8  # macOS local mode
else:
    SPEEDUP_FACTOR = 15  # Remote/cloud mode or non-macOS

log_message(f"Using SPEEDUP_FACTOR={SPEEDUP_FACTOR} (local_mode={in_local_mode}, platform={sys.platform})")

TRANSCODING_SPEEDUP = 100  # Transcoding speedup factor for ETA calculation
SUBMISSION_DELAY = 15  # Additional delay in seconds added to ETA calculations
MAX_AUDIO_DURATION_IN_HOURS = 20
EXECUTION_TIMEOUT_MS = int(MAX_AUDIO_DURATION_IN_HOURS * 3600 * 1000 / SPEEDUP_FACTOR)

# GPU selection for autogenerated (paid-tier) endpoints, in RunPod REST v2 terms:
# a pool is priced as one unit and workers land on whichever member card has
# capacity. Chosen for availability over speed — waiting for a free worker costs
# the user far more than a slower GPU does, and every member card fits the model
# with room to spare. AMPERE_24 includes the RTX PRO 6000 MIG 1g.24gb slices,
# where RunPod is directing new 24GB supply.
RUNPOD_GPU_POOLS = ["ADA_24", "AMPERE_24", "AMPERE_48", "AMPERE_16"]
RUNPOD_V2_URL = "https://api.runpod.io/v2"
# Job submission (queue) API, separate from the REST management API above
RUNPOD_JOBS_URL = "https://api.runpod.ai/v2"
# Cap on max workers for autogenerated endpoints (bounded further by the account's free concurrency).
# Going with 5 (previously had 3 here) as sometimes workers are unavailable, causing long wait times.
# This somewhat improves time-to-start.
RUNPOD_ENDPOINT_WORKERS_CAP = 5
# RunPod pauses idle endpoints by cutting max workers to 0. After raising it again, RunPod's job
# gateway lags the REST raise (measured 19-31 s on 2026-10-06) and rejects jobs with
# 409 ENDPOINT_PAUSED until then, so we poll for readiness up to this long.
RUNPOD_UNPAUSE_TIMEOUT_SECONDS = 120
RUNPOD_UNPAUSE_POLL_SECONDS = 2

MAX_FILE_SIZE = 3 * 1024 * 1024 * 1024  # 3GB
UPLOAD_CHUNK_SIZE = 50 * 1024 * 1024  # 50MB chunks

# Dictionary to store temporary file paths
temp_files = {}

# Transcoding queue and running jobs
transcoding_queue = queue.Queue(maxsize=MAX_TRANSCODING_QUEUED_JOBS)
transcoding_running_jobs = {}

# Transcoding queue lock
transcoding_lock = None

# Programmatic queue management
queues = {
    SHORT: queue.Queue(maxsize=MAX_QUEUED_JOBS),
    LONG: queue.Queue(maxsize=MAX_QUEUED_JOBS),
    PRIVATE: queue.Queue(maxsize=MAX_QUEUED_PRIVATE_JOBS)
}

# Programmatic running jobs management
running_jobs = {
    SHORT: {},
    LONG: {},
    PRIVATE: {}
}

# Maximum parallel jobs per queue type
max_parallel_jobs = {
    SHORT: MAX_PARALLEL_SHORT_JOBS,
    LONG: MAX_PARALLEL_LONG_JOBS,
    PRIVATE: MAX_PARALLEL_PRIVATE_JOBS
}

# Keep track of job results
job_results = {}

# Transcription progress tracking (job_id -> {percent, description})
transcription_progress = {}

# Hub mode (hub.py): Eliezer's hub decides when each job runs, shared with its own
# voice messages; this server keeps the files, sends each when granted a credit, and
# saves the result to Drive. hub_jobs: jobs registered from this process (job_id ->
# job_desc); hub_running: those it holds credits for (job_id -> {handle, pool, backend,
# cancelled, finishing, task}). Both are rebuilt from the hub after a restart.
HUB_MODE = hub.ENABLED and not in_local_mode
# The ivrit.ai app's own site (app_site.py: web/, its config and sign-in sessions),
# when this server runs from the app's repo. Its pages take "/"; /transcribe, where
# transcribe.ivrit.ai's page was, leads to the app's Transcribe view.
APP_SITE = app_site.available() and not in_local_mode
HUB_MAX_RUNNING = int(os.environ.get("HUB_MAX_RUNNING", "50"))
HUB_HEARTBEAT_SECONDS = 30
# How long the stop signal's handback may take (hand_back_credits): xhostd kills a public
# instance 5 s after the signal, and uvicorn first waits up to 2 s of those for open
# requests (--timeout-graceful-shutdown, launch.sh).
HUB_HANDBACK_SECONDS = 2
hub_jobs = {}
hub_running = {}

# Upload streaming subscribers per job_id
upload_event_streams = {}


async def emit_upload_event(job_id: str, event_type: str, payload: Optional[dict] = None):
    """Push an event to any streaming client waiting on job_id."""
    queue = upload_event_streams.get(job_id)
    if not queue:
        return

    event = {"type": event_type, "job_id": job_id}
    if payload:
        event.update(payload)
    await queue.put(event)


async def emit_upload_error(
    job_id: str,
    error_key: str,
    *,
    status_code: int = 400,
    i18n_vars: Optional[dict] = None,
):
    """Send a terminal error event to the streaming client: an i18n key (and its
    variables), never the exception behind it, which goes to the log only."""
    payload = {
        "error": error_key,
        "i18n_key": error_key,
        "status_code": status_code,
    }
    if i18n_vars:
        payload["i18n_vars"] = i18n_vars
    await emit_upload_event(job_id, "error", payload)


async def upload_event_generator(job_id: str):
    """Async generator that streams events for a specific upload job."""
    queue = upload_event_streams.get(job_id)
    if queue is None:
        return

    try:
        while True:
            event = await queue.get()
            yield (json.dumps(event) + "\n").encode("utf-8")
            if event.get("type") in {"error", "transcoding_complete"}:
                break
    finally:
        upload_event_streams.pop(job_id, None)

# Per-queue locks for thread-safe operations
queue_locks = {
    SHORT: None,
    LONG: None,
    PRIVATE: None
}

# Statistics counters live in durable storage: db.incr_stat(key, amount) to bump,
# db.get_stats() to read the whole set. Keys are flat strings (see increment
# sites), e.g. "jobs_transcribed_short", "gdrive_error_toc_upload".
# stats_app_start_time is process uptime, not a durable counter — keep it local.
stats_app_start_time = time.time()

# Queue depth history: sampled often, but stored as the peak within each bucket so a
# burst between two samples is still visible on the graph.
QUEUE_SAMPLE_BUCKET_SECONDS = 15 * 60
QUEUE_SAMPLE_INTERVAL_SECONDS = 60
QUEUE_SAMPLE_RETENTION_DAYS = 30
# Deliberately outlives the 30-day graph window: raw events are small and are the
# only way to answer questions the dashboard does not already ask.
JOB_EVENT_RETENTION_DAYS = 90
HISTORY_PRUNE_INTERVAL_SECONDS = 3600
# Windows the /stats history graphs cover.
HISTORY_QUEUE_BUCKETS = 96  # 24h of 15-minute buckets
HISTORY_HOURLY_BUCKETS = 48  # 48h of hourly buckets
HISTORY_DAILY_BUCKETS = 30  # 30 days of daily buckets
HISTORY_LANGUAGE_DAYS = 7
HISTORY_PRIVATE_VS_FREE_DAYS = 30
last_queue_sample_time = 0.0
last_history_prune_time = 0.0

# Google Drive error kinds; each maps to a stats key "gdrive_error_<kind>".
GDRIVE_ERROR_KINDS = (
    "toc_upload", "toc_download", "audio_upload", "audio_download", "rename", "delete",
    # storage_full is caught mid-job; storage_full_precheck is refused before dispatch.
    # Both are counted so a pre-flight that stops firing is visible rather than silent.
    "storage_full", "storage_full_precheck",
)

# Heartbeat tracking for local mode auto-shutdown
HEARTBEAT_INTERVAL_SECONDS = 60  # Client sends heartbeat every 60 seconds
HEARTBEAT_MISSED_THRESHOLD = 3  # Number of consecutive missed heartbeats before shutdown
missed_heartbeat_count = 0  # Counter for consecutive missed heartbeats
heartbeat_received_this_period = False  # Flag to track if heartbeat received in current period
last_heartbeat_check_time = None  # Last time we checked for heartbeat

# Dictionary to keep track of user's active jobs
user_jobs = {}

# Per-user locks for TOC updates
toc_locks = {}

# The My files folder each job's transcript is headed for, when not the top folder.
job_folders: Dict[str, str] = {}
# Where a job's file came from, when the client says (search's "source" filter).
UPLOAD_ORIGINS = {"upload", "record", "share", "watch"}
job_origins: Dict[str, str] = {}
# A client's own id for an upload, so a retry never makes a second job.
UPLOAD_ID = re.compile(r"^[A-Za-z0-9_.:-]{8,100}$")
UPLOAD_ID_TTL_SECONDS = 24 * 3600
recent_uploads: Dict[Tuple[str, str], Tuple[str, float]] = {}
job_upload_ids: Dict[str, str] = {}
# Uploads shared with ivrit.ai (shared_files.py), until queued: when the user
# confirmed their right to share the audio.
job_shared: Dict[str, int] = {}


async def earlier_upload(user_email: str, upload_id: str) -> Optional[str]:
    """The job an upload id already made, here or (after a restart) at the hub."""
    now = time.time()
    for key in [k for k, (_, at) in recent_uploads.items() if now - at > UPLOAD_ID_TTL_SECONDS]:
        recent_uploads.pop(key, None)
    known = recent_uploads.get((user_email, upload_id))
    if known:
        return known[0]
    if HUB_MODE:
        try:
            for j in await hub.client.jobs(owner=hub.owner_of(user_email)):
                if (j.get("spec") or {}).get("upload_id") == upload_id:
                    return j["job_id"]
        except Exception as e:
            logger.warning("Could not ask the hub about upload %s: %r", upload_id, e)
    return None

# LRU cache for persistent TOC data (keyed by refresh_token hash)
TOC_CACHE_MAX_SIZE = int(os.environ.get("TOC_CACHE_MAX_SIZE", "100"))
toc_cache = LRUCache(maxsize=TOC_CACHE_MAX_SIZE)
TOC_CACHE_ENABLED = False

# LRU cache for Drive file IDs to avoid repeated lookups during streaming
# Key: (refresh_token_hash_prefix, filename) -> file_id
DRIVE_FILE_ID_CACHE_SIZE = 1000
drive_file_id_cache = LRUCache(maxsize=DRIVE_FILE_ID_CACHE_SIZE)

def get_toc_cache_key(refresh_token: Optional[str]) -> Optional[str]:
    """Generate cache key from refresh_token."""
    if not refresh_token:
        return None
    return hashlib.sha256(refresh_token.encode()).hexdigest()


def get_drive_file_id_cache_key(refresh_token: str, filename: str) -> str:
    """Generate cache key for drive file ID lookup."""
    token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()[:16]
    return f"{token_hash}:{filename}"


async def find_drive_file_by_name_cached(
    refresh_token: Optional[str], filename: str, user_email: Optional[str], folder: Optional[str] = None
) -> Optional[str]:
    """Find file by name with caching to reduce API calls."""
    user_identifier = get_user_identifier(refresh_token, user_email)
    cache_key = get_drive_file_id_cache_key(refresh_token, filename) if not in_local_mode else f"{user_identifier}:{filename}"
    if folder:
        cache_key = f"{cache_key}:{folder}"
    
    # Try cache first
    cached_file_id = drive_file_id_cache.get(cache_key)
    if cached_file_id is not None:
        return cached_file_id
    
    # Cache miss - do the lookup
    file_id = await file_storage_backend.find_file_by_name(filename, user_identifier, folder=folder)
    
    # Cache the result if found
    if file_id:
        drive_file_id_cache[cache_key] = file_id
    
    return file_id





# --- folders in My files -----------------------------------------------------
# The user's top folder (the one the old site shares) holds transcripts and the
# folders the app makes, at any depth; each folder is self-contained, with its own
# toc.json.gz and transcript files (docs/folders-and-search.md). Requests name a
# folder by its id; None means the top folder.


class FolderNotFound(Exception):
    """A folder id that is not under the user's top folder, or no longer exists."""


FOLDER_LIST_TTL_SECONDS = 60
folder_lists: Dict[str, Tuple[float, Optional[str], List[dict]]] = {}


def _folder_list_key(user_identifier: Optional[str]) -> str:
    return hashlib.sha256((user_identifier or "").encode()).hexdigest()


async def user_folders(user_identifier: Optional[str], *, fresh: bool = False) -> Tuple[Optional[str], List[dict]]:
    """The user's top folder id and every folder under it: [{id, name, parent}].
    Kept for a minute; folder changes made here drop it at once."""
    key = _folder_list_key(user_identifier)
    cached = folder_lists.get(key)
    if cached and not fresh and time.time() - cached[0] < FOLDER_LIST_TTL_SECONDS:
        return cached[1], cached[2]
    top = await file_storage_backend.ensure_folder(user_identifier)
    folders = await file_storage_backend.list_folders(user_identifier)
    folder_lists[key] = (time.time(), top, folders)
    return top, folders


def forget_folders(user_identifier: Optional[str]) -> None:
    folder_lists.pop(_folder_list_key(user_identifier), None)


async def resolve_folder(user_identifier: Optional[str], folder: Optional[str]) -> Optional[str]:
    """None for the top folder (also when named by its id); the id of a folder under
    it; FolderNotFound for anything else, so no request reaches another folder."""
    if not folder:
        return None
    for fresh in (False, True):
        top, folders = await user_folders(user_identifier, fresh=fresh)
        if folder == top:
            return None
        if any(f["id"] == folder for f in folders):
            return folder
    raise FolderNotFound(folder)


def folder_not_found_response() -> JSONResponse:
    return JSONResponse({"error": "errorFolderNotFound", "i18n_key": "errorFolderNotFound"}, status_code=404)


# --- the readable copy -------------------------------------------------------
# Each transcript the app makes or changes gets a Google Doc beside its JSON
# (readable_doc.py), named by its title. It is a convenience: failing to write it
# never fails the transcript.


async def write_readable_doc(
    refresh_token: Optional[str], user_email: str, folder: Optional[str], entry: dict, results: list, edits: Optional[dict] = None
) -> Optional[str]:
    """Make or refresh a transcript's readable Doc; its id, or None if it could not be written."""
    try:
        user_identifier = get_user_identifier(refresh_token, user_email)
        overlay = readable_doc.normalize_edits(edits)
        segments = readable_doc.effective(results or [], overlay)
        language = entry.get("language") or "he"
        title = readable_doc.doc_name(entry.get("source_filename") or "")
        when = (entry.get("completed_at") or "")[:10]
        meta = " · ".join(x for x in (when, readable_doc.clock(entry.get("duration_seconds"))) if x)
        body = readable_doc.render_html(title, segments, language, overlay["speakerNames"], meta).encode("utf-8")
        name = title
        doc_id = entry.get("doc_id")
        if doc_id:
            try:
                if await file_storage_backend.update_file(doc_id, body, "text/html", user_identifier, user_email):
                    return await file_storage_backend.rename_item(doc_id, name, user_identifier) or doc_id
            except Exception as e:
                logger.info("Readable doc %s could not be updated (%r); making a new one", doc_id, e)
        return await file_storage_backend.upload_file(
            name, body, "text/html", user_identifier, user_email, folder=folder, convert_to=GOOGLE_DOC)
    except Exception as e:
        logger.warning("Could not write the readable doc for %s: %r", entry.get("results_id"), e)
        return None


async def load_transcript(user_identifier: Optional[str], folder: Optional[str], results_id: str) -> Tuple[Optional[list], Optional[dict]]:
    """A transcript's segments and its edit overlay (None when there is none)."""
    results, edits = None, None
    file_id = await file_storage_backend.find_file_by_name(f"{results_id}.json.gz", user_identifier, folder=folder)
    if file_id:
        raw = await file_storage_backend.download_file_bytes(file_id, user_identifier)
        if raw:
            results = json.loads(gzip.decompress(raw)).get("results") or []
    edits_id = await file_storage_backend.find_file_by_name(f"{results_id}.edits.json.gz", user_identifier, folder=folder)
    if edits_id:
        raw = await file_storage_backend.download_file_bytes(edits_id, user_identifier)
        if raw:
            edits = json.loads(gzip.decompress(raw))
    return results, edits


DOC_REFRESH_DELAY_SECONDS = float(os.environ.get("DOC_REFRESH_DELAY_SECONDS", "8"))
doc_refreshes: Dict[Tuple[str, Optional[str], str], asyncio.Task] = {}


def refresh_readable_doc_soon(refresh_token: Optional[str], user_email: str, folder: Optional[str], results_id: str) -> None:
    """Re-render a transcript's Doc, and its search entry, shortly after a change (an
    edit, a rename); a run of changes makes one refresh."""
    key = (user_email, folder, results_id)
    pending = doc_refreshes.get(key)
    if pending and not pending.done():
        pending.cancel()

    async def run():
        await asyncio.sleep(DOC_REFRESH_DELAY_SECONDS)
        try:
            user_identifier = get_user_identifier(refresh_token, user_email)
            results, edits = await load_transcript(user_identifier, folder, results_id)
            if results is None:
                return
            async with get_toc_lock(user_email, folder):
                toc_data = await download_toc(refresh_token, user_email=user_email, folder=folder)
                entry = next((e for e in toc_data.get("entries", []) if e.get("results_id") == results_id), None)
                if not entry:
                    return
                doc_id = await write_readable_doc(refresh_token, user_email, folder, entry, results, edits)
                if doc_id and doc_id != entry.get("doc_id"):
                    entry["doc_id"] = doc_id
                    await upload_toc(refresh_token, toc_data, user_email=user_email, folder=folder)
            await index_transcript(refresh_token, user_email, folder, entry, results, edits)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Readable doc refresh failed for %s: %r", results_id, e)
        finally:
            if doc_refreshes.get(key) is task:
                doc_refreshes.pop(key, None)

    task = asyncio.create_task(run())
    doc_refreshes[key] = task


# --- the search index ----------------------------------------------------------
# Each folder keeps search.json.gz beside its toc (search_index.py), written here
# wherever a transcript changes, and caught up (reconcile_index) when the app asks
# for it, for what changed elsewhere. Like the readable copy, it never holds a
# transcript back: a failure is logged, and the next reconciliation repairs it.

RECONCILE_BATCH = int(os.environ.get("SEARCH_RECONCILE_BATCH", "6"))


def search_lock(user_email: str, shard: Optional[str]) -> asyncio.Lock:
    return get_toc_lock(f"{user_email}:search", shard)


async def read_index(backend, user_identifier, folder: Optional[str]) -> Tuple[dict, Optional[str]]:
    file_id = await backend.find_file_by_name(search_index.INDEX_NAME, user_identifier, folder=folder)
    raw = await backend.download_file_bytes(file_id, user_identifier) if file_id else None
    return search_index.load(raw), file_id


async def write_index(backend, user_identifier, user_email, folder: Optional[str], index: dict, file_id: Optional[str]) -> None:
    data = search_index.dump(index)
    if file_id:
        await backend.update_file(file_id, data, "application/gzip", user_identifier, user_email)
    else:
        await backend.upload_file(search_index.INDEX_NAME, data, "application/gzip", user_identifier, user_email, folder=folder)


async def edits_versions(user_identifier, folder: Optional[str]) -> Dict[str, str]:
    """Each transcript's edits file version in a folder, by results id: what an index
    entry's stamp is checked against."""
    suffix = ".edits.json.gz"
    files = await file_storage_backend.list_files(user_identifier, folder=folder)
    return {f["name"][: -len(suffix)]: f["version"] for f in files if f["name"].endswith(suffix)}


async def change_index(refresh_token, user_email, folder: Optional[str], *, put: Optional[Dict[str, dict]] = None,
                       remove: Optional[List[str]] = None) -> None:
    """Add, replace or drop entries in a folder's index."""
    try:
        user_identifier = get_user_identifier(refresh_token, user_email)
        async with search_lock(user_email, folder):
            index, file_id = await read_index(file_storage_backend, user_identifier, folder)
            for doc_id in remove or []:
                index["docs"].pop(doc_id, None)
            index["docs"].update(put or {})
            await write_index(file_storage_backend, user_identifier, user_email, folder, index, file_id)
    except Exception as e:
        logger.warning("Search index of %s not updated: %r", folder or "the top folder", e)


async def index_transcript(refresh_token, user_email, folder: Optional[str], entry: dict, results: list,
                           edits: Optional[dict]) -> None:
    user_identifier = get_user_identifier(refresh_token, user_email)
    stamp = ""
    if edits is not None:
        stamp = (await edits_versions(user_identifier, folder)).get(entry["results_id"], "")
    doc = search_index.transcript_doc(entry, results, edits, stamp)
    await change_index(refresh_token, user_email, folder, put={entry["results_id"]: doc})


async def reconcile_index(refresh_token, user_email, folder: Optional[str]) -> Tuple[bytes, int]:
    """A folder's index, caught up with its toc: transcripts missing from it, or whose
    edits changed since, are (re)indexed, a few per call; ones no longer listed are
    dropped. Returns the index and how many are still to do."""
    user_identifier = get_user_identifier(refresh_token, user_email)
    async with search_lock(user_email, folder):
        index, file_id = await read_index(file_storage_backend, user_identifier, folder)
        toc = await download_toc(refresh_token, user_email=user_email, folder=folder)
        listed = {e["results_id"]: e for e in toc.get("entries", []) if e.get("status") == "Ready" and e.get("results_id")}
        versions = await edits_versions(user_identifier, folder)
        changed = False
        for gone in [d for d in index["docs"] if d not in listed]:
            index["docs"].pop(gone)
            changed = True
        todo = [rid for rid in listed if index["docs"].get(rid, {}).get("stamp") != versions.get(rid, "")
                or rid not in index["docs"]]
        batch, rest = todo[:RECONCILE_BATCH], len(todo[RECONCILE_BATCH:])

        async def build(rid):
            results, edits = await load_transcript(user_identifier, folder, rid)
            if results is not None:
                index["docs"][rid] = search_index.transcript_doc(listed[rid], results, edits, versions.get(rid, ""))

        if batch:
            outcomes = await asyncio.gather(*(build(rid) for rid in batch), return_exceptions=True)
            for rid, outcome in zip(batch, outcomes):
                if isinstance(outcome, Exception):
                    logger.warning("Could not index %s: %r", rid, outcome)
            changed = True
        if changed:
            await write_index(file_storage_backend, user_identifier, user_email, folder, index, file_id)
        return search_index.dump(index), rest


async def reconcile_clips_index(refresh_token, user_email) -> Tuple[bytes, int]:
    """The clips folder's index, caught up with its toc (each clip holds its text)."""
    identifier = get_user_identifier(refresh_token, user_email)
    async with search_lock(user_email, "clips"):
        index, file_id = await read_index(clips_storage_backend, identifier, None)
        toc_id = await clips_storage_backend.find_file_by_name("toc.json.gz", identifier)
        raw = await clips_storage_backend.download_file_bytes(toc_id, identifier) if toc_id else None
        listed = {e["id"]: e for e in (json.loads(gzip.decompress(raw)).get("entries", []) if raw else []) if e.get("id")}
        changed = False
        for gone in [d for d in index["docs"] if d not in listed]:
            index["docs"].pop(gone)
            changed = True
        todo = [cid for cid in listed if cid not in index["docs"]]
        for cid in todo[:RECONCILE_BATCH * 4]:
            try:
                clip_file = await clips_storage_backend.find_file_by_name(listed[cid]["file"], identifier)
                data = await clips_storage_backend.download_file_bytes(clip_file, identifier) if clip_file else None
                if data:
                    index["docs"][cid] = search_index.clip_doc(json.loads(gzip.decompress(data)))
                    changed = True
            except Exception as e:
                logger.warning("Could not index clip %s: %r", cid, e)
        if changed:
            await write_index(clips_storage_backend, identifier, user_email, None, index, file_id)
        return search_index.dump(index), len(todo[RECONCILE_BATCH * 4:])



YOUTUBE_URL_PATTERN = re.compile(
    r'^https?://(www\.)?(youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/)[A-Za-z0-9_-]{11}'
)

def validate_youtube_url(url: str) -> bool:
    return bool(YOUTUBE_URL_PATTERN.match(url))


class LeakyBucket:
    def __init__(self, max_minutes_per_week):
        self.max_seconds = max_minutes_per_week * 60  # Convert to seconds
        self.seconds_remaining = max_minutes_per_week * 60
        self.last_update = time.time()

        # Calculate fill rate (per second) based on daily replenish rate
        self.time_fill_rate = (REPLENISH_RATE_MINUTES_PER_DAY * 60) / (24 * 3600)  # Convert daily rate to per-second

    def update(self):
        """Update bucket based on elapsed time."""
        now = time.time()
        elapsed = now - self.last_update
        self.last_update = now

        # Add resources based on fill rate
        self.seconds_remaining = min(self.max_seconds, self.seconds_remaining + self.time_fill_rate * elapsed)

    def eta_to_credits(self, total_seconds):
        """
        Returns 0 if allowance is already available, otherwise seconds until credits are available,
        or infinity if required credits are more than the bucket's max.
        """
        self.update()
        
        # If required credits exceed bucket capacity, return infinity
        if total_seconds > self.max_seconds:
            return float('inf')
        
        # If we already have enough credits, return 0
        if self.seconds_remaining >= total_seconds:
            return 0
        
        # Calculate how many seconds we need to wait for sufficient credits
        needed_seconds = total_seconds - self.seconds_remaining
        wait_time = needed_seconds / self.time_fill_rate
        
        return wait_time

    def consume(self, duration_seconds):
        """Consume resources for transcription."""
        self.update()
        self.seconds_remaining -= duration_seconds
        return self.seconds_remaining > 0

    def refund(self, duration_seconds):
        """Return quota taken for work that never produced a transcript."""
        self.update()
        # Capped, so a refund that lands after the bucket has refilled cannot
        # push a user above their allowance.
        self.seconds_remaining = min(self.max_seconds, self.seconds_remaining + duration_seconds)

    def get_remaining_minutes(self):
        """Get remaining minutes in the bucket."""
        self.update()
        return self.seconds_remaining / 60

    def get_remaining_seconds(self):
        """Get remaining seconds in the bucket."""
        self.update()
        return self.seconds_remaining


async def get_media_duration(file_path, *, duration_hint: Optional[float] = None):
    # Needs stderr because ffmpeg's "Duration:" line is part of input-info
    # output, which lives at loglevel "info". communicate() drains both pipes
    # safely, so a timeout is the only failure path to handle.
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    timeout = transcode_timeout(duration_hint)
    proc = await asyncio.create_subprocess_exec(
        ffmpeg_exe, "-i", file_path, "-f", "null", "-",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        log_message(f"ffmpeg duration probe timed out after {timeout:.0f}s for {file_path}; killing ffmpeg")
        proc.kill()
        await proc.wait()
        return None

    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", stderr_bytes.decode("utf-8", errors="replace"))
    if match:
        hours, minutes, seconds = match.groups()
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    log_message(f"ffmpeg duration probe returned no Duration line for {file_path} (exit code {proc.returncode})")
    return None


async def transcode_to_opus(
    input_path: str,
    output_path: str,
    *,
    progress_callback=None,
    duration_hint: Optional[float] = None,
) -> bool:
    # `-loglevel quiet` + stderr=DEVNULL means ffmpeg never blocks on a stderr
    # write, so the only pipe we read is stdout, and the only failure modes
    # are: timeout (we kill it) and non-zero exit (we report it).
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe,
        '-hide_banner',
        '-loglevel', 'quiet',
        '-nostats',
        '-progress', 'pipe:1',
        '-i', input_path,
        '-ac', '2',
        '-ar', '48000',
        '-c:a', 'libopus',
        '-b:a', '64k',
        '-vbr', 'off',
        '-application', 'audio',
        '-threads', '1',
        output_path
    ]

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    async def consume_progress():
        while True:
            line = await process.stdout.readline()
            if not line:
                return
            if not progress_callback:
                continue
            decoded = line.decode(errors="ignore").strip()
            if not decoded.startswith("out_time_ms="):
                continue
            try:
                progress_seconds = int(decoded[len("out_time_ms="):]) / 1_000_000
            except ValueError:
                continue
            try:
                await progress_callback(progress_seconds, duration_hint)
            except Exception as exc:
                log_message(f"Progress callback failed: {exc}")

    timeout = transcode_timeout(duration_hint)
    try:
        await asyncio.wait_for(consume_progress(), timeout=timeout)
    except asyncio.TimeoutError:
        log_message(f"Transcoding timed out after {timeout:.0f}s (duration_hint={duration_hint}); killing ffmpeg")
        process.kill()
        await process.wait()
        return False

    return_code = await process.wait()
    if return_code != 0:
        log_message(f"Transcoding failed: ffmpeg exit code {return_code}")
        return False

    return True


async def get_user_quota(user_email):
    """Load the user's rate-limiting bucket from durable storage.

    A missing row means an untouched, fully-replenished bucket. Read paths don't
    persist: replenishment is a pure function of (last_update, seconds_remaining,
    now), so recomputing from the stored pair on the next load yields the same
    value. Only consume() changes the balance and must be saved back.
    """
    bucket = LeakyBucket(MAX_MINUTES_PER_WEEK)
    row = await db.get_quota(user_email)
    if row:
        bucket.max_seconds = row["max_seconds"]
        bucket.seconds_remaining = row["seconds_remaining"]
        bucket.last_update = row["last_update"]
    return bucket


class WeeklyQuota:
    """Someone's weekly quota wherever it is kept - the hub's bucket in hub mode, this
    server's otherwise - for admins (shared_files.py) to read, and to raise one
    person's cap."""

    async def read(self, user_email):
        if HUB_MODE:
            q = await hub.client.quota(hub.owner_of(user_email))
            return {"remaining_seconds": q["remaining_seconds"], "cap_seconds": q["cap_seconds"],
                    "custom": bool(q.get("custom"))}
        bucket = await get_user_quota(user_email)
        bucket.update()
        return {"remaining_seconds": bucket.seconds_remaining, "cap_seconds": bucket.max_seconds,
                "custom": bucket.max_seconds != MAX_MINUTES_PER_WEEK * 60}

    async def set_cap(self, user_email, cap_seconds):
        """Their cap, in place of everyone's (None: everyone's again). Raising it gives
        them the difference at once; lowering it takes away what is above it."""
        if HUB_MODE:
            await hub.client.set_cap(hub.owner_of(user_email), cap_seconds)
            return
        bucket = await get_user_quota(user_email)
        bucket.update()
        cap = MAX_MINUTES_PER_WEEK * 60 if cap_seconds is None else cap_seconds
        level = min(cap, bucket.seconds_remaining + max(0.0, cap - bucket.max_seconds))
        await db.save_quota(user_email, level, bucket.last_update, cap)


async def calculate_queue_time(queue_to_use, running_jobs, exclude_last=False):
    """
    Calculate the estimated time remaining for jobs in queue and running jobs

    Args:
        queue_to_use: Queue to check
        running_jobs: Dictionary of currently running jobs
        exclude_last: Whether to exclude the last job in queue from calculation

    Returns:
        time_ahead_seconds: Estimated time in seconds (float)
    """
    # Skip queue time calculations for private queue
    if queue_to_use == queues[PRIVATE]:
        return 0.0
    
    # Determine which lock to use based on the queue
    queue_type = None
    for qt, q in queues.items():
        if q == queue_to_use:
            queue_type = qt
            break
    
    if queue_type is None:
        return 0.0
    time_ahead = 0
    

    # Add remaining time of currently running jobs
    for running_job_id, running_job in running_jobs.items():
        # Calculate remaining time based on elapsed time since transcription started
        if hasattr(running_job, 'transcribe_start_time') and running_job.transcribe_start_time:
            elapsed_time = time.time() - running_job.transcribe_start_time
            # Remaining time = duration - (elapsed_time * SPEEDUP_FACTOR)
            remaining_duration = max(0, running_job.duration - elapsed_time * SPEEDUP_FACTOR)
            time_ahead += remaining_duration
        else:
            # If no start time info yet, add full duration
            time_ahead += running_job.duration

    # Add duration of queued jobs
    queue_jobs = list(queue_to_use.queue)
    if exclude_last and queue_jobs:
        queue_jobs = queue_jobs[:-1]  # Exclude the last job

    time_ahead += sum(job.duration for job in queue_jobs)

    # Apply speedup factor
    time_ahead /= SPEEDUP_FACTOR

    # Return time in seconds
    return time_ahead



async def remember_drive_grant(user_email: Optional[str], refresh_token: Optional[str]):
    """Keep the user's Drive access for jobs that finish when no request carries it
    (after a restart). Hub mode only; never fails the caller."""
    if not HUB_MODE or not user_email or not refresh_token:
        return
    try:
        encrypted = auth_cookies.fernet.encrypt(refresh_token.encode()).decode()
        await db.save_drive_grant(user_email, encrypted, int(time.time()))
    except Exception as e:
        logger.error("Could not store the Drive grant for %s: %r", user_email, e)


async def stored_refresh_token(user_email: str) -> Optional[str]:
    encrypted = await db.get_drive_grant(user_email)
    if not encrypted:
        return None
    try:
        return auth_cookies.fernet.decrypt(encrypted.encode()).decode()
    except InvalidToken:
        logger.error("The stored Drive grant for %s cannot be read with the current key", user_email)
        return None


async def active_transcriptions(user_email: str) -> int:
    """Jobs of this user waiting for or in transcription (not counting transcoding)."""
    if HUB_MODE:
        try:
            jobs = await hub.client.jobs(owner=hub.owner_of(user_email))
            return sum(1 for j in jobs if j["status"] in ("queued", "running"))
        except Exception as e:
            logger.warning("Could not count %s's jobs at the hub: %r", user_email, e)
    return len(user_jobs.get(user_email, set()))


async def hub_queue_job(job_id, user_email, filename, duration, runpod_token, language, refresh_token, save_audio,
                        shared_id):
    """queue_job in hub mode: register the job with the hub, which charges the quota
    and decides when it runs. A shared file's job (shared_id) is queued and charged as
    any other; its spec says where its transcript goes."""
    def build_error(error_key, *, status_code=400, i18n_vars=None):
        payload = {"error": error_key, "i18n_key": error_key, "status_code": status_code}
        if i18n_vars:
            payload["i18n_vars"] = i18n_vars
        return False, payload

    byok = bool(runpod_token)
    job_type = PRIVATE if byok else (SHORT if duration <= SHORT_JOB_THRESHOLD else LONG)
    spec = {
        "email": user_email,
        "filename": filename,
        "language": language,
        "duration": duration,
        "save_audio": bool(save_audio),
        "path": temp_files.get(job_id),
        "folder": job_folders.get(job_id),
        "origin": job_origins.get(job_id),
        "upload_id": job_upload_ids.get(job_id),
    }
    if shared_id:
        spec["shared_id"] = shared_id
    else:
        await remember_drive_grant(user_email, refresh_token)
    try:
        view = await hub.client.register(job_id, hub.owner_of(user_email), duration, byok=byok, spec=spec)
    except hub.HubError as e:
        if e.status == 402:
            await db.incr_stat("quota_denied", 1)
            wait_seconds = (e.detail or {}).get("wait_seconds") if isinstance(e.detail, dict) else None
            if wait_seconds is None:
                return build_error("errorFileTooLargeForFreeService", status_code=429)
            return build_error("errorRateLimitExceeded", status_code=429,
                               i18n_vars={"minutes": max(1, math.ceil(wait_seconds / 60))})
        logger.error("Hub refused job %s: %s", job_id, e)
        return build_error("errorServerBusy", status_code=503)
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.error("Hub unreachable registering job %s: %r", job_id, e)
        return build_error("errorServerBusy", status_code=503)
    # A server that replaces this one before the job's turn fetches it from there.
    if job_id in temp_files:
        await media_store.keep(job_id, temp_files[job_id])

    hub_jobs[job_id] = box.Box(
        qtime=time.time(), utime=time.time(), id=job_id, filename=filename, user_email=user_email,
        duration=duration, runpod_token=runpod_token, uses_custom_runpod=byok, language=language,
        refresh_token=refresh_token, save_audio=save_audio, job_type=job_type, folder=job_folders.get(job_id),
        origin=job_origins.get(job_id), shared_id=shared_id,
    )
    user_jobs.setdefault(user_email, set()).add(job_id)
    queue_depth = max(0, (view.get("position") or 1) - 1)
    capture_event(job_id, "job-queued", {"user": user_email, "queue-depth": queue_depth, "job-type": job_type, "custom-runpod": byok})
    log_message(f"{user_email}: Job registered with the hub: {job_id}, position {view.get('position')}, job type: {job_type}")
    eta = int(view.get("eta_seconds") or 0)
    return True, {
        "job_id": job_id,
        "queue_depth": queue_depth,
        "job_type": job_type,
        "time_ahead_display": str(timedelta(seconds=eta)),
        "time_ahead_seconds": eta,
    }


async def queue_job(job_id, user_email, filename, duration, runpod_token="", language="he", refresh_token: Optional[str] = None, save_audio: bool = False):
    """A transcoded file into the transcription queue. A shared file's (shared_files.py)
    audio goes to the bucket first, and it is recorded once queued (so a file that
    never made it leaves no record behind)."""
    rights_confirmed_at = job_shared.pop(job_id, None)
    if rights_confirmed_at is None:
        return await enqueue_job(job_id, user_email, filename, duration, runpod_token, language, refresh_token,
                                 save_audio, None)
    prepared, shared_id = await shared_files.prepare_job(duration=duration, audio_path=temp_files[job_id])
    if not prepared:
        return False, shared_id
    queued, info = await enqueue_job(job_id, user_email, filename, duration, runpod_token, language, None, True,
                                      shared_id)
    if not queued:
        await shared_files.abandon_job(shared_id)
        return False, info
    info["shared_code"] = await shared_files.commit_job(
        db, shared_id=shared_id, email=user_email, filename=filename, language=language, duration=duration,
        rights_confirmed_at=rights_confirmed_at)
    log_message(f"{user_email}: shared file {shared_id} queued as job {job_id}")
    return True, info


async def enqueue_job(job_id, user_email, filename, duration, runpod_token, language, refresh_token, save_audio,
                      shared_id):
    # Try to add the job to the queue
    log_message(f"{user_email}: Queuing job {job_id}...")

    def build_error(error_key, *, status_code=400, i18n_vars=None):
        payload = {"error": error_key, "i18n_key": error_key, "status_code": status_code}
        if i18n_vars:
            payload["i18n_vars"] = i18n_vars
        return False, payload

    # Check if user has reached their batch limit
    if bool(runpod_token):
        user_batch_limit = MAX_BATCH_PRIVATE
    elif in_local_mode:
        user_batch_limit = MAX_BATCH_LOCAL
    else:
        user_batch_limit = free_batch_limit()

    active_count = await active_transcriptions(user_email)
    if active_count >= user_batch_limit:
        return build_error("errorBatchLimitReached", status_code=400)

    max_duration_seconds = MAX_AUDIO_DURATION_IN_HOURS * 3600
    if duration > max_duration_seconds:
        return build_error(
            "errorFileTooLong",
            status_code=400,
            i18n_vars={
                "maxHours": MAX_AUDIO_DURATION_IN_HOURS,
                "maxSeconds": f"{max_duration_seconds/3600:.1f}",
                "fileHours": f"{duration/3600:.1f}",
            },
        )

    if HUB_MODE:
        return await hub_queue_job(job_id, user_email, filename, duration, runpod_token, language, refresh_token, save_audio,
                                   shared_id)

    # Check rate limits only if not using custom RunPod credentials
    custom_runpod_credentials = bool(runpod_token)
    if not custom_runpod_credentials:
        user_bucket = await get_user_quota(user_email)
        eta_seconds = user_bucket.eta_to_credits(duration)
        
        if eta_seconds > 0:
            remaining_minutes = user_bucket.get_remaining_minutes()
            log_message(f"{user_email}: Job queuing rate limited for user {user_email}. Requested: {duration/60:.1f}min, Remaining: {remaining_minutes:.1f}min")
            
            if eta_seconds == float('inf'):
                await db.incr_stat("quota_denied", 1)
                return build_error("errorFileTooLargeForFreeService", status_code=429)
            else:
                wait_minutes = math.ceil(eta_seconds / 60)
                await db.incr_stat("quota_denied", 1)
                return build_error(
                    "errorRateLimitExceeded",
                    status_code=429,
                    i18n_vars={"minutes": wait_minutes},
                )

    try:
        job_desc = box.Box()
        job_desc.qtime = time.time()
        job_desc.utime = time.time()
        job_desc.id = job_id
        job_desc.filename = filename
        job_desc.user_email = user_email
        job_desc.duration = duration
        job_desc.runpod_token = runpod_token
        job_desc.uses_custom_runpod = bool(runpod_token)
        job_desc.language = language
        job_desc.refresh_token = refresh_token
        job_desc.save_audio = save_audio
        job_desc.folder = job_folders.get(job_id)
        job_desc.origin = job_origins.get(job_id)
        job_desc.shared_id = shared_id

        # Determine queue type based on job characteristics
        if job_desc.uses_custom_runpod or in_local_mode:
            queue_to_use = queues[PRIVATE]
            job_type = PRIVATE
            running_jobs_to_update = running_jobs[PRIVATE]
        elif duration <= SHORT_JOB_THRESHOLD:
            queue_to_use = queues[SHORT]
            job_type = SHORT
            running_jobs_to_update = running_jobs[SHORT]
        else:
            queue_to_use = queues[LONG]
            job_type = LONG
            running_jobs_to_update = running_jobs[LONG]

        job_desc.job_type = job_type

        # Use the appropriate queue lock
        async with queue_locks[job_type]:
            queue_depth = queue_to_use.qsize()
            queue_to_use.put_nowait(job_desc)

            # Calculate time ahead only for the relevant queue
            time_ahead_seconds = await calculate_queue_time(queue_to_use, running_jobs_to_update, exclude_last=True)
            time_ahead_str = str(timedelta(seconds=int(time_ahead_seconds)))

            # Add job to user's active jobs
            user_jobs.setdefault(user_email, set()).add(job_id)

            capture_event(job_id, "job-queued", {"user": user_email, "queue-depth": queue_depth, "job-type": job_type, "custom-runpod": job_desc.uses_custom_runpod})

            log_message(
                f"{user_email}: Job queued successfully: {job_id}, queue depth: {queue_depth}, job type: {job_type}, job desc: {job_desc}"
            )

            return True, {
                "job_id": job_id,
                "queue_depth": queue_depth,
                "job_type": job_type,
                "time_ahead_display": time_ahead_str,
                "time_ahead_seconds": int(time_ahead_seconds),
            }
    except queue.Full:
        capture_event(job_id, "job-queue-failed", {"queue-depth": queue_depth, "job-type": job_type})

        log_message(f"{user_email}: Job queuing failed: {job_id}")

        cleanup_temp_file(job_id)
        return build_error("errorServerBusy", status_code=503)


@app.get("/transcribe" if APP_SITE else "/", name="index")
async def index(request: Request):
    # On the app's site, transcribing is the app's own Transcribe tab.
    if APP_SITE:
        return RedirectResponse(url="/#transcribe", status_code=status.HTTP_303_SEE_OTHER)
    if in_dev or in_local_mode:
        response = templates.TemplateResponse("index.html", {
            "request": request,
            "quota_increase_url": QUOTA_INCREASE_URL,
            "in_local_mode": in_local_mode,
            "runpod_key_status": runpod_key_status(get_session(request)),
        })
        response.headers["ETag"] = f'"{backend_version}"'
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    session = get_session(request)
    if session is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    if in_hiatus_mode:
        response = templates.TemplateResponse("server-down.html", {"request": request})
        response.headers["ETag"] = f'"{backend_version}"'
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    # Sliding renewal, on document loads only. Re-reading the RunPod key brings in
    # a key saved, replaced or removed on another device; if that read fails the
    # cookie stays as it is and renewal is retried on the next load.
    renewed_session = None
    if auth_cookies.session_due_for_renewal(request):
        try:
            runpod_token = await runpod_key_store.load(session["refresh_token"])
            renewed_session = {**session, "runpod_token": runpod_token, "runpod_key_load_failed": False}
        except (GoogleAPIError, InvalidToken) as exc:
            # InvalidToken has an empty str(), so log its repr.
            logger.warning("Session renewal skipped for %s: could not load RunPod key: %r", session["user_email"], exc)

    response = templates.TemplateResponse("index.html", {
        "request": request,
        "quota_increase_url": QUOTA_INCREASE_URL,
        "in_local_mode": in_local_mode,
        "runpod_key_status": runpod_key_status(renewed_session or session),
    })
    if renewed_session:
        auth_cookies.write_session(response, renewed_session)
    response.headers["ETag"] = f'"{backend_version}"'
    response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


@app.get("/languages", dependencies=[Depends(require_google_login)])
async def list_languages():
    """Return language configuration for client UI."""
    langs = {
        key: {
            "enabled": cfg.get("enabled", False),
            "general_availability": cfg.get("general_availability", False),
        }
        for key, cfg in APP_CONFIG.get("languages", {}).items()
    }
    return JSONResponse({
        "languages": langs,
        "batch": {
            "max_batch_local": MAX_BATCH_LOCAL,
            "max_batch_private": MAX_BATCH_PRIVATE,
            "max_batch_default": free_batch_limit(),
        },
    })


@app.get("/appdata/toc", dependencies=[Depends(require_google_login)])
async def get_toc(request: Request, folder: Optional[str] = None):
    """Get a folder's TOC (table of contents) with all transcription metadata,
    augmented with in-memory job states for jobs headed there."""
    refresh_token = get_refresh_token(request)
    user_email = get_user_email(request)
    
    if not in_local_mode and not refresh_token:
        return JSONResponse({"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401)
    
    if not user_email:
        return JSONResponse({"error": "errorUserEmailNotFound", "i18n_key": "errorUserEmailNotFound"}, status_code=401)

    try:
        folder = await resolve_folder(get_user_identifier(refresh_token, user_email), folder)
    except FolderNotFound:
        return folder_not_found_response()
    
    # Load persistent TOC (cached in download_toc, only contains completed jobs)
    toc_data = await download_toc(refresh_token, user_email=user_email, folder=folder)
    
    if toc_data is None:
        return JSONResponse({"error": "errorTocLoadFailed", "i18n_key": "errorTocLoadFailed"}, status_code=500)
    
    # Make a copy to avoid modifying cached data
    toc_data = copy.deepcopy(toc_data)
    
    # Get TOC version from environment
    toc_version = os.environ.get("TOC_VER", "1.0")
    
    # Augment with in-memory jobs for this user
    in_memory_entries = []
    if HUB_MODE:
        in_memory_entries = await hub_toc_entries(user_email, toc_version, folder)

    # Check all queues for jobs from this user
    for queue_type in ([] if HUB_MODE else [SHORT, LONG, PRIVATE]):
        queue_to_use = queues[queue_type]
        running_jobs_to_use = running_jobs[queue_type]
        
        # Use lock for thread-safe queue access
        async with queue_locks[queue_type]:
            # Check queued jobs
            for job_desc in list(queues[queue_type].queue):
                if job_desc.user_email == user_email and job_desc.get("folder") == folder and not job_desc.get("shared_id"):
                    # Calculate ETA for queued jobs (only for non-private queues)
                    eta_seconds = None
                    if queue_type != PRIVATE:
                        # Find position of this job in queue
                        queue_list = list(queue_to_use.queue)
                        job_position = queue_list.index(job_desc)
                        
                        # Calculate time for jobs ahead of this one
                        jobs_ahead = queue_list[:job_position]
                        time_ahead = sum(job.duration for job in jobs_ahead)
                        
                        # Add remaining time from running jobs
                        for running_job_id, running_job in running_jobs_to_use.items():
                            # Calculate remaining time based on elapsed time since transcription started
                            if hasattr(running_job, 'transcribe_start_time') and running_job.transcribe_start_time:
                                elapsed_time = time.time() - running_job.transcribe_start_time
                                # Remaining time = duration - (elapsed_time * SPEEDUP_FACTOR)
                                remaining_duration = max(0, running_job.duration - elapsed_time * SPEEDUP_FACTOR)
                                time_ahead += remaining_duration
                            else:
                                time_ahead += running_job.duration
                        
                        # Apply speedup factor to total time ahead
                        eta_seconds = time_ahead / SPEEDUP_FACTOR
                        # Add submission delay
                        eta_seconds += SUBMISSION_DELAY
                    
                    entry = {
                        "job_id": job_desc.id,
                        "source_filename": job_desc.filename,
                        "language": job_desc.language,
                        "duration_seconds": job_desc.duration,
                        "submitted_at": datetime.fromtimestamp(job_desc.qtime).isoformat(),
                        "status": "Queued",
                        "toc_version": toc_version,
                    }
                    if eta_seconds is not None:
                        entry["eta_seconds"] = int(eta_seconds)
                    in_memory_entries.append(entry)
            
            # Check running jobs
            for job_id, job_desc in running_jobs[queue_type].items():
                if job_desc.user_email == user_email and job_desc.get("folder") == folder and not job_desc.get("shared_id"):
                    # Calculate ETA for running jobs (only for non-private queues)
                    eta_seconds = None
                    if queue_type != PRIVATE:
                        # Calculate remaining time for this job based on elapsed time
                        if hasattr(job_desc, 'transcribe_start_time') and job_desc.transcribe_start_time:
                            elapsed_time = time.time() - job_desc.transcribe_start_time
                            # Remaining time = duration - (elapsed_time * SPEEDUP_FACTOR)
                            remaining_duration = max(0, job_desc.duration - elapsed_time * SPEEDUP_FACTOR)
                        else:
                            remaining_duration = job_desc.duration
                        
                        # ETA is based on the remaining time for this job plus submission delay.
                        # Other jobs in the queue do not delay the completion of this already running task.
                        eta_seconds = (remaining_duration / SPEEDUP_FACTOR) + SUBMISSION_DELAY
                    
                    entry = {
                        "job_id": job_desc.id,
                        "source_filename": job_desc.filename,
                        "language": job_desc.language,
                        "duration_seconds": job_desc.duration,
                        "submitted_at": datetime.fromtimestamp(job_desc.qtime).isoformat(),
                        "status": "Being processed",
                        "toc_version": toc_version,
                    }
                    if eta_seconds is not None:
                        entry["eta_seconds"] = int(eta_seconds)
                    progress = transcription_progress.get(job_desc.id)
                    if progress is not None:
                        entry["progress_percent"] = progress["percent"]
                        entry["progress_description"] = progress["description"]
                    in_memory_entries.append(entry)
    
    # Prepend in-memory entries (they should appear first)
    if "entries" not in toc_data:
        toc_data["entries"] = []
    toc_data["entries"] = in_memory_entries + toc_data["entries"]
    
    return JSONResponse(toc_data)


async def hub_toc_entries(user_email: str, toc_version: str, folder: Optional[str] = None) -> list:
    """The user's jobs waiting for or in transcription, as the hub sees them."""
    try:
        jobs = await hub.client.jobs(owner=hub.owner_of(user_email))
    except Exception as e:
        logger.warning("Could not list %s's jobs at the hub: %r", user_email, e)
        return []
    entries = []
    for j in jobs:
        if j["status"] not in ("queued", "running"):
            continue
        spec = j.get("spec") or {}
        # Shown in the folder it will land in; a shared file, under "Shared by me".
        if (spec.get("folder") or None) != folder or spec.get("shared_id"):
            continue
        entry = {
            "job_id": j["job_id"],
            "source_filename": spec.get("filename"),
            "language": spec.get("language"),
            "duration_seconds": j["duration"],
            "submitted_at": datetime.fromtimestamp(j["created_at"]).isoformat(),
            "status": "Queued" if j["status"] == "queued" else "Being processed",
            "toc_version": toc_version,
        }
        if j.get("eta_seconds") is not None and j["lane"] != "byok":
            entry["eta_seconds"] = int(j["eta_seconds"]) + SUBMISSION_DELAY
        if j.get("position") is not None:
            entry["queue_position"] = j["position"]
        # This server's own view is fresher than the hub's last heartbeat.
        progress = transcription_progress.get(j["job_id"]) or (j.get("progress") or {})
        if j["status"] == "running" and progress.get("percent") is not None:
            entry["progress_percent"] = progress["percent"]
            entry["progress_description"] = progress.get("description") or progress.get("stage") or ""
        entries.append(entry)
    return entries


@app.get("/appdata/results/{results_id}", dependencies=[Depends(require_google_login)])
async def get_transcription_results(results_id: str, request: Request, folder: Optional[str] = None):
    """Download transcription results by UUID (returns gzipped JSON for client-side decompression)."""
    refresh_token = get_refresh_token(request)
    user_email = get_user_email(request)
    
    if not in_local_mode and not refresh_token:
        return JSONResponse({"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401)
    
    user_identifier = get_user_identifier(refresh_token=refresh_token, user_email=user_email)

    try:
        folder = await resolve_folder(user_identifier, folder)
    except FolderNotFound:
        return folder_not_found_response()
    
    # Find the results file (gzipped)
    filename = f"{results_id}.json.gz"
    file_id = await file_storage_backend.find_file_by_name(filename, user_identifier, folder=folder)
    
    if not file_id:
        return JSONResponse({"error": "errorResultsNotFound", "i18n_key": "errorResultsNotFound"}, status_code=404)
    
    # Download gzipped file as bytes
    file_content = await file_storage_backend.download_file_bytes(file_id, user_identifier)
    
    if file_content is None:
        return JSONResponse({"error": "errorResultsDownloadFailed", "i18n_key": "errorResultsDownloadFailed"}, status_code=500)
    
    # Return gzipped data for client-side decompression.
    # Use no-cache + ETag so the browser always revalidates instead of serving
    # stale data from its HTTP cache (which caused blank transcript pages).
    from fastapi.responses import Response
    etag = hashlib.md5(file_content).hexdigest()
    cache_headers = {"Cache-Control": "no-cache", "ETag": f'"{etag}"'}

    # Return 304 if the client already has this version cached.
    # The browser's HTTP cache layer intercepts 304 transparently —
    # fetch() sees status 200 with the cached body.
    if_none_match = request.headers.get("if-none-match")
    if if_none_match and if_none_match.strip('" ') == etag:
        return Response(status_code=304, headers=cache_headers)

    return Response(
        content=file_content,
        media_type="application/gzip",
        headers=cache_headers,
    )


@app.get("/appdata/edits/{results_id}", dependencies=[Depends(require_google_login)])
async def get_edits(results_id: str, request: Request, folder: Optional[str] = None):
    """Get edit data for a transcription by UUID."""
    refresh_token = get_refresh_token(request)
    user_email = get_user_email(request)
    
    if not in_local_mode and not refresh_token:
        return JSONResponse({"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401)
    
    user_identifier = get_user_identifier(refresh_token=refresh_token, user_email=user_email)

    try:
        folder = await resolve_folder(user_identifier, folder)
    except FolderNotFound:
        return folder_not_found_response()
    
    # Find the edits file
    filename = f"{results_id}.edits.json.gz"
    file_id = await file_storage_backend.find_file_by_name(filename, user_identifier, folder=folder)
    
    if not file_id:
        return JSONResponse({"error": "errorEditsNotFound", "i18n_key": "errorEditsNotFound"}, status_code=404)
    
    # Download file as bytes
    file_content = await file_storage_backend.download_file_bytes(file_id, user_identifier)
    
    if file_content is None:
        return JSONResponse({"error": "errorEditsDownloadFailed", "i18n_key": "errorEditsDownloadFailed"}, status_code=500)
    
    # Decompress the gzipped data
    try:
        decompressed_data = gzip.decompress(file_content)
    except Exception as e:
        logger.error(f"Failed to decompress edits file: {e}")
        return JSONResponse({"error": "errorEditsDecompressionFailed", "i18n_key": "errorEditsDecompressionFailed"}, status_code=500)
    
    # Return JSON data
    from fastapi.responses import Response
    return Response(
        content=decompressed_data,
        media_type="application/json",
        headers={
            "Cache-Control": "no-cache",
        },
    )


@app.post("/appdata/edits/{results_id}", dependencies=[Depends(require_google_login)])
async def save_edits(results_id: str, request: Request, folder: Optional[str] = None):
    """Save edit data for a transcription by UUID."""
    refresh_token = get_refresh_token(request)
    user_email = get_user_email(request)
    
    if not in_local_mode and not refresh_token:
        return JSONResponse({"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401)
    
    user_identifier = get_user_identifier(refresh_token=refresh_token, user_email=user_email)

    try:
        folder = await resolve_folder(user_identifier, folder)
    except FolderNotFound:
        return folder_not_found_response()
    
    # Get the edits data from request body
    try:
        body = await request.json()
        edits = body.get("edits", {})
        speaker_names = body.get("speakerNames", {})
        speaker_swaps = body.get("speakerSwaps", {})
    except Exception as e:
        logger.error(f"Failed to parse edits data: {e}")
        return JSONResponse({"error": "errorInvalidData", "i18n_key": "errorInvalidData"}, status_code=400)
    
    # Serialize edits to JSON and compress with gzip
    import json
    edits_json = json.dumps({
        "edits": edits, 
        "speakerNames": speaker_names,
        "speakerSwaps": speaker_swaps
    }, ensure_ascii=False)
    json_data = edits_json.encode('utf-8')
    file_data = gzip.compress(json_data)
    mime_type = "application/gzip"
    
    # Find existing edits file
    filename = f"{results_id}.edits.json.gz"
    existing_id = await file_storage_backend.find_file_by_name(filename, user_identifier, folder=folder)
    
    success = False
    if existing_id:
        # Update existing file
        success = await file_storage_backend.update_file(existing_id, file_data, mime_type, user_identifier, user_email)
    else:
        # Upload new file
        file_id = await file_storage_backend.upload_file(filename, file_data, mime_type, user_identifier, user_email, folder=folder)
        success = file_id is not None
    
    if success:
        refresh_readable_doc_soon(refresh_token, user_email, folder, results_id)
        return JSONResponse({"success": True})
    else:
        return JSONResponse({"error": "errorEditsSaveFailed", "i18n_key": "errorEditsSaveFailed"}, status_code=500)


@app.get("/appdata/audio/{results_id}", dependencies=[Depends(require_google_login)])
async def get_audio_file(results_id: str, request: Request, folder: Optional[str] = None):
    """Download opus audio file by results_id UUID."""
    refresh_token = get_refresh_token(request)
    user_email = get_user_email(request)
    
    if not in_local_mode and not refresh_token:
        return JSONResponse({"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401)
    
    user_identifier = get_user_identifier(refresh_token=refresh_token, user_email=user_email)

    try:
        folder = await resolve_folder(user_identifier, folder)
    except FolderNotFound:
        return folder_not_found_response()
    
    # Find the opus file
    filename = f"{results_id}.opus"
    file_id = await file_storage_backend.find_file_by_name(filename, user_identifier, folder=folder)
    
    if not file_id:
        return JSONResponse({"error": "errorAudioNotFound", "i18n_key": "errorAudioNotFound"}, status_code=404)
    
    # Download opus file as bytes
    file_content = await file_storage_backend.download_file_bytes(file_id, user_identifier)
    
    if file_content is None:
        await db.incr_stat("gdrive_error_audio_download", 1)
        return JSONResponse({"error": "errorAudioDownloadFailed", "i18n_key": "errorAudioDownloadFailed"}, status_code=500)
    
    # Return opus audio file
    from fastapi.responses import Response
    return Response(
        content=file_content,
        media_type="audio/ogg",
        headers={
            "Cache-Control": "max-age=864000",
        },
    )


@app.api_route("/appdata/audio/stream/{results_id}", methods=["GET", "HEAD"], dependencies=[Depends(require_google_login)])
async def stream_audio_file(results_id: str, request: Request, folder: Optional[str] = None):
    """Stream opus audio file with range support for seeking."""
    refresh_token = get_refresh_token(request)
    user_email = get_user_email(request)
    
    if not in_local_mode and not refresh_token:
        return JSONResponse({"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401)
    
    user_identifier = get_user_identifier(refresh_token=refresh_token, user_email=user_email)

    try:
        folder = await resolve_folder(user_identifier, folder)
    except FolderNotFound:
        return folder_not_found_response()
    
    # Find the opus file (using cache to avoid repeated lookups for range requests)
    filename = f"{results_id}.opus"
    file_id = await find_drive_file_by_name_cached(refresh_token, filename, user_email=user_email, folder=folder)
    
    if not file_id:
        return JSONResponse({"error": "errorAudioNotFound", "i18n_key": "errorAudioNotFound"}, status_code=404)
    
    # For HEAD requests, verify file exists and return headers without content
    if request.method == "HEAD":
        metadata = await file_storage_backend.get_file_metadata(file_id, user_identifier)
        
        from fastapi.responses import Response
        return Response(
            status_code=200,
            media_type="audio/ogg",
            headers={
                "Accept-Ranges": "bytes",
                "Cache-Control": "max-age=864000",
                "Content-Length": str(metadata.get("size", 0) if metadata else 0),
            },
        )
    
    # Get range header from request
    range_header = request.headers.get("range")
    
    # Stream file with range support
    result = await file_storage_backend.stream_file_range(file_id, range_header, user_identifier)
    
    if result is None:
        await db.incr_stat("gdrive_error_audio_download", 1)
        return JSONResponse({"error": "errorAudioStreamFailed", "i18n_key": "errorAudioStreamFailed"}, status_code=500)
    
    content, status_code, start_byte, end_byte, total_size = result
    
    # Build response headers
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "max-age=864000",
    }
    
    if status_code == 206:
        # Partial content response
        headers["Content-Range"] = f"bytes {start_byte}-{end_byte}/{total_size}"
        headers["Content-Length"] = str(len(content))
    
    from fastapi.responses import Response
    return Response(
        content=content,
        status_code=status_code,
        media_type="audio/ogg",
        headers=headers,
    )


@app.post("/appdata/rename", dependencies=[Depends(require_google_login)])
async def rename_file(request: Request, folder: Optional[str] = None):
    """Rename a file in the TOC by updating its source_filename."""
    refresh_token = get_refresh_token(request)
    user_email = get_user_email(request)
    
    if not in_local_mode and not refresh_token:
        return JSONResponse({"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401)
    
    if not user_email:
        return JSONResponse({"error": "errorUserEmailNotFound", "i18n_key": "errorUserEmailNotFound"}, status_code=401)

    user_identifier = get_user_identifier(refresh_token=refresh_token, user_email=user_email)
    try:
        folder = await resolve_folder(user_identifier, folder)
    except FolderNotFound:
        return folder_not_found_response()
    
    try:
        body = await request.json()
        results_id = body.get("results_id")
        new_filename = body.get("new_filename")
        
        if not results_id or not new_filename:
            return JSONResponse({"error": "errorMissingNewFilename", "i18n_key": "errorMissingNewFilename"}, status_code=400)
        
        # Sanitize new filename
        new_filename = new_filename.strip()
        if not new_filename:
            return JSONResponse({"error": "errorFilenameEmpty", "i18n_key": "errorFilenameEmpty"}, status_code=400)
        
        # Acquire per-user lock for TOC updates
        toc_lock = get_toc_lock(user_email, folder)
        async with toc_lock:
            # Download current TOC
            toc_data = await download_toc(refresh_token, user_email=user_email, folder=folder)

            if not toc_data or "entries" not in toc_data:
                await db.incr_stat("gdrive_error_toc_download", 1)
                return JSONResponse({"error": "errorTocLoadFailed", "i18n_key": "errorTocLoadFailed"}, status_code=500)

            # Find the entry with matching results_id
            entry_found = False
            for entry in toc_data["entries"]:
                if entry.get("results_id") == results_id:
                    entry["source_filename"] = new_filename
                    entry_found = True
                    break

            if not entry_found:
                return JSONResponse({"error": "errorFileNotInToc", "i18n_key": "errorFileNotInToc"}, status_code=404)

            # Upload updated TOC atomically
            success = await upload_toc(refresh_token, toc_data, user_email=user_email, folder=folder)

            if not success:
                await db.incr_stat("gdrive_error_toc_upload", 1)
                return JSONResponse({"error": "errorTocUpdateFailed", "i18n_key": "errorTocUpdateFailed"}, status_code=500)
        
        refresh_readable_doc_soon(refresh_token, user_email, folder, results_id)
        logging.info(f"{user_email}: Renamed file {results_id} to {new_filename}")
        return JSONResponse({"success": True, "new_filename": new_filename})
        
    except Exception as e:
        logging.error(f"Error renaming file: {e}")
        await db.incr_stat("gdrive_error_rename", 1)
        return JSONResponse({"error": "errorInternalServer", "i18n_key": "errorInternalServer"}, status_code=500)


@app.post("/appdata/delete", dependencies=[Depends(require_google_login)])
async def delete_file(request: Request, folder: Optional[str] = None):
    """Delete a file by removing it from TOC and deleting associated files (opus, json.gz)."""
    refresh_token = get_refresh_token(request)
    user_email = get_user_email(request)
    
    if not in_local_mode and not refresh_token:
        return JSONResponse({"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401)
    
    if not user_email:
        return JSONResponse({"error": "errorUserEmailNotFound", "i18n_key": "errorUserEmailNotFound"}, status_code=401)
    
    user_identifier = get_user_identifier(refresh_token=refresh_token, user_email=user_email)

    try:
        folder = await resolve_folder(user_identifier, folder)
    except FolderNotFound:
        return folder_not_found_response()
    
    try:
        body = await request.json()
        results_id = body.get("results_id")
        
        if not results_id:
            return JSONResponse({"error": "errorMissingResultsId", "i18n_key": "errorMissingResultsId"}, status_code=400)
        
        # Acquire per-user lock for TOC updates
        toc_lock = get_toc_lock(user_email, folder)
        async with toc_lock:
            # Download current TOC
            toc_data = await download_toc(refresh_token, user_email=user_email, folder=folder)

            if not toc_data or "entries" not in toc_data:
                await db.incr_stat("gdrive_error_toc_download", 1)
                return JSONResponse({"error": "errorTocLoadFailed", "i18n_key": "errorTocLoadFailed"}, status_code=500)

            # Find and remove the entry with matching results_id
            entry_found = False
            doc_id = next((e.get("doc_id") for e in toc_data["entries"] if e.get("results_id") == results_id), None)
            original_entries_count = len(toc_data["entries"])
            toc_data["entries"] = [
                entry for entry in toc_data["entries"]
                if entry.get("results_id") != results_id
            ]

            if len(toc_data["entries"]) < original_entries_count:
                entry_found = True

            if not entry_found:
                return JSONResponse({"error": "errorFileNotInToc", "i18n_key": "errorFileNotInToc"}, status_code=404)

            # Upload updated TOC atomically (removing from TOC first)
            success = await upload_toc(refresh_token, toc_data, user_email=user_email, folder=folder)

            if not success:
                await db.incr_stat("gdrive_error_toc_upload", 1)
                return JSONResponse({"error": "errorTocUpdateFailed", "i18n_key": "errorTocUpdateFailed"}, status_code=500)
        
        # After TOC update, delete associated files
        # Delete opus file if it exists
        opus_filename = f"{results_id}.opus"
        opus_file_id = await file_storage_backend.find_file_by_name(opus_filename, user_identifier, folder=folder)
        if opus_file_id:
            delete_success = await file_storage_backend.delete_file(opus_file_id, user_identifier, user_email)
            if not delete_success:
                await db.incr_stat("gdrive_error_delete", 1)
            # Invalidate file ID cache for deleted file
            cache_key = get_drive_file_id_cache_key(refresh_token, opus_filename) if not in_local_mode else f"{user_identifier}:{opus_filename}"
            drive_file_id_cache.pop(f"{cache_key}:{folder}" if folder else cache_key, None)

        # Delete json.gz results file
        json_filename = f"{results_id}.json.gz"
        json_file_id = await file_storage_backend.find_file_by_name(json_filename, user_identifier, folder=folder)
        if json_file_id:
            delete_success = await file_storage_backend.delete_file(json_file_id, user_identifier, user_email)
            if not delete_success:
                await db.incr_stat("gdrive_error_delete", 1)
        
        # Delete edits file if it exists
        edits_filename = f"{results_id}.edits.json.gz"
        edits_file_id = await file_storage_backend.find_file_by_name(edits_filename, user_identifier, folder=folder)
        if edits_file_id:
            delete_success = await file_storage_backend.delete_file(edits_file_id, user_identifier, user_email)
            if not delete_success:
                await db.incr_stat("gdrive_error_delete", 1)
        
        await change_index(refresh_token, user_email, folder, remove=[results_id])

        # The readable copy goes to Drive's trash, as a folder's contents do.
        if doc_id:
            try:
                await file_storage_backend.trash_item(doc_id, user_identifier)
            except Exception as e:
                logger.warning("Could not trash the readable doc %s: %r", doc_id, e)

        logging.info(f"{user_email}: Deleted file {results_id} from TOC and associated files")
        return JSONResponse({"success": True})
        
    except Exception as e:
        logging.error(f"Error deleting file: {e}")
        await db.incr_stat("gdrive_error_delete", 1)
        return JSONResponse({"error": "errorInternalServer", "i18n_key": "errorInternalServer"}, status_code=500)


def library_user(request: Request):
    """(refresh_token, user_email, user_identifier) for My files routes, or the 401 to answer."""
    refresh_token = get_refresh_token(request)
    user_email = get_user_email(request)
    if not in_local_mode and not refresh_token:
        return JSONResponse({"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401)
    if not user_email:
        return JSONResponse({"error": "errorUserEmailNotFound", "i18n_key": "errorUserEmailNotFound"}, status_code=401)
    return refresh_token, user_email, get_user_identifier(refresh_token, user_email)


FOLDER_NAME_MAX = 100


def clean_folder_name(name) -> Optional[str]:
    """A folder's name as given, trimmed; None when empty, too long, or a path."""
    name = (name or "").strip() if isinstance(name, str) else ""
    if not name or len(name) > FOLDER_NAME_MAX or "/" in name or "\\" in name or name in (".", ".."):
        return None
    return name


@app.get("/appdata/folders", dependencies=[Depends(require_google_login)])
async def list_library_folders(request: Request):
    """My files' folders: {top, folders: [{id, name, parent}]}, parent being the top
    folder's id for those directly in it."""
    user = library_user(request)
    if isinstance(user, JSONResponse):
        return user
    _, _, user_identifier = user
    top, folders = await user_folders(user_identifier, fresh=True)
    return JSONResponse({"top": top, "folders": folders})


@app.post("/appdata/folders", dependencies=[Depends(require_google_login)])
async def create_library_folder(request: Request):
    """A new folder: {name, parent} (the top folder when parent is absent)."""
    user = library_user(request)
    if isinstance(user, JSONResponse):
        return user
    _, user_email, user_identifier = user
    body = await request.json()
    name = clean_folder_name(body.get("name"))
    if not name:
        return JSONResponse({"error": "errorFolderName", "i18n_key": "errorFolderName"}, status_code=400)
    try:
        parent = await resolve_folder(user_identifier, body.get("parent"))
    except FolderNotFound:
        return folder_not_found_response()
    top, folders = await user_folders(user_identifier)
    parent_id = parent or top
    if any(f["parent"] == parent_id and f["name"] == name for f in folders):
        return JSONResponse({"error": "errorFolderExists", "i18n_key": "errorFolderExists"}, status_code=409)
    folder_id = await file_storage_backend.create_folder(name, parent_id, user_identifier)
    forget_folders(user_identifier)
    log_message(f"{user_email}: Made folder {name!r}")
    return JSONResponse({"id": folder_id, "name": name, "parent": parent_id}, status_code=201)


@app.post("/appdata/folders/{folder_id:path}/rename", dependencies=[Depends(require_google_login)])
async def rename_library_folder(folder_id: str, request: Request):
    user = library_user(request)
    if isinstance(user, JSONResponse):
        return user
    _, _, user_identifier = user
    name = clean_folder_name((await request.json()).get("name"))
    if not name:
        return JSONResponse({"error": "errorFolderName", "i18n_key": "errorFolderName"}, status_code=400)
    try:
        folder = await resolve_folder(user_identifier, folder_id)
    except FolderNotFound:
        return folder_not_found_response()
    if not folder:
        return JSONResponse({"error": "errorFolderTop", "i18n_key": "errorFolderTop"}, status_code=400)
    new_id = await file_storage_backend.rename_item(folder, name, user_identifier)
    forget_folders(user_identifier)
    return JSONResponse({"id": new_id, "name": name})


@app.delete("/appdata/folders/{folder_id:path}", dependencies=[Depends(require_google_login)])
async def delete_library_folder(folder_id: str, request: Request):
    """A folder and everything in it, to Drive's trash (kept there 30 days)."""
    user = library_user(request)
    if isinstance(user, JSONResponse):
        return user
    _, user_email, user_identifier = user
    try:
        folder = await resolve_folder(user_identifier, folder_id)
    except FolderNotFound:
        return folder_not_found_response()
    if not folder:
        return JSONResponse({"error": "errorFolderTop", "i18n_key": "errorFolderTop"}, status_code=400)
    await file_storage_backend.trash_item(folder, user_identifier)
    forget_folders(user_identifier)
    log_message(f"{user_email}: Moved a folder to the trash")
    return JSONResponse({"success": True})


# A transcript the user's own device made (the on-device model,
# web/transcription/local/), saved to their Drive like any other: multipart with
# `meta` (JSON: filename, language, duration_seconds, folder, origin, engine),
# `results` (the segments, gzipped JSON) and, when the user keeps the audio,
# `audio`. The audio is only converted for playback and stored in their Drive;
# it is not transcribed here, and no quota is used.
# The engines: the zipformer, and ivrit.ai's Turbo model as the Android app runs
# it (whisper.cpp, scripts/turbo_model.py's quantizations). Turbo's transcripts
# have speakers, labeled as ivrit's diarization labels them (shell/native/speakers).
# q4_0 is the size of phones with less than 8 GB (Turbo.variant).
# q5_1 is no longer offered, but phones on older builds may still report it.
LOCAL_ENGINES = {"zipformer2-66m-he", "whisper-turbo-he-q5_1", "whisper-turbo-he-q8_0", "whisper-turbo-he-q4_0"}
LOCAL_MAX_RESULTS = 40 * 1024 * 1024  # unpacked JSON; ~20 hours of speech
LOCAL_SPEAKER = re.compile(r"SPEAKER_\d{2}")


# How a transcript was made, as the device says (web/transcription/reader.js shows it):
# a flat object of short strings, numbers and booleans, kept as given; anything else
# is dropped. Shown to its owner only.
MADE_MAX_KEYS = 24
MADE_MAX_TEXT = 120


def checked_made(made) -> Optional[dict]:
    if not isinstance(made, dict):
        return None
    checked = {}
    for key, value in list(made.items())[:MADE_MAX_KEYS]:
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z]{1,32}", key):
            continue
        if isinstance(value, bool) or (isinstance(value, (int, float)) and math.isfinite(value)):
            checked[key] = value
        elif isinstance(value, str):
            checked[key] = value[:MADE_MAX_TEXT]
    return checked or None


def made_on_server(*, service: str, model: str, speakers: bool, seconds: float) -> dict:
    """How one of this server's jobs was made: where ("local": this server itself;
    "edges": Eliezer's own GPUs; "runpod"; "own": RunPod with the user's key), the
    model, what ran it, and whether speakers were told apart."""
    return {
        "where": "server",
        "service": service,
        "model": model,
        "runtime": "whisper.cpp" if service == "local" else "stable-ts on faster-whisper (CTranslate2)",
        "speakers": speakers,
        "seconds": round(seconds, 1),
    }


def checked_local_results(raw: bytes) -> Optional[list]:
    try:
        data = json.loads(gzip.decompress(raw)[: LOCAL_MAX_RESULTS + 1])
    except Exception:
        return None
    if not isinstance(data, list) or len(data) > 200_000:
        return None
    segments = []
    for s in data:
        if not isinstance(s, dict) or not isinstance(s.get("text"), str):
            return None
        try:
            start, end = float(s["start"]), float(s["end"])
        except (KeyError, TypeError, ValueError):
            return None
        words = []
        for w in s.get("words") or []:
            if isinstance(w, dict) and isinstance(w.get("word"), str):
                try:
                    words.append({"word": w["word"][:200], "start": float(w["start"]), "end": float(w["end"])})
                except (KeyError, TypeError, ValueError):
                    continue
        speakers = [x for x in s.get("speakers") or [] if isinstance(x, str) and LOCAL_SPEAKER.fullmatch(x)][:1]
        segments.append({"text": s["text"][:20000], "start": start, "end": max(start, end), "speakers": speakers, "words": words})
    return segments


@app.post("/appdata/local", dependencies=[Depends(require_google_login)])
async def save_local_transcript(request: Request):
    user = library_user(request)
    if isinstance(user, JSONResponse):
        return user
    refresh_token, user_email, user_identifier = user
    form = await request.form()
    try:
        meta = json.loads(form.get("meta") or "{}")
    except ValueError:
        meta = None
    results_file = form.get("results")
    if not isinstance(meta, dict) or results_file is None or meta.get("engine") not in LOCAL_ENGINES:
        return JSONResponse({"error": "errorLocalSaveFailed", "i18n_key": "errorLocalSaveFailed"}, status_code=400)
    results = checked_local_results(await results_file.read())
    if results is None:
        return JSONResponse({"error": "errorLocalSaveFailed", "i18n_key": "errorLocalSaveFailed"}, status_code=400)
    try:
        folder = await resolve_folder(user_identifier, meta.get("folder"))
    except FolderNotFound:
        return folder_not_found_response()
    filename = os.path.basename(str(meta.get("filename") or "recording"))[:255] or "recording"
    language = str(meta.get("language") or "he")[:8]
    try:
        duration = max(0.0, float(meta.get("duration_seconds") or 0))
    except (TypeError, ValueError):
        duration = 0.0
    origin = str(meta.get("origin") or "")[:20] or None

    work = tempfile.mkdtemp(prefix="local-")
    opus_path = None
    try:
        audio = form.get("audio")
        if audio is not None and hasattr(audio, "read"):
            source = os.path.join(work, "audio")
            with open(source, "wb") as f:
                while chunk := await audio.read(1024 * 1024):
                    f.write(chunk)
            opus_path = os.path.join(work, "audio.opus")
            if not await transcode_to_opus(source, opus_path, duration_hint=duration or None):
                opus_path = None
        results_id = await store_transcript(
            refresh_token=refresh_token,
            user_email=user_email,
            folder=folder,
            job_id=str(uuid.uuid4()),
            filename=filename,
            language=language,
            duration=duration,
            completed_at=datetime.now(),
            results=results,
            origin=origin,
            opus_path=opus_path,
            engine=meta["engine"],
            made=checked_made(meta.get("made")),
        )
    except DriveStorageFullError:
        return JSONResponse({"error": "errorDriveStorageFull", "i18n_key": "errorDriveStorageFull"}, status_code=507)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if not results_id:
        return JSONResponse({"error": "errorLocalSaveFailed", "i18n_key": "errorLocalSaveFailed"}, status_code=502)
    await db.incr_stat("local_transcripts", 1)
    await db.incr_stat("local_minutes", duration / 60.0)
    log_message(f"{user_email}: saved a transcript made on the device ({duration:.0f}s, {meta['engine']})")
    return JSONResponse({"results_id": results_id, "audio_saved": bool(opus_path)})


@app.post("/appdata/move", dependencies=[Depends(require_google_login)])
async def move_transcript(request: Request):
    """A transcript from one folder to another: {results_id, from, to} (absent means
    the top folder). Its files move in Drive, then its entry between the tocs."""
    user = library_user(request)
    if isinstance(user, JSONResponse):
        return user
    refresh_token, user_email, user_identifier = user
    body = await request.json()
    results_id = body.get("results_id")
    if not results_id:
        return JSONResponse({"error": "errorMissingResultsId", "i18n_key": "errorMissingResultsId"}, status_code=400)
    try:
        source = await resolve_folder(user_identifier, body.get("from"))
        target = await resolve_folder(user_identifier, body.get("to"))
    except FolderNotFound:
        return folder_not_found_response()
    if source == target:
        return JSONResponse({"success": True, "unchanged": True})
    top, _ = await user_folders(user_identifier)
    source_id, target_id = source or top, target or top

    # Both folders' locks, always in the same order, so two moves cannot deadlock.
    first, second = sorted([source or "", target or ""])
    async with get_toc_lock(user_email, first or None), get_toc_lock(user_email, second or None):
        source_toc = await download_toc(refresh_token, user_email=user_email, folder=source)
        entry = next((e for e in source_toc.get("entries", []) if e.get("results_id") == results_id), None)
        if not entry:
            return JSONResponse({"error": "errorFileNotInToc", "i18n_key": "errorFileNotInToc"}, status_code=404)
        for name in (f"{results_id}.json.gz", f"{results_id}.edits.json.gz", f"{results_id}.opus"):
            file_id = await file_storage_backend.find_file_by_name(name, user_identifier, folder=source)
            if file_id:
                await file_storage_backend.move_item(file_id, source_id, target_id, user_identifier)
        if entry.get("doc_id"):
            try:
                entry["doc_id"] = await file_storage_backend.move_item(entry["doc_id"], source_id, target_id, user_identifier)
            except Exception as e:
                logger.warning("Could not move the readable doc of %s: %r", results_id, e)
                entry.pop("doc_id", None)
        target_toc = await download_toc(refresh_token, user_email=user_email, folder=target)
        target_toc.setdefault("entries", []).append(entry)
        if not await upload_toc(refresh_token, target_toc, user_email=user_email, folder=target):
            return JSONResponse({"error": "errorTocUpdateFailed", "i18n_key": "errorTocUpdateFailed"}, status_code=500)
        source_toc["entries"] = [e for e in source_toc["entries"] if e.get("results_id") != results_id]
        if not await upload_toc(refresh_token, source_toc, user_email=user_email, folder=source):
            return JSONResponse({"error": "errorTocUpdateFailed", "i18n_key": "errorTocUpdateFailed"}, status_code=500)
    # Its search entry goes with it.
    moved, _ = await read_index(file_storage_backend, user_identifier, source)
    doc = moved["docs"].get(results_id)
    await change_index(refresh_token, user_email, source, remove=[results_id])
    if doc:
        await change_index(refresh_token, user_email, target, put={results_id: doc})
    # Streaming caches the audio's id by folder; the old one is stale now.
    drive_file_id_cache.clear()
    log_message(f"{user_email}: Moved {results_id} between folders")
    return JSONResponse({"success": True})


@app.get("/appdata/search/manifest", dependencies=[Depends(require_google_login)])
async def search_manifest(request: Request):
    """What there is to search: the folder tree, and each index ("shard": "top", a
    folder's id, or "clips") with its version, which changes when its content does;
    the app downloads only those it does not have."""
    user = library_user(request)
    if isinstance(user, JSONResponse):
        return user
    refresh_token, user_email, user_identifier = user
    top, folders = await user_folders(user_identifier, fresh=True)
    versions = {f["parent"]: f["version"] for f in await file_storage_backend.list_files(
        user_identifier, name=search_index.INDEX_NAME, anywhere=True)}
    shards = [{"shard": "top", "version": versions.get(top)}]
    shards += [{"shard": f["id"], "version": versions.get(f["id"])} for f in folders]
    if clips_storage_backend and await db.get_clips_to_drive(user_email):
        clips = await clips_storage_backend.list_files(user_identifier, name=search_index.INDEX_NAME)
        shards.append({"shard": "clips", "version": clips[0]["version"] if clips else None})
    return JSONResponse({"top": top, "folders": folders, "shards": shards}, headers={"Cache-Control": "no-store"})


@app.get("/appdata/search/index", dependencies=[Depends(require_google_login)])
async def search_index_shard(request: Request, shard: str = "top"):
    """One index, gzipped, caught up first; X-Pending says how many entries are still
    being made (ask again for the rest)."""
    user = library_user(request)
    if isinstance(user, JSONResponse):
        return user
    refresh_token, user_email, user_identifier = user
    if shard == "clips":
        if not clips_storage_backend:
            return JSONResponse({"error": "errorFolderNotFound", "i18n_key": "errorFolderNotFound"}, status_code=404)
        data, pending = await reconcile_clips_index(refresh_token, user_email)
    else:
        try:
            folder = await resolve_folder(user_identifier, None if shard == "top" else shard)
        except FolderNotFound:
            return folder_not_found_response()
        data, pending = await reconcile_index(refresh_token, user_email, folder)
    from fastapi.responses import Response
    return Response(content=data, media_type="application/gzip",
                    headers={"X-Pending": str(pending), "Cache-Control": "no-store", "Access-Control-Expose-Headers": "X-Pending"})


@app.get("/appdata/clips/{clip_id}", dependencies=[Depends(require_google_login)])
async def read_clip(clip_id: str, request: Request):
    """A clip from the clips folder ({id, title, text, created_at, origin, ...}), for a
    search result whose message is not on this device."""
    user = library_user(request)
    if isinstance(user, JSONResponse):
        return user
    _, _, user_identifier = user
    if not clips_storage_backend:
        return JSONResponse({"error": "errorResultsNotFound", "i18n_key": "errorResultsNotFound"}, status_code=404)
    name = f"{hashlib.sha256(clip_id.encode()).hexdigest()[:32]}.json.gz"
    file_id = await clips_storage_backend.find_file_by_name(name, user_identifier)
    raw = await clips_storage_backend.download_file_bytes(file_id, user_identifier) if file_id else None
    if not raw:
        return JSONResponse({"error": "errorResultsNotFound", "i18n_key": "errorResultsNotFound"}, status_code=404)
    return JSONResponse(json.loads(gzip.decompress(raw)), headers={"Cache-Control": "no-store"})


@app.get("/appdata/data-dir", dependencies=[Depends(require_google_login)])
async def get_data_dir(request: Request):
    """Return the resolved path to the user's local data directory. Only available in local mode."""
    if not in_local_mode:
        return JSONResponse({"error": "Only available in local mode"}, status_code=403)

    user_email = get_user_email(request)
    if not user_email:
        return JSONResponse({"error": "errorUserEmailNotFound", "i18n_key": "errorUserEmailNotFound"}, status_code=401)

    refresh_token = get_refresh_token(request)
    user_identifier = get_user_identifier(refresh_token=refresh_token, user_email=user_email)

    user_dir_str = await file_storage_backend.ensure_folder(user_identifier)
    user_dir = Path(user_dir_str).resolve()

    path = str(user_dir)
    # On WSL, convert to a Windows path so users can paste it into Explorer
    if sys.platform == "linux":
        try:
            path = subprocess.check_output(["wslpath", "-w", path], text=True).strip()
        except FileNotFoundError:
            pass  # Not WSL, keep the Linux path

    return JSONResponse({"path": path})


@app.post("/appdata/share", dependencies=[Depends(require_google_login)])
async def share_transcript(request: Request, folder: Optional[str] = None):
    """A transcript in My files shared with ivrit.ai (shared_files.py): {results_id,
    rights_confirmed}. Its audio, transcript and edits are copied to ivrit.ai's
    storage as they are (nothing is transcribed again), and its entry keeps the link's
    code. The user's own copy stays theirs, apart from the copy."""
    user = library_user(request)
    if isinstance(user, JSONResponse):
        return user
    refresh_token, user_email, user_identifier = user
    body = await request.json()
    refused = shared_files.upload_refusal(user_email, body.get("rights_confirmed") is True)
    if refused:
        return refused
    results_id = body.get("results_id")
    if not isinstance(results_id, str) or not results_id:
        return JSONResponse({"error": "errorMissingResultsId", "i18n_key": "errorMissingResultsId"}, status_code=400)
    try:
        folder = await resolve_folder(user_identifier, folder)
    except FolderNotFound:
        return folder_not_found_response()

    async def read(name):
        file_id = await file_storage_backend.find_file_by_name(name, user_identifier, folder=folder)
        return await file_storage_backend.download_file_bytes(file_id, user_identifier) if file_id else None

    async with get_toc_lock(user_email, folder):
        toc_data = await download_toc(refresh_token, user_email=user_email, folder=folder)
        entries = (toc_data or {}).get("entries") or []
        entry = next((e for e in entries if e.get("results_id") == results_id), None)
        if entry is None:
            return JSONResponse({"error": "errorFileNotInToc", "i18n_key": "errorFileNotInToc"}, status_code=404)
        if entry.get("shared_code"):
            return JSONResponse({"error": "errorAlreadyShared", "i18n_key": "errorAlreadyShared",
                                 "code": entry["shared_code"]}, status_code=409)
        duration = float(entry.get("duration_seconds") or 0)
        too_long = shared_files.too_long(duration)
        if too_long:
            return JSONResponse(too_long, status_code=too_long["status_code"])
        transcript = await read(f"{results_id}.json.gz")
        audio = await read(f"{results_id}.opus")
        if not transcript or not audio:
            key = "errorShareNoAudio" if transcript else "errorShareNoTranscript"
            return JSONResponse({"error": key, "i18n_key": key}, status_code=404)
        results = json.loads(gzip.decompress(transcript)).get("results") or []
        edits = await read(f"{results_id}.edits.json.gz")
        try:
            overlay = shared_files.checked_overlay(json.loads(gzip.decompress(edits)) if edits else {}, len(results))
        except ValueError as e:
            logger.warning("%s: the edits of %s cannot be shared: %s", user_email, results_id, e)
            return JSONResponse({"error": "errorEditsInvalid", "i18n_key": "errorEditsInvalid"}, status_code=400)
        work = tempfile.mkdtemp(prefix="share-")
        try:
            opus_path = os.path.join(work, "audio.opus")
            with open(opus_path, "wb") as f:
                f.write(audio)
            del audio
            code = await shared_files.create_shared(
                db, email=user_email, filename=entry.get("source_filename") or "recording",
                language=entry.get("language") or "he", duration=duration, origin="drive", opus_path=opus_path,
                results=results, overlay=overlay, rights_confirmed_at=int(time.time()),
            )
        except Exception as e:
            logger.error("%s: sharing %s failed: %r", user_email, results_id, e)
            return JSONResponse({"error": "errorServerBusy", "i18n_key": "errorServerBusy"}, status_code=503)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        entry["shared_code"] = code
        if not await upload_toc(refresh_token, toc_data, user_email=user_email, folder=folder):
            # Shared all the same; only the entry does not show it yet.
            logger.error("%s: shared %s as %s, but its entry was not updated", user_email, results_id, code)
    log_message(f"{user_email}: shared transcript {results_id} as {code}")
    return JSONResponse({"code": code})


@app.get("/login")
async def login(request: Request):
    google_analytics_tag = os.environ.get("GOOGLE_ANALYTICS_TAG", "")
    response = templates.TemplateResponse("login.html", {
        "request": request,
        "google_analytics_tag": google_analytics_tag
    })
    response.headers["ETag"] = f'"{backend_version}"'
    response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response

@app.get("/authorize")
async def authorize(request: Request):
    """Redirect to Google OAuth"""
    if in_local_mode:
        raise HTTPException(status_code=400, detail="OAuth not available in local mode")

    # Generate state parameter for security
    state = secrets.token_urlsafe(32)

    # Build Google OAuth URL using v2 endpoints
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": GOOGLE_REDIRECT_URI,
        # Request identity scopes + Drive AppData for storing results
        "scope": " ".join(REQUIRED_OAUTH_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state
    }
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"
    
    response = RedirectResponse(url=auth_url)
    auth_cookies.write_oauth_state(response, state)
    return response

async def runpod_account_get(api_key: str, path: str):
    """GET one of REST v2's account answers (billing/balance, account/limits): (HTTP
    status, JSON body), or (None, None) when RunPod could not be reached."""
    if in_local_mode:
        raise RuntimeError("RunPod endpoint functions are not available in local mode")
    try:
        timeout = aiohttp.ClientTimeout(total=10.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            headers = {"Authorization": f"Bearer {api_key}"}
            async with session.get(f"{RUNPOD_V2_URL}/{path}", headers=headers) as response:
                if response.status >= 400:
                    error_body = await response.text()
                    logger.error(f"Error reading RunPod {path}: HTTP {response.status}: {error_body[:2000]}")
                    return response.status, None
                return response.status, await response.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
        logger.error(f"Error reading RunPod {path}: {e!r}")
        return None, None


async def get_max_serverless_concurrency(api_key: str) -> Optional[float]:
    """The account's cap on the sum of its endpoints' max workers (REST v2 account/limits'
    serverlessWorkers), math.inf when it has none, None when it cannot be read
    (organizations answer 403)."""
    status, data = await runpod_account_get(api_key, "account/limits")
    limit = (data or {}).get("serverlessWorkers") if status == 200 else None
    if not isinstance(limit, dict):
        return None
    max_concurrency = math.inf if limit.get("limit") is None else limit["limit"]
    log_message(f"Max serverless concurrency: {max_concurrency}")
    return max_concurrency

async def list_runpod_endpoints(api_key: str) -> Optional[list]:
    """List all serverless endpoints using REST API v2"""
    if in_local_mode:
        raise RuntimeError("RunPod endpoint functions are not available in local mode")
    try:
        timeout = aiohttp.ClientTimeout(total=10.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"{RUNPOD_V2_URL}/serverless",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
            ) as response:
                if response.status >= 400:
                    error_body = await response.text()
                    logger.error(f"Error listing endpoints: HTTP {response.status}: {error_body[:2000]}")
                    return None

                data = await response.json()
                return data["endpoints"]

    except aiohttp.ClientError as e:
        logger.error(f"Error listing endpoints: {e}")
        return None

async def get_runpod_template(api_key: str, template_id: str) -> Optional[dict]:
    """Fetch a serverless template using REST API v2"""
    if in_local_mode:
        raise RuntimeError("RunPod endpoint functions are not available in local mode")
    try:
        timeout = aiohttp.ClientTimeout(total=10.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"{RUNPOD_V2_URL}/templates/{template_id}",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
            ) as response:
                if response.status >= 400:
                    error_body = await response.text()
                    logger.error(f"Error fetching template {template_id}: HTTP {response.status}: {error_body[:2000]}")
                    raise_if_missing_scope(response.status, error_body)
                    return None

                return await response.json()

    except aiohttp.ClientError as e:
        logger.error(f"Error fetching template {template_id}: {e}")
        return None

async def get_current_worker_usage(api_key: str) -> Optional[int]:
    """Get current worker usage by summing max workers across all endpoints"""
    endpoints = await list_runpod_endpoints(api_key)
    if endpoints is None:
        return None

    total_workers = sum(endpoint["workers"]["max"] for endpoint in endpoints)
    log_message(f"Current total worker usage across {len(endpoints)} endpoints: {total_workers}")

    for endpoint in endpoints:
        log_message(f"Endpoint {endpoint['name']}: workersMax={endpoint['workers']['max']}")

    return total_workers

async def check_runpod_balance(api_key: str) -> Optional[dict]:
    """The account's balance (REST v2 billing/balance) and hourly spend against its limit
    (account/limits, None where it cannot be read): {clientBalance, billingMode,
    currentSpendPerHr, spendLimit}. An organization with no billing account of its own
    (404) has clientBalance None. None when the key cannot read the balance at all."""
    status, balance = await runpod_account_get(api_key, "billing/balance")
    if status == 404:
        balance = {"balanceAmount": None, "billingMode": None}
    elif status != 200 or not isinstance(balance, dict):
        return None
    status, limits = await runpod_account_get(api_key, "account/limits")
    spend = (limits or {}).get("spendRate") if status == 200 else None
    spend = spend if isinstance(spend, dict) else {}
    return {
        "clientBalance": balance.get("balanceAmount"),
        "billingMode": balance.get("billingMode"),
        "currentSpendPerHr": spend.get("current"),
        "spendLimit": spend.get("limit"),
    }

async def find_runpod_endpoint(api_key: str) -> Optional[dict]:
    """Find the autogenerated endpoint using REST API v2"""
    endpoints = await list_runpod_endpoints(api_key)
    if endpoints is None:
        return None

    # Look for endpoints matching the pattern autogenerated-endpoint-transcribe-ivrit-ai-*
    pattern_regex = r"autogenerated-endpoint-transcribe-ivrit-ai-\d{8}"
    for endpoint in endpoints:
        log_message(f"Endpoint: {endpoint['name']}")
        if re.match(pattern_regex, endpoint["name"]):
            log_message(f"Found endpoint: {endpoint['id']} ({endpoint['name']}) with image {endpoint['image']}")
            return {
                "id": endpoint["id"],
                "name": endpoint["name"],
                "image": endpoint["image"],
                "pools": endpoint["gpu"]["pools"],
                "flashboot": endpoint["flashboot"],
                "workers_max": endpoint["workers"]["max"]
            }

    logger.warning("No autogenerated endpoints found")
    return None

async def delete_runpod_endpoint(api_key: str, endpoint_id: str) -> bool:
    """Delete an endpoint using REST API v2"""
    if in_local_mode:
        raise RuntimeError("RunPod endpoint functions are not available in local mode")
    try:
        timeout = aiohttp.ClientTimeout(total=30.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.delete(
                f"{RUNPOD_V2_URL}/serverless/{endpoint_id}",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
            ) as response:
                if response.status >= 400:
                    error_body = await response.text()
                    logger.error(f"Error deleting endpoint {endpoint_id}: HTTP {response.status}: {error_body[:2000]}")
                    return False

                log_message(f"Successfully deleted endpoint: {endpoint_id}")
                return True

    except aiohttp.ClientError as e:
        logger.error(f"Error deleting endpoint {endpoint_id}: {e}")
        return False

async def update_runpod_endpoint_workers(api_key: str, endpoint_id: str, workers_max: int) -> bool:
    """Set an endpoint's max workers using REST API v2 (min workers and idle timeout are kept)"""
    if in_local_mode:
        raise RuntimeError("RunPod endpoint functions are not available in local mode")
    try:
        timeout = aiohttp.ClientTimeout(total=30.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.patch(
                f"{RUNPOD_V2_URL}/serverless/{endpoint_id}",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                json={"workers": {"max": workers_max}}
            ) as response:
                if response.status >= 400:
                    error_body = await response.text()
                    logger.error(f"Error updating workers for endpoint {endpoint_id}: HTTP {response.status}: {error_body[:2000]}")
                    raise_if_missing_scope(response.status, error_body)
                    return False

                return True

    except aiohttp.ClientError as e:
        logger.error(f"Error updating workers for endpoint {endpoint_id}: {e}")
        return False

async def wait_for_endpoint_unpaused(api_key: str, endpoint_id: str) -> bool:
    """
    Poll until RunPod's job gateway stops rejecting an endpoint as paused, which lags the REST
    raise of max workers (measured 19-31 s on 2026-10-06). The probe is a /run POST with an
    empty body: 409 (ENDPOINT_PAUSED) while paused, 400 (unparseable JSON) once the endpoint
    accepts work. It never queues a job (a JSON body, even {}, would). Returns False on timeout.
    """
    deadline = time.monotonic() + RUNPOD_UNPAUSE_TIMEOUT_SECONDS
    timeout = aiohttp.ClientTimeout(total=10.0)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while time.monotonic() < deadline:
            try:
                async with session.post(
                    f"{RUNPOD_JOBS_URL}/{endpoint_id}/run",
                    headers={"Authorization": f"Bearer {api_key}"}
                ) as response:
                    if response.status != 409:
                        return True
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.warning(f"Readiness probe for endpoint {endpoint_id} failed, retrying: {e}")
            await asyncio.sleep(RUNPOD_UNPAUSE_POLL_SECONDS)

    logger.error(f"Endpoint {endpoint_id} still paused after {RUNPOD_UNPAUSE_TIMEOUT_SECONDS} s")
    return False

async def compute_endpoint_workers_max(api_key: str, own_workers_max: int) -> int:
    """
    Compute max workers for the autogenerated endpoint from the account's free concurrency.
    own_workers_max is the endpoint's current max, which counts as free. Returns 0 when nothing is available.
    """
    # Get maximum concurrency and current usage
    max_concurrency = await get_max_serverless_concurrency(api_key)
    current_usage = await get_current_worker_usage(api_key)

    if max_concurrency is None or current_usage is None:
        logger.warning("Failed to fetch concurrency limits, using default workersMax=2")
        return 2

    # Calculate available workers
    available_workers = max_concurrency - (current_usage - own_workers_max)

    # Check if no workers are available
    if available_workers <= 0:
        logger.error(f"No workers available: max={max_concurrency}, current={current_usage}, own={own_workers_max}, available={available_workers}")
        return 0

    workers_max = min(available_workers, RUNPOD_ENDPOINT_WORKERS_CAP)
    log_message(f"Concurrency calculation: max={max_concurrency}, current={current_usage}, own={own_workers_max}, available={available_workers}, setting workersMax={workers_max}")
    return workers_max

async def create_runpod_endpoint(api_key: str, template_id: str) -> Optional[dict]:
    """Create a new autogenerated endpoint using REST API v2 with dynamic worker limits"""
    if in_local_mode:
        raise RuntimeError("RunPod endpoint functions are not available in local mode")

    # Generate date-based name
    current_date = datetime.now().strftime("%Y%m%d")
    endpoint_name = f"autogenerated-endpoint-transcribe-ivrit-ai-{current_date}"

    # The endpoint doesn't exist yet, so it holds no workers of its own
    workers_max = await compute_endpoint_workers_max(api_key, 0)
    if workers_max == 0:
        return None

    endpoint_data = {
        "name": endpoint_name,
        "type": "QUEUE",
        "templateId": template_id,
        "gpu": {"pools": RUNPOD_GPU_POOLS, "count": 1},
        "flashboot": "FLASHBOOT",
        "scaling": {"type": "QUEUE_DELAY", "queueDelay": 4},
        "workers": {"min": 0, "max": workers_max, "idleTimeout": 5},
        "timeout": EXECUTION_TIMEOUT_MS
    }

    try:
        timeout = aiohttp.ClientTimeout(total=30.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{RUNPOD_V2_URL}/serverless",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                json=endpoint_data
            ) as response:
                if response.status >= 400:
                    error_body = await response.text()
                    logger.error(f"Error creating autogenerated endpoint: HTTP {response.status}: {error_body[:2000]}")
                    raise_if_missing_scope(response.status, error_body)
                    return None

                result = await response.json()
                endpoint_id = result.get('id')
                
                log_message(f"Created autogenerated endpoint: {endpoint_id} ({endpoint_name})")
                return {
                    "id": endpoint_id,
                    "name": endpoint_name,
                    "status": result.get('status', 'N/A')
                }
            
    except aiohttp.ClientError as e:
        logger.error(f"Error creating autogenerated endpoint: {e}")
        return None

@app.get("/balance", dependencies=[Depends(require_google_login)])
async def get_balance(request: Request):
    """Get RunPod balance for the user's stored key"""
    # Block RunPod balance checks in local mode
    if in_local_mode:
        raise HTTPException(status_code=400, detail="RunPod balance check not available in local mode")

    runpod_token = get_session_runpod_token(request)
    if not runpod_token:
        return JSONResponse({"error": "errorMissingRunpodToken", "i18n_key": "errorMissingRunpodToken"}, status_code=400)
    
    balance_info = await check_runpod_balance(runpod_token)
    if balance_info is None:
        return JSONResponse({"error": "errorBalanceFetchFailed", "i18n_key": "errorBalanceFetchFailed"}, status_code=500)
    
    return JSONResponse(balance_info)

@app.get("/quota", dependencies=[Depends(require_google_login)])
async def get_quota(request: Request):
    """Get user's remaining quota"""
    user_email = get_user_email(request)
    
    if not user_email:
        return JSONResponse({"error": "errorUserNotFound", "i18n_key": "errorUserNotFound"}, status_code=400)
    
    if HUB_MODE:
        try:
            quota = await hub.client.quota(hub.owner_of(user_email))
        except Exception as e:
            logger.warning("Could not read %s's quota at the hub: %r", user_email, e)
            return JSONResponse({"error": "errorServerBusy", "i18n_key": "errorServerBusy"}, status_code=503)
        return JSONResponse({
            "remainingMinutes": quota["remaining_seconds"] / 60,
            "maxMinutesPerWeek": quota["cap_seconds"] / 60,
        })

    user_bucket = await get_user_quota(user_email)
    remaining_minutes = user_bucket.get_remaining_minutes()

    return JSONResponse({
        "remainingMinutes": remaining_minutes,
        "maxMinutesPerWeek": user_bucket.max_seconds / 60
    })


@app.get("/sw.js")
async def service_worker():
    """Serve the service worker from the root so its scope covers the whole app.

    Deliberately unauthenticated: require_google_login answers 401 once a session
    is gone, and a script response that is not the script fails worker
    registration. The file has no secrets.
    """
    # On the app's site, the app's own worker (receiving its pushes and shares).
    worker = app_site.WEB_DIR / "sw.js" if APP_SITE else BASE_PATH / "static" / "sw.js"
    return FileResponse(
        str(worker),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.post("/share-target")
async def share_target():
    """Catch a share the service worker did not intercept.

    The worker normally answers this and keeps the file; it only reaches the
    server if the worker is missing, in which case the file cannot be recovered
    and the best available outcome is landing the user in the app rather than on
    a 405 page.
    """
    return RedirectResponse(url="/", status_code=303)


@app.get("/push/config", dependencies=[Depends(require_google_login)])
async def get_push_config():
    """Tell the browser whether push is configured, and with which application server key."""
    return JSONResponse({"enabled": PUSH_ENABLED, "publicKey": VAPID_PUBLIC_KEY})


@app.post("/push/subscribe", dependencies=[Depends(require_google_login)])
async def push_subscribe(request: Request):
    """Store (or refresh) this browser's push subscription for the signed-in user."""
    user_email = get_user_email(request)
    if not user_email:
        return JSONResponse({"error": "errorUserNotFound", "i18n_key": "errorUserNotFound"}, status_code=400)

    body = await request.json()
    subscription = body.get("subscription") or {}
    keys = subscription.get("keys") or {}
    endpoint = subscription.get("endpoint")
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    lang = body.get("lang") or "he"

    if not endpoint or not p256dh or not auth:
        return JSONResponse({"error": "malformed push subscription"}, status_code=400)

    await db.save_push_subscription(endpoint, user_email, p256dh, auth, lang, int(time.time()))
    return JSONResponse({"success": True})


@app.post("/client_heartbeat")
async def client_heartbeat():
    """Receive heartbeat from client to prevent auto-shutdown in local mode."""
    global missed_heartbeat_count, heartbeat_received_this_period
    
    if not in_local_mode:
        return JSONResponse({"error": "Heartbeat only available in local mode"}, status_code=400)
    
    # Reset missed count and mark heartbeat as received
    missed_heartbeat_count = 0
    heartbeat_received_this_period = True
    
    return JSONResponse({"status": "ok"})

def history_axis(bucket_seconds: int, count: int, now: float) -> list:
    """Bucket start timestamps, oldest first, ending with the bucket containing now."""
    latest = int(now // bucket_seconds) * bucket_seconds
    return [latest - (count - 1 - i) * bucket_seconds for i in range(count)]


async def build_job_history(bucket_seconds: int, count: int, now: float) -> dict:
    axis = history_axis(bucket_seconds, count, now)
    slot = {ts: i for i, ts in enumerate(axis)}
    completed = [0] * count
    failed = [0] * count
    audio_hours = [0.0] * count
    transcribe_hours = [0.0] * count

    for row in await db.get_job_buckets(axis[0], bucket_seconds):
        i = slot.get(int(row["bucket"]))
        if i is None:
            continue
        if row["status"] == "completed":
            completed[i] += row["jobs"]
            audio_hours[i] += (row["audio_seconds"] or 0.0) / 3600.0
            transcribe_hours[i] += (row["transcribe_seconds"] or 0.0) / 3600.0
        else:
            failed[i] += row["jobs"]

    return {
        "buckets": axis,
        "completed": completed,
        "failed": failed,
        "audio_hours": audio_hours,
        "transcribe_hours": transcribe_hours,
    }


async def build_queue_history(now: float) -> dict:
    axis = history_axis(QUEUE_SAMPLE_BUCKET_SECONDS, HISTORY_QUEUE_BUCKETS, now)
    slot = {ts: i for i, ts in enumerate(axis)}
    series = {field: [0] * HISTORY_QUEUE_BUCKETS for field in QUEUE_DEPTH_FIELDS}

    for row in await db.get_queue_samples(axis[0]):
        i = slot.get(int(row["bucket_ts"]))
        if i is None:
            continue
        for field in QUEUE_DEPTH_FIELDS:
            series[field][i] = row[field] or 0

    return {"buckets": axis, "series": series}


async def build_private_vs_free(s: dict, now: float) -> dict:
    """Completed jobs and audio on users' own RunPod keys vs the free short/long queues."""
    free_types = (SHORT, LONG)
    since_launch = {
        "private": {
            "jobs": s.get(f"jobs_transcribed_{PRIVATE}", 0),
            "audio_hours": s.get(f"minutes_transcribed_{PRIVATE}", 0.0) / 60.0,
        },
        "free": {
            "jobs": sum(s.get(f"jobs_transcribed_{t}", 0) for t in free_types),
            "audio_hours": sum(s.get(f"minutes_transcribed_{t}", 0.0) for t in free_types) / 60.0,
        },
    }

    recent = {"private": {"jobs": 0, "audio_hours": 0.0}, "free": {"jobs": 0, "audio_hours": 0.0}}
    for row in await db.get_job_types(int(now - HISTORY_PRIVATE_VS_FREE_DAYS * 86400)):
        side = recent["private" if row["job_type"] == PRIVATE else "free"]
        side["jobs"] += row["jobs"]
        side["audio_hours"] += (row["audio_seconds"] or 0.0) / 3600.0

    return {
        "since_launch_ts": s.get("stats_since"),
        "since_launch": since_launch,
        "recent_days": HISTORY_PRIVATE_VS_FREE_DAYS,
        "recent": recent,
    }


@app.get("/stats")
async def get_stats(request: Request):
    """Application statistics, for anyone (web/nerds/, as transcribe.ivrit.ai's Stats
    for Nerds): counts, durations and histories only, never a user's files or names."""
    s = await db.get_stats()
    # Calculate current queued jobs by type
    queued_jobs = {SHORT: [], LONG: [], PRIVATE: []}
    for queue_type, queue_obj in queues.items():
        for job_desc in list(queue_obj.queue):
            queued_jobs[queue_type].append({
                "duration": job_desc.duration,
                "language": job_desc.language,
                "filename": job_desc.filename
            })

    # Calculate current running jobs by type
    running_jobs_stats = {SHORT: [], LONG: [], PRIVATE: []}
    for queue_type, running_dict in running_jobs.items():
        for job_id, job_desc in running_dict.items():
            running_jobs_stats[queue_type].append({
                "duration": job_desc.duration,
                "language": job_desc.language,
                "filename": job_desc.filename,
                "elapsed_time": time.time() - getattr(job_desc, 'transcribe_start_time', job_desc.utime)
            })

    # Calculate totals
    def format_duration(minutes):
        hours = int(minutes // 60)
        mins = int(minutes % 60)
        return f"{hours:02d}:{mins:02d}"

    # Calculate uptime
    uptime_seconds = time.time() - stats_app_start_time
    uptime_hours = int(uptime_seconds // 3600)
    uptime_days = uptime_hours // 24
    uptime_display = f"{uptime_days}d {uptime_hours % 24}h" if uptime_days > 0 else f"{uptime_hours}h"

    drive_errors = {k: s.get(f"gdrive_error_{k}", 0) for k in GDRIVE_ERROR_KINDS}

    transcoding_queued_jobs = list(transcoding_queue.queue)
    transcoding_running_snapshot = list(transcoding_running_jobs.values())
    now_ts = time.time()
    transcoding_running_elapsed = []
    for tj in transcoding_running_snapshot:
        start = getattr(tj, "transcode_start_time", None)
        transcoding_running_elapsed.append(now_ts - start if start else None)

    transcoding_stats = {
        "jobs": s.get("transcoding_jobs", 0),
        "total_gb": s.get("transcoding_total_gb", 0.0),
        "total_duration_seconds": s.get("transcoding_total_duration_seconds", 0.0),
        "total_duration_formatted": format_duration(s.get("transcoding_total_duration_seconds", 0.0) / 60.0 if s.get("transcoding_total_duration_seconds", 0.0) else 0),
        "queued_count": len(transcoding_queued_jobs),
        "queued_capacity": MAX_TRANSCODING_QUEUED_JOBS,
        "running_count": len(transcoding_running_snapshot),
        "running_capacity": MAX_PARALLEL_TRANSCODES,
        "running_max_elapsed_seconds": max((e for e in transcoding_running_elapsed if e is not None), default=0.0),
    }

    stats_data = {
        "uptime": uptime_display,
        "uptime_seconds": uptime_seconds,
        "queued_jobs": {
            "short": {
                "count": len(queued_jobs[SHORT]),
                "total_duration_minutes": sum(job["duration"] for job in queued_jobs[SHORT]) / 60.0
            },
            "long": {
                "count": len(queued_jobs[LONG]),
                "total_duration_minutes": sum(job["duration"] for job in queued_jobs[LONG]) / 60.0
            },
            "private": {
                "count": len(queued_jobs[PRIVATE]),
                "total_duration_minutes": sum(job["duration"] for job in queued_jobs[PRIVATE]) / 60.0
            }
        },
        "running_jobs": {
            "short": {
                "count": len(running_jobs_stats[SHORT]),
                "total_duration_minutes": sum(job["duration"] for job in running_jobs_stats[SHORT]) / 60.0
            },
            "long": {
                "count": len(running_jobs_stats[LONG]),
                "total_duration_minutes": sum(job["duration"] for job in running_jobs_stats[LONG]) / 60.0
            },
            "private": {
                "count": len(running_jobs_stats[PRIVATE]),
                "total_duration_minutes": sum(job["duration"] for job in running_jobs_stats[PRIVATE]) / 60.0
            }
        },
        "transcribed_since_launch": {
            "short": {
                "jobs_count": s.get(f"jobs_transcribed_{SHORT}", 0),
                "total_minutes": s.get(f"minutes_transcribed_{SHORT}", 0.0),
                "total_minutes_formatted": format_duration(s.get(f"minutes_transcribed_{SHORT}", 0.0))
            },
            "long": {
                "jobs_count": s.get(f"jobs_transcribed_{LONG}", 0),
                "total_minutes": s.get(f"minutes_transcribed_{LONG}", 0.0),
                "total_minutes_formatted": format_duration(s.get(f"minutes_transcribed_{LONG}", 0.0))
            },
            "private": {
                "jobs_count": s.get(f"jobs_transcribed_{PRIVATE}", 0),
                "total_minutes": s.get(f"minutes_transcribed_{PRIVATE}", 0.0),
                "total_minutes_formatted": format_duration(s.get(f"minutes_transcribed_{PRIVATE}", 0.0))
            },
            "total": {
                "jobs_count": s.get("total_jobs_started", 0),
                "total_minutes": s.get("total_minutes_processed", 0.0),
                "total_minutes_formatted": format_duration(s.get("total_minutes_processed", 0.0))
            }
        },
        "system_info": {
            "max_parallel_jobs": {
                "short": max_parallel_jobs[SHORT],
                "long": max_parallel_jobs[LONG],
                "private": max_parallel_jobs[PRIVATE]
            },
        },
        "transcoding": transcoding_stats,
        # Transcribed on the user's own phone and saved to their Drive (/appdata/local).
        "on_device": {
            "transcripts": s.get("local_transcripts", 0),
            "minutes": s.get("local_minutes", 0.0),
        },
        "private_vs_free": await build_private_vs_free(s, now_ts),
        "errors": {
            "google_drive": drive_errors,
            "quota_denied": s.get("quota_denied", 0),
            "job_timeouts": s.get("job_timeouts", 0),
            "job_timeouts_private": s.get("job_timeouts_private", 0)
        },
        "history": {
            "queue": await build_queue_history(now_ts),
            "jobs_hourly": await build_job_history(3600, HISTORY_HOURLY_BUCKETS, now_ts),
            "jobs_daily": await build_job_history(86400, HISTORY_DAILY_BUCKETS, now_ts),
            "language_days": HISTORY_LANGUAGE_DAYS,
            "languages": [
                {
                    "language": row["language"],
                    "jobs": row["jobs"],
                    "audio_hours": (row["audio_seconds"] or 0.0) / 3600.0,
                }
                for row in await db.get_job_languages(int(now_ts - HISTORY_LANGUAGE_DAYS * 86400))
            ],
        },
    }

    return JSONResponse(stats_data)

async def check_runpod_endpoint(runpod_token: str) -> dict:
    """
    Check for autogenerated endpoint, validate template ID, and recreate if needed.
    Returns a dictionary with action, endpoint info, and whether a wait is needed.
    """
    if in_local_mode:
        raise RuntimeError("RunPod endpoint functions are not available in local mode")
    try:
        # Get the required template ID from environment
        required_template_id = os.environ.get("RUNPOD_TEMPLATE_ID")
        if not required_template_id:
            return {"success": False, "error": "RUNPOD_TEMPLATE_ID environment variable not set"}

        # REST v2 resolves the template into the endpoint's container settings and does not
        # echo the template ID back, so up-to-dateness is judged on the settings themselves:
        # the template's image, plus the GPU pools the code wants. This also means GPU pool
        # changes propagate to existing endpoints, which a template ID comparison never did.
        template = await get_runpod_template(runpod_token, required_template_id)
        if template is None:
            return {"success": False, "error": "Failed to read the worker template"}
        required_image = template["image"]

        # Check if endpoint exists with full details
        endpoint_info = await find_runpod_endpoint(runpod_token)

        if endpoint_info:
            up_to_date = (
                endpoint_info["image"] == required_image
                and set(endpoint_info["pools"]) == set(RUNPOD_GPU_POOLS)
                # != "OFF" rather than == "FLASHBOOT": if RunPod upgrades an endpoint to
                # PRIORITY_FLASHBOOT, an exact match would delete/recreate it on every upload.
                and endpoint_info["flashboot"] != "OFF"
            )

            if up_to_date:
                # RunPod cuts max workers on idle endpoints (to 2 after 3 days, to 0 after 7),
                # and a paused endpoint (max=0) rejects every job. Raise it back up when we can.
                current_max = endpoint_info["workers_max"]
                if current_max < RUNPOD_ENDPOINT_WORKERS_CAP:
                    target_max = await compute_endpoint_workers_max(runpod_token, current_max)
                    if target_max > current_max:
                        try:
                            raised = await update_runpod_endpoint_workers(runpod_token, endpoint_info["id"], target_max)
                        except RunpodKeyMissingScope:
                            # Only a paused endpoint needs the raise; one with workers goes on without it.
                            if current_max == 0:
                                raise
                            raised = False
                        if raised:
                            log_message(f"Raised workers for endpoint {endpoint_info['id']}: {current_max} -> {target_max}")
                            if current_max == 0:
                                wait_start = time.monotonic()
                                if not await wait_for_endpoint_unpaused(runpod_token, endpoint_info["id"]):
                                    return {"success": False, "error": "Endpoint is still starting after being unpaused - please try again in a minute"}
                                log_message(f"Endpoint {endpoint_info['id']} accepting jobs {time.monotonic() - wait_start:.1f} s after unpausing")
                        elif current_max == 0:
                            return {"success": False, "error": "Failed to update endpoint workers"}
                        else:
                            # Still has workers, so it can take the job without the raise
                            logger.warning(f"Failed to raise workers for endpoint {endpoint_info['id']}: {current_max} -> {target_max}, continuing")
                    elif current_max == 0:
                        return {"success": False, "error": "Endpoint is paused and no workers are available - concurrency limit reached"}

                return {
                    "success": True,
                    "action": "up_to_date",
                    "endpoint_id": endpoint_info["id"],
                    "endpoint_name": endpoint_info["name"],
                    "needs_wait": False
                }
            else:
                # Endpoint config doesn't match - delete and recreate
                log_message(
                    f"Endpoint config mismatch: image={endpoint_info['image']} vs {required_image}, "
                    f"pools={endpoint_info['pools']} vs {RUNPOD_GPU_POOLS}, flashboot={endpoint_info['flashboot']}"
                )

                # Delete the existing endpoint
                delete_success = await delete_runpod_endpoint(runpod_token, endpoint_info["id"])
                if not delete_success:
                    log_message(f"Failed to delete endpoint {endpoint_info['id']}, but proceeding with creation")

                # Create new endpoint with correct configuration
                new_endpoint = await create_runpod_endpoint(runpod_token, required_template_id)

                if new_endpoint:
                    return {
                        "success": True,
                        "action": "updated",
                        "endpoint_id": new_endpoint["id"],
                        "endpoint_name": new_endpoint["name"],
                        "status": new_endpoint["status"],
                        "needs_wait": True
                    }
                else:
                    return {"success": False, "error": "Failed to create updated endpoint"}
        else:
            # No endpoint found - create a new one
            new_endpoint = await create_runpod_endpoint(runpod_token, required_template_id)
            
            if new_endpoint:
                return {
                    "success": True,
                    "action": "created",
                    "endpoint_id": new_endpoint["id"],
                    "endpoint_name": new_endpoint["name"],
                    "template_id": required_template_id,
                    "status": new_endpoint["status"],
                    "needs_wait": True
                }
            else:
                return {"success": False, "error": "Failed to create endpoint"}

    except RunpodKeyMissingScope as e:
        return {"success": False, "error": f"RunPod refused the key: {e}", "missing": e.missing}
    except Exception as e:
        logger.error(f"Error in check_runpod_endpoint: {e}")
        return {"success": False, "error": "Internal server error"}


@app.post("/runpod_key", dependencies=[Depends(require_google_login)])
async def save_runpod_key(request: Request):
    """Verify the user's RunPod key, store it encrypted on their Drive, and use it for this session."""
    if in_local_mode:
        raise HTTPException(status_code=400, detail="RunPod keys are not available in local mode")

    refresh_token = get_refresh_token(request)
    if not refresh_token:
        return JSONResponse({"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "errorInvalidJson", "i18n_key": "errorInvalidJson"}, status_code=400)

    runpod_token = (body.get("runpod_token") or "").strip()
    if not runpod_token:
        return JSONResponse({"error": "errorMissingRunpodToken", "i18n_key": "errorMissingRunpodToken"}, status_code=400)

    if await check_runpod_balance(runpod_token) is None:
        return JSONResponse(
            {"error": "errorRunpodKeyVerifyFailed", "i18n_key": "errorRunpodKeyVerifyFailed"}, status_code=400
        )

    endpoint_result = await check_runpod_endpoint(runpod_token)
    if not endpoint_result["success"]:
        log_message(f"{get_user_email(request)}: RunPod endpoint check failed: {endpoint_result.get('error', '')}")
        if endpoint_result.get("missing"):
            return runpod_missing_scope_response(endpoint_result["missing"])
        # The key already passed the balance check, so this is a RunPod or configuration
        # problem rather than a bad key; 5xx tells the cookie migration to retry later.
        # What went wrong is ours to read (the log), not the user's.
        return JSONResponse(
            {"error": "errorEndpointCheckFailed", "i18n_key": "errorEndpointCheckFailed"},
            status_code=502,
        )

    user_email = get_user_email(request)
    try:
        await runpod_key_store.save(refresh_token, runpod_token, user_email)
    except GoogleAPIError as exc:
        logger.error("Failed to store RunPod key on Drive for %s: %s", user_email, exc)
        return JSONResponse(
            {"error": "errorRunpodKeySaveFailed", "i18n_key": "errorRunpodKeySaveFailed"}, status_code=500
        )

    session = {**get_session(request), "runpod_token": runpod_token, "runpod_key_load_failed": False}
    log_message(f"{user_email}: Stored RunPod key")
    # A key saved again (a new one, or the same one with its permissions mended) starts afresh.
    await db.clear_runpod_refusal(user_email)
    response = JSONResponse(
        {**runpod_key_status(session), "refused": None, "needs_wait": endpoint_result["needs_wait"]}
    )
    auth_cookies.write_session(response, session)
    return response


@app.delete("/runpod_key", dependencies=[Depends(require_google_login)])
async def delete_runpod_key(request: Request):
    """Remove the user's stored RunPod key from their Drive and from this session."""
    if in_local_mode:
        raise HTTPException(status_code=400, detail="RunPod keys are not available in local mode")

    refresh_token = get_refresh_token(request)
    if not refresh_token:
        return JSONResponse({"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401)

    user_email = get_user_email(request)
    try:
        await runpod_key_store.delete(refresh_token, user_email)
    except GoogleAPIError as exc:
        logger.error("Failed to remove RunPod key from Drive for %s: %s", user_email, exc)
        return JSONResponse(
            {"error": "errorRunpodKeyRemoveFailed", "i18n_key": "errorRunpodKeyRemoveFailed"}, status_code=500
        )

    session = {**get_session(request), "runpod_token": "", "runpod_key_load_failed": False}
    log_message(f"{user_email}: Removed RunPod key")
    await db.clear_runpod_refusal(user_email)
    response = JSONResponse({**runpod_key_status(session), "refused": None})
    auth_cookies.write_session(response, session)
    return response


@app.get("/runpod_key/status", dependencies=[Depends(require_google_login)])
async def get_runpod_key_status(request: Request):
    """The RunPod key's status as it is now, refusal included: asked before an upload,
    since the page's copy predates any job that failed since."""
    session = get_session(request)
    return JSONResponse({**runpod_key_status(session), "refused": await runpod_key_refusal(session)})


# RunPod's keys are letters, digits, "_" and "-"; new ones start rpa_, older ones
# (still accepted) do not. Their length is not documented, so it is not checked.
RUNPOD_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
# What a RunPod answer's status says about the key check's call, beyond what each check reads.
RUNPOD_CHECK_REASONS = {None: "unreachable", 401: "rejected", 403: "forbidden", 404: "missing"}
# REST v2's 403 for a key without a permission names it: "this token does not grant
# billing:read". The key's Developer API section grants these, a row and Read or Write each.
RUNPOD_MISSING_SCOPE = re.compile(r"does not grant ([a-z]+):(read|write)")


def runpod_missing_scope(data) -> Optional[dict]:
    """The permission a REST v2 403 says the key lacks ({"scope", "access"}), or None."""
    detail = (data or {}).get("detail") if isinstance(data, dict) else None
    match = RUNPOD_MISSING_SCOPE.search(detail) if isinstance(detail, str) else None
    return {"scope": match.group(1), "access": match.group(2)} if match else None


class RunpodKeyMissingScope(Exception):
    """RunPod refused the user's key for a permission it lacks: trying again changes nothing."""

    def __init__(self, missing: dict):
        super().__init__(f"the key does not grant {missing['scope']}:{missing['access']}")
        self.missing = missing


def raise_if_missing_scope(status: int, body: str):
    """Raises RunpodKeyMissingScope for a REST v2 403 that names the permission the key lacks."""
    if status != 403:
        return
    try:
        missing = runpod_missing_scope(json.loads(body))
    except ValueError:
        return
    if missing:
        raise RunpodKeyMissingScope(missing)


def runpod_missing_scope_response(missing: dict) -> JSONResponse:
    """The key lacks a permission, named as the key's Developer API section shows it, and
    as {scope, access} for Settings to draw its box."""
    permission = f"{missing['scope'].capitalize()} ({missing['access'].capitalize()})"
    return JSONResponse(
        {"error": "errorRunpodKeyScope", "i18n_key": "errorRunpodKeyScope", "i18n_vars": {"permission": permission}, **missing},
        status_code=400,
    )


async def runpod_call(session: aiohttp.ClientSession, method: str, url: str, api_key: str, body: Optional[dict]):
    """One call to RunPod for the key check: (HTTP status, JSON body or None), or
    (None, None) when RunPod could not be reached."""
    try:
        async with session.request(
            method, url, headers={"Authorization": f"Bearer {api_key}"}, json=body
        ) as response:
            try:
                data = await response.json(content_type=None)
            except ValueError:
                data = None
            return response.status, data
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.warning(f"RunPod key check: {method} {url} failed: {e!r}")
        return None, None


async def diagnose_runpod_key(api_key: str) -> list:
    """What works and what does not with a RunPod key, as Settings' key check shows it:
    one entry a check, in order, each {"check", "state"} plus what it found, state "ok",
    "problem" (transcribing fails until it is fixed), "warning" (it works, with a catch)
    or "skipped" (an earlier problem leaves nothing to check). Reads only: nothing in
    the user's RunPod account is made, changed or queued. The job probe is the empty
    /run POST of wait_for_endpoint_unpaused, which never queues a job."""
    checks = []
    names = ["format", "accepted", "balance", "limits", "endpoints", "endpoint", "workers", "submit", "health"]

    def add(check: str, state: str, found: dict):
        checks.append({"check": check, "state": state, **found})

    def rest_skipped():
        for name in names[len(checks):]:
            add(name, "skipped", {})
        return checks

    if not RUNPOD_KEY_PATTERN.fullmatch(api_key):
        add("format", "problem", {})
        return rest_skipped()
    legacy = not api_key.startswith("rpa_")
    add("format", "warning" if legacy else "ok", {"reason": "legacy" if legacy else None})

    timeout = aiohttp.ClientTimeout(total=10.0)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        # REST v2's balance (scope billing:read): 401 is a key RunPod does not know, 403
        # one it knows that may not read billing, which saving a key here needs, 404 an
        # organization with no billing account of its own.
        status, data = await runpod_call(session, "GET", f"{RUNPOD_V2_URL}/billing/balance", api_key, None)
        if status is None:
            add("accepted", "warning", {"reason": "unreachable"})
            return rest_skipped()
        if status == 401:
            add("accepted", "problem", {"reason": "rejected"})
            return rest_skipped()
        if status not in (200, 403, 404):
            add("accepted", "warning", {"reason": "status", "status": status})
        else:
            add("accepted", "ok", {})

        balance = (data or {}).get("balanceAmount") if status == 200 else None
        if status == 403:
            missing = runpod_missing_scope(data)
            add("balance", "problem", {"reason": "scope", **missing} if missing else {"reason": "forbidden"})
        elif status == 404:
            add("balance", "ok", {"reason": "organization"})
        elif not isinstance(balance, (int, float)):
            add("balance", "skipped", {})
        elif (data or {}).get("billingMode") == "POSTPAID":
            # Invoiced: a low balance does not stop it.
            add("balance", "ok", {"balance": balance, "reason": "postpaid"})
        else:
            # A prepaid account at zero starts no workers: jobs wait in the queue for good.
            add("balance", "problem" if balance <= 0 else "warning" if balance < 1 else "ok", {"balance": balance})

        # The hourly spend cap a new worker is checked against (scope account:read).
        status, data = await runpod_call(session, "GET", f"{RUNPOD_V2_URL}/account/limits", api_key, None)
        spend = (data or {}).get("spendRate") if status == 200 else None
        missing = runpod_missing_scope(data) if status == 403 else None
        if missing:
            # Without it the server cannot size the endpoint's workers (it falls back to 2).
            add("limits", "warning", {"reason": "scope", **missing})
        elif not isinstance(spend, dict) or not isinstance(spend.get("current"), (int, float)):
            # An organization's limits are not available (403 with no permission named).
            add("limits", "skipped", {})
        elif isinstance(spend.get("limit"), (int, float)) and spend["current"] >= spend["limit"]:
            add("limits", "problem", {"current": spend["current"], "limit": spend["limit"], "reason": "spendRate"})
        else:
            add("limits", "ok", {"current": spend["current"], "limit": spend.get("limit"),
                                 "reason": None if isinstance(spend.get("limit"), (int, float)) else "unlimited"})

        status, data = await runpod_call(session, "GET", f"{RUNPOD_V2_URL}/serverless", api_key, None)
        if status != 200 or not isinstance((data or {}).get("endpoints"), list):
            missing = runpod_missing_scope(data) if status == 403 else None
            reason = RUNPOD_CHECK_REASONS.get(status, "status")
            found = {"reason": "scope", **missing} if missing else {"reason": reason}
            add("endpoints", "warning" if status is None else "problem", {**found, "status": status})
            return rest_skipped()
        add("endpoints", "ok", {"count": len(data["endpoints"])})

        # The one the server made in the user's account (find_runpod_endpoint's).
        ours = re.compile(r"autogenerated-endpoint-transcribe-ivrit-ai-\d{8}")
        endpoint = next((e for e in data["endpoints"] if ours.match(e.get("name") or "")), None)
        if endpoint is None:
            add("endpoint", "problem", {"reason": "missing"})
            return rest_skipped()
        template_id = os.environ.get("RUNPOD_TEMPLATE_ID")
        template = None
        missing = None
        if template_id:
            template_url = f"{RUNPOD_V2_URL}/templates/{template_id}"
            status, template = await runpod_call(session, "GET", template_url, api_key, None)
            # Each upload reads the template to keep the endpoint current: without it, refused.
            missing = runpod_missing_scope(template) if status == 403 else None
            if status != 200:
                template = None
        outdated = bool(template and template.get("image") and template["image"] != endpoint.get("image"))
        if missing:
            add("endpoint", "problem", {"name": endpoint.get("name"), "reason": "scope", **missing})
        else:
            add("endpoint", "warning" if outdated else "ok",
                {"name": endpoint.get("name"), "reason": "outdated" if outdated else None})

        workers_max = (endpoint.get("workers") or {}).get("max")
        paused = workers_max == 0
        add("workers", "warning" if paused else "ok", {"max": workers_max, "reason": "paused" if paused else None})

        jobs_url = f"{RUNPOD_JOBS_URL}/{endpoint['id']}"
        status, _ = await runpod_call(session, "POST", f"{jobs_url}/run", api_key, None)
        if status == 400:
            add("submit", "ok", {})
        elif status == 409:
            add("submit", "warning", {"reason": "paused"})
        else:
            # 403 from a key RunPod knows: its Serverless endpoints section allows nothing (the
            # Developer API alone sets endpoints up but sends no job), or the endpoint is
            # another account's or team's; 404: the gateway has no such endpoint.
            reason = RUNPOD_CHECK_REASONS.get(status, "status")
            add("submit", "warning" if status is None else "problem", {"reason": reason, "status": status})

        status, data = await runpod_call(session, "GET", f"{jobs_url}/health", api_key, None)
        if status == 403:
            # The job gateway (api.runpod.ai) is the key's Serverless endpoints section.
            add("health", "problem", {"reason": "forbidden", "status": status})
        elif status != 200 or not isinstance(data, dict):
            add("health", "warning", {"reason": "unreachable" if status is None else "status", "status": status})
        else:
            workers = data.get("workers") or {}
            jobs = data.get("jobs") or {}
            found = {
                "idle": workers.get("idle", 0), "running": workers.get("running", 0),
                "throttled": workers.get("throttled", 0), "unhealthy": workers.get("unhealthy", 0),
                "inQueue": jobs.get("inQueue", 0), "inProgress": jobs.get("inProgress", 0),
            }
            # Workers RunPod holds back for want of a free GPU, and none running: a job waits.
            waiting = found["throttled"] and not (found["idle"] or found["running"])
            add("health", "warning" if waiting or found["unhealthy"] else "ok",
                {**found, "reason": "throttled" if waiting else "unhealthy" if found["unhealthy"] else None})
    return checks


@app.post("/runpod_key/check", dependencies=[Depends(require_google_login)])
async def check_runpod_key(request: Request):
    """Settings' key check: what works and what does not with the saved RunPod key, or
    with one typed in and not saved yet (the body's runpod_token). The key itself is
    neither logged nor sent back."""
    if in_local_mode:
        raise HTTPException(status_code=400, detail="RunPod keys are not available in local mode")
    try:
        body = await request.json()
    except Exception:
        body = {}
    typed = ((body or {}).get("runpod_token") or "").strip() if isinstance(body, dict) else ""
    runpod_token = typed or get_session_runpod_token(request)
    if not runpod_token:
        return JSONResponse(
            {"error": "errorMissingRunpodToken", "i18n_key": "errorMissingRunpodToken"}, status_code=400
        )
    checks = await diagnose_runpod_key(runpod_token)
    log_message(
        f"{get_user_email(request)}: RunPod key check ({'typed' if typed else 'saved'}): "
        + ", ".join(f"{c['check']}={c['state']}" + (f"/{c['reason']}" if c.get("reason") else "") for c in checks)
    )
    return JSONResponse({"checks": checks})

@app.get("/login/authorized")
async def authorized(request: Request, code: str = None, state: str = None, error: str = None):
    """Handle Google OAuth callback"""
    if in_local_mode:
        raise HTTPException(status_code=400, detail="OAuth not available in local mode")
    
    if error:
        error_message = f"Access denied: {error}"
        response = templates.TemplateResponse("close_window.html", {"request": request, "success": False, "message": error_message})
        response.headers["ETag"] = f'"{backend_version}"'
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response
    
    if not code or not state:
        error_message = "Missing authorization code or state"
        response = templates.TemplateResponse("close_window.html", {"request": request, "success": False, "message": error_message})
        response.headers["ETag"] = f'"{backend_version}"'
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response
    
    # Verify state parameter
    expected_state = auth_cookies.read_oauth_state(request)
    if not expected_state or not secrets.compare_digest(state.encode(), expected_state.encode()):
        error_message = "Invalid state parameter"
        response = templates.TemplateResponse("close_window.html", {"request": request, "success": False, "message": error_message})
        response.headers["ETag"] = f'"{backend_version}"'
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    response = await complete_google_sign_in(request, code)
    auth_cookies.clear_oauth_state(response)
    return response


async def complete_google_sign_in(request: Request, code: str) -> Response:
    """Exchange the OAuth code, and on success answer with a new session cookie."""
    try:
        # Exchange code for access token using v2 endpoint
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": GOOGLE_CLIENT_ID,
                    "client_secret": GOOGLE_CLIENT_SECRET,
                    "redirect_uri": GOOGLE_REDIRECT_URI,
                    "grant_type": "authorization_code",
                }
            ) as token_response:
                token_data = await token_response.json()
                
                if "error" in token_data:
                    logger.error(
                        "Google token exchange failed: %s (%s)",
                        token_data.get("error"),
                        token_data.get("error_description"),
                    )
                    error_message = "Sign-in could not be completed. Please try again."
                    response = templates.TemplateResponse("close_window.html", {"request": request, "success": False, "message": error_message})
                    response.headers["ETag"] = f'"{backend_version}"'
                    response.headers["Cache-Control"] = "no-cache, must-revalidate"
                    return response
                
                # Validate that all required scopes were granted
                required_scopes = set(REQUIRED_OAUTH_SCOPES)
                granted_scopes_str = token_data.get("scope", "")
                granted_scopes = set(granted_scopes_str.split())
                
                # Check if all required scopes are present in granted scopes
                missing_scopes = required_scopes - granted_scopes
                if missing_scopes:
                    logger.warning(f"User did not grant all required scopes. Missing: {missing_scopes}")
                    error_message = "errorDrivePermissionsRequired"
                    response = templates.TemplateResponse("close_window.html", {"request": request, "success": False, "message": error_message, "i18n_key": True})
                    response.headers["ETag"] = f'"{backend_version}"'
                    response.headers["Cache-Control"] = "no-cache, must-revalidate"
                    return response

                # prompt=consent should make Google return one every time; without it
                # there is no Drive access to put in the session.
                refresh_token = token_data.get("refresh_token")
                if not refresh_token:
                    logger.error("Google token exchange returned no refresh token")
                    error_message = "Sign-in could not be completed. Please try again."
                    response = templates.TemplateResponse(
                        "close_window.html", {"request": request, "success": False, "message": error_message}
                    )
                    response.headers["ETag"] = f'"{backend_version}"'
                    response.headers["Cache-Control"] = "no-cache, must-revalidate"
                    return response

                access_token = token_data["access_token"]
                
                # Get user info using v2 endpoint
                async with session.get(
                    "https://www.googleapis.com/oauth2/v2/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"}
                ) as user_response:
                    user_data = await user_response.json()
                    
                    user_email = user_data["email"]

                    # Load the user's stored RunPod key. A failure degrades to "no key"
                    # and is surfaced on the page, never blocking login.
                    try:
                        runpod_token = await runpod_key_store.load(refresh_token)
                        runpod_key_load_failed = False
                    except (GoogleAPIError, InvalidToken) as exc:
                        # InvalidToken has an empty str(), so log its repr.
                        logger.error("Failed to load stored RunPod key for %s: %r", user_email, exc)
                        runpod_token = ""
                        runpod_key_load_failed = True

                    await remember_drive_grant(user_email, refresh_token)
                    response = templates.TemplateResponse("close_window.html", {"request": request, "success": True})
                    auth_cookies.write_session(
                        response,
                        {
                            "user_email": user_email,
                            # The Google account itself, for the app's own session (/auth/session).
                            "google_sub": str(user_data.get("id") or ""),
                            # When, for the app's sessions made from this cookie (their auth_time).
                            "signed_in_at": int(time.time()),
                            "refresh_token": refresh_token,
                            "runpod_token": runpod_token,
                            "runpod_key_load_failed": runpod_key_load_failed,
                        },
                    )
                    response.headers["ETag"] = f'"{backend_version}"'
                    response.headers["Cache-Control"] = "no-cache, must-revalidate"
                    return response
            
    except Exception as e:
        logger.error("Google sign-in failed: %r", e)
        error_message = "Sign-in could not be completed. Please try again."
        response = templates.TemplateResponse("close_window.html", {"request": request, "success": False, "message": error_message})
        response.headers["ETag"] = f'"{backend_version}"'
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


@app.post("/account/delete")
async def delete_account_here(request: Request):
    """The account is being deleted (the app's Settings, before its inbox account
    goes): forget what this server keeps for it (quota, settings, the stored Drive
    access, browser push) and give up its Google access. The transcripts are the
    user's, in their Drive, and stay. Same-site only: the cookie is SameSite=Lax,
    and the app's session token is never sent by another site."""
    if in_local_mode:
        raise HTTPException(status_code=400, detail="Not available in local mode")
    session = get_session(request)
    email = session.get("user_email") if session else None
    sessions = getattr(app.state, "app_sessions", None)
    header = request.headers.get("authorization", "")
    if not email and sessions and header.startswith("Bearer "):
        try:
            email = sessions.verify(header[7:])["email"]
        except Exception:
            email = None
    if not email:
        return JSONResponse({"error": "not_signed_in"}, status_code=401)
    tokens = {t for t in (session.get("refresh_token") if session else None, await stored_refresh_token(email)) if t}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
        for token in tokens:
            try:
                async with http.post("https://oauth2.googleapis.com/revoke", data={"token": token}) as res:
                    if res.status not in (200, 400):  # 400: already revoked or expired
                        logger.warning("Revoking %s's Google access answered %s", email, res.status)
            except Exception as e:
                logger.warning("Could not revoke %s's Google access: %r", email, e)
    await db.delete_user(email)
    log_message(f"{email}: account deleted here")
    response = JSONResponse({"deleted": True})
    auth_cookies.clear_session(response)
    return response


@app.post("/logout")
async def logout():
    """Sign this browser out. Google access is not revoked, so other devices and running jobs keep Drive."""
    if in_local_mode:
        raise HTTPException(status_code=400, detail="Sign-out is not available in local mode")
    response = JSONResponse({"success": True})
    auth_cookies.clear_session(response)
    return response


if not in_local_mode:

    @app.exception_handler(GoogleAuthRevokedError)
    async def google_auth_revoked_handler(request: Request, exc: GoogleAuthRevokedError):
        """The user's Google refresh token is dead: end the session so the page goes to /login."""
        logger.warning("Google rejected the refresh token for %s, ending the session: %s", get_user_email(request), exc)
        response = JSONResponse(
            {"error": "errorNotAuthenticated", "i18n_key": "errorNotAuthenticated"}, status_code=401
        )
        auth_cookies.clear_session(response)
        return response


async def queue_transcoding_job(
    *,
    job_id: str,
    filename: str,
    user_email: str,
    input_path: str,
    file_size_bytes: int,
    estimated_duration: float,
    runpod_token: str,
    language: str,
    refresh_token: Optional[str],
    save_audio: bool,
) -> Optional[int]:
    """
    Create a transcoding job descriptor, queue it, initialize results,
    emit a transcoding_waiting event, and kick the transcoding scheduler.

    Returns the queue depth on success, or None if the queue is full.
    """
    transcoding_job = box.Box()
    transcoding_job.id = job_id
    transcoding_job.filename = filename
    transcoding_job.user_email = user_email
    transcoding_job.duration = estimated_duration
    transcoding_job.runpod_token = runpod_token
    transcoding_job.language = language
    transcoding_job.refresh_token = refresh_token
    transcoding_job.input_path = input_path
    transcoding_job.file_size_bytes = file_size_bytes
    transcoding_job.qtime = time.time()
    transcoding_job.save_audio = save_audio

    temp_files[job_id] = input_path

    try:
        async with transcoding_lock:
            queue_depth = transcoding_queue.qsize()
            transcoding_queue.put_nowait(transcoding_job)
    except queue.Full:
        cleanup_temp_file(job_id)
        return None

    job_results[job_id] = {"results": [], "completion_time": None}

    await emit_upload_event(
        job_id,
        "transcoding_waiting",
        {"job_id": job_id, "queue_depth": queue_depth, "filename": filename},
    )

    asyncio.create_task(submit_next_transcoding_task())

    return queue_depth


@app.post("/upload", dependencies=[Depends(require_google_login)])
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    language: Optional[str] = Form(None),
    save_audio: Optional[str] = Form(None),
    folder: Optional[str] = Form(None),
    origin: Optional[str] = Form(None),
    upload_id: Optional[str] = Form(None),
    shared: Optional[str] = Form(None),
    rights_confirmed: Optional[str] = Form(None),
):
    job_id = str(uuid.uuid4())
    user_email = get_user_email(request)
    # Shared with ivrit.ai (shared_files.py): kept in its storage, not the user's Drive.
    is_shared = str(shared).lower() == "true"
    
    log_message(f"{user_email}: Upload request started - job_id={job_id}, filename={file.filename if file else 'None'}, language={language}, save_audio={save_audio}")

    if in_hiatus_mode:
        log_message(f"{user_email}: Upload rejected - service in hiatus mode (job_id={job_id})")
        capture_event(job_id, "file-upload-hiatus-rejected", {"user": user_email})
        return JSONResponse({"error": "errorServiceUnavailable", "i18n_key": "errorServiceUnavailable"}, status_code=503)

    capture_event(job_id, "file-upload", {"user": user_email})

    if not file:
        log_message(f"{user_email}: No file provided (job_id={job_id})")
        return JSONResponse({"error": "errorNoFileSelected", "i18n_key": "errorNoFileSelected"}, status_code=200)

    if file.filename == "":
        log_message(f"{user_email}: Empty filename (job_id={job_id})")
        return JSONResponse({"error": "errorEmptyFilename", "i18n_key": "errorEmptyFilename"}, status_code=200)

    # Use original filename directly - it's only used for display in TOC, never for filesystem operations
    # Actual files use system-generated temp names and UUID-based names on Google Drive
    filename = file.filename

    content_length = None
    if "content-length" in request.headers:
        try:
            content_length = int(request.headers["content-length"])
        except (ValueError, TypeError):
            pass

    refresh_token = get_refresh_token(request)

    # The same upload again (a retry after a lost answer): the job it made already,
    # before anything else, so the first one's own limits do not refuse it.
    if upload_id and UPLOAD_ID.match(upload_id):
        earlier = await earlier_upload(user_email, upload_id)
        if earlier:
            log_message(f"{user_email}: Upload {upload_id} already made job {earlier}; not again")
            return Response(
                json.dumps({"type": "transcoding_complete", "job_id": earlier, "duplicate": True}) + "\n",
                media_type="application/x-ndjson")

    # A watched folder's upload while the account's saved RunPod key cannot be read:
    # refused, so the phone keeps the file and says why, rather than spending the
    # free time on what the user meant for their own key. 503, which phones from
    # before this retry later too.
    session = get_session(request)
    if origin == "watch" and session and session.get("runpod_key_load_failed"):
        log_message(f"{user_email}: Watched upload refused: the saved RunPod key cannot be read (job_id={job_id})")
        return JSONResponse({"error": "errorRunpodKeyUnreadable", "i18n_key": "errorRunpodKeyUnreadable"}, status_code=503)

    if is_shared:
        refused = shared_files.upload_refusal(user_email, str(rights_confirmed).lower() == "true")
        if refused:
            log_message(f"{user_email}: Shared upload refused (job_id={job_id})")
            return refused
        # A shared file's audio is always kept: it is what volunteers listen to.
        save_audio = "true"

    log_message(f"{user_email}: Validating upload metadata (job_id={job_id}, content_length={content_length})")
    metadata, error_response = await validate_upload_request_metadata(
        request,
        user_email=user_email,
        language=language,
        save_audio=save_audio,
        file_size=content_length,
        refresh_token=refresh_token,
        shared=is_shared,
    )
    if error_response:
        log_message(f"{user_email}: Upload validation failed (job_id={job_id})")
        return error_response

    if is_shared:
        job_shared[job_id] = int(time.time())
    else:
        # Where the finished transcript goes: a My files folder, or the top folder.
        try:
            destination = await resolve_folder(get_user_identifier(refresh_token, user_email), folder)
        except FolderNotFound:
            return folder_not_found_response()
        if destination:
            job_folders[job_id] = destination
    if origin in UPLOAD_ORIGINS:
        job_origins[job_id] = origin
    if upload_id and UPLOAD_ID.match(upload_id):
        recent_uploads[(user_email, upload_id)] = (job_id, time.time())
        job_upload_ids[job_id] = upload_id

    
    log_message(f"{user_email}: Upload metadata validated successfully (job_id={job_id})")

    lang_cfg = metadata["lang_cfg"]
    # A shared file runs on ivrit.ai's GPUs, never on the uploader's own RunPod key.
    runpod_token = "" if is_shared else metadata["normalized_runpod_token"]
    has_private_credentials = metadata["has_private_credentials"]
    max_file_size = metadata["max_file_size"]
    max_file_size_text = metadata["max_file_size_text"]
    save_audio_bool = metadata["save_audio_bool"]

    requested_lang = language  # safe after validation

    log_message(f"{user_email}: Creating temp file for upload (job_id={job_id})")
    # Create a temporary file
    temp_file = tempfile.NamedTemporaryFile(delete=False)
    temp_file_path = temp_file.name
    log_message(f"{user_email}: Temp file created (job_id={job_id}, path={temp_file_path})")

    try:
        # Read file content in chunks to avoid memory overload
        log_message(f"{user_email}: Starting file read (job_id={job_id})")
        total_size = 0
        with open(temp_file_path, 'wb') as f:
            while chunk := await file.read(UPLOAD_CHUNK_SIZE):
                total_size += len(chunk)
                if max_file_size is not None and total_size > max_file_size:
                    log_message(f"{user_email}: File too large (job_id={job_id}, size={total_size}, max={max_file_size})")
                    os.unlink(temp_file_path)
                    return JSONResponse({
                        "error": "errorFileTooLarge",
                        "i18n_key": "errorFileTooLarge",
                        "i18n_vars": {"size": max_file_size_text}
                    }, status_code=400)
                f.write(chunk)
        
        file_size = total_size
        metadata["file_size_bytes"] = total_size
        log_message(f"{user_email}: File read completed (job_id={job_id}, size={file_size} bytes)")
    except Exception as e:
        log_message(f"{user_email}: ERROR - File read failed (job_id={job_id}): {type(e).__name__}: {str(e)}")
        logger.exception(f"{user_email}: Full traceback for file read failure (job_id={job_id})")
        # Clean up temp file if it exists
        if os.path.exists(temp_file_path):
            os.unlink(temp_file_path)
        # The exception (paths, internals) is in the log above, never in the answer.
        return JSONResponse({
            "error": "errorUploadFailed",
            "i18n_key": "errorUploadFailed",
        }, status_code=200)

    # Estimate duration based on file size: 1 minute per 1MB (for transcoding progress only)
    estimated_duration = (file_size / (1024 * 1024)) * 60

    event_queue = asyncio.Queue()
    upload_event_streams[job_id] = event_queue

    log_message(f"{user_email}: Queueing transcoding job (job_id={job_id})")
    queue_depth = await queue_transcoding_job(
        job_id=job_id,
        filename=filename,
        user_email=user_email,
        input_path=temp_file_path,
        file_size_bytes=metadata.get("file_size_bytes", file_size),
        estimated_duration=estimated_duration,
        runpod_token=runpod_token,
        language=requested_lang,
        refresh_token=refresh_token,
        save_audio=save_audio_bool,
    )
    if queue_depth is None:
        log_message(
            f"{user_email}: ERROR - Transcoding queue full (job_id={job_id}, "
            f"queued={transcoding_queue.qsize()}/{MAX_TRANSCODING_QUEUED_JOBS}, "
            f"running={len(transcoding_running_jobs)}/{MAX_PARALLEL_TRANSCODES})"
        )
        return JSONResponse({"error": "errorServerBusy", "i18n_key": "errorServerBusy"}, status_code=503)

    log_message(f"{user_email}: Returning streaming response (job_id={job_id})")
    return StreamingResponse(
        upload_event_generator(job_id),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store"},
    )


async def get_youtube_video_info(url: str) -> Optional[dict]:
    """
    Fetch metadata for a YouTube video without downloading it.
    Returns the yt-dlp info dict (with 'duration', 'title', etc.) on success, None on error.
    """
    ydl_opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }

    def do_extract():
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(url, download=False)
        except Exception as e:
            log_message(f"yt-dlp info extraction failed for {url}: {type(e).__name__}: {e}")
            return None

    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, do_extract)


async def download_youtube_audio(url: str, output_path: str, job_id: str) -> Optional[dict]:
    """
    Download audio from a YouTube URL using yt-dlp.
    Returns the yt-dlp info dict on success, None on failure.
    Emits youtube_download_progress events via upload_event_streams.
    """
    loop = asyncio.get_event_loop()

    def progress_hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            if total > 0:
                percent = round((downloaded / total) * 100)
            else:
                percent = 0
            try:
                asyncio.run_coroutine_threadsafe(
                    emit_upload_event(job_id, "youtube_download_progress", {"progress_percent": percent}),
                    loop,
                )
            except Exception:
                pass

    ydl_opts = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "outtmpl": output_path + ".%(ext)s",
        "progress_hooks": [progress_hook],
        "quiet": True,
        "no_warnings": True,
    }

    def do_download():
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                return info
        except Exception as e:
            log_message(f"yt-dlp download failed for job {job_id}: {type(e).__name__}: {e}")
            return None

    info = await loop.run_in_executor(None, do_download)
    return info


@app.post("/upload/youtube", dependencies=[Depends(require_google_login)])
async def upload_youtube(request: Request):
    if not in_local_mode:
        return JSONResponse({"error": "YouTube upload is only available in local mode"}, status_code=404)

    job_id = str(uuid.uuid4())
    user_email = get_user_email(request)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "errorInvalidJson", "i18n_key": "errorInvalidJson"}, status_code=400)

    youtube_url = body.get("youtube_url", "").strip()
    language = body.get("language")
    save_audio = body.get("save_audio", "false")
    rights_confirmed = body.get("rights_confirmed", False)

    log_message(f"{user_email}: YouTube upload request started - job_id={job_id}, url={youtube_url}, language={language}")

    if in_hiatus_mode:
        return JSONResponse({"error": "errorServiceUnavailable", "i18n_key": "errorServiceUnavailable"}, status_code=503)

    if not rights_confirmed:
        return JSONResponse({"error": "errorYoutubeRightsNotConfirmed", "i18n_key": "errorYoutubeRightsNotConfirmed"}, status_code=400)

    if not youtube_url or not validate_youtube_url(youtube_url):
        return JSONResponse({"error": "errorInvalidYoutubeUrl", "i18n_key": "errorInvalidYoutubeUrl"}, status_code=400)

    refresh_token = get_refresh_token(request)

    metadata, error_response = await validate_upload_request_metadata(
        request,
        user_email=user_email,
        language=language,
        save_audio=save_audio,
        file_size=None,
        refresh_token=refresh_token,
        shared=False,
    )
    if error_response:
        return error_response

    runpod_token = metadata["normalized_runpod_token"]
    max_file_size = metadata["max_file_size"]
    max_file_size_text = metadata["max_file_size_text"]
    save_audio_bool = metadata["save_audio_bool"]
    requested_lang = language

    capture_event(job_id, "youtube-upload", {"user": user_email, "url": youtube_url})

    # --- Pre-download checks: fetch video info without downloading ---
    info = await get_youtube_video_info(youtube_url)
    if info is None:
        log_message(f"{user_email}: YouTube info extraction failed (job_id={job_id})")
        return JSONResponse({"error": "errorYoutubeDownloadFailed", "i18n_key": "errorYoutubeDownloadFailed"}, status_code=400)

    video_duration = info.get("duration") or 0

    # Check duration limit (mirrors queue_job check)
    max_duration_seconds = MAX_AUDIO_DURATION_IN_HOURS * 3600
    if video_duration > max_duration_seconds:
        log_message(f"{user_email}: YouTube video too long ({video_duration}s) (job_id={job_id})")
        return JSONResponse({
            "error": "errorFileTooLong",
            "i18n_key": "errorFileTooLong",
            "i18n_vars": {
                "maxHours": MAX_AUDIO_DURATION_IN_HOURS,
                "maxSeconds": f"{max_duration_seconds/3600:.1f}",
                "fileHours": f"{video_duration/3600:.1f}",
            },
        }, status_code=400)

    # Check credits before downloading (only when not using custom RunPod token)
    custom_runpod_credentials = bool(runpod_token)
    if not custom_runpod_credentials and video_duration > 0:
        user_bucket = await get_user_quota(user_email)
        eta_seconds = user_bucket.eta_to_credits(video_duration)

        if eta_seconds > 0:
            if eta_seconds == float('inf'):
                log_message(f"{user_email}: YouTube video too large for free service ({video_duration}s) (job_id={job_id})")
                return JSONResponse({
                    "error": "errorFileTooLargeForFreeService",
                    "i18n_key": "errorFileTooLargeForFreeService",
                }, status_code=429)
            else:
                wait_minutes = math.ceil(eta_seconds / 60)
                log_message(f"{user_email}: YouTube rate limited, wait {wait_minutes}min (job_id={job_id})")
                return JSONResponse({
                    "error": "errorRateLimitExceeded",
                    "i18n_key": "errorRateLimitExceeded",
                    "i18n_vars": {"minutes": wait_minutes},
                }, status_code=429)

    event_queue = asyncio.Queue()
    upload_event_streams[job_id] = event_queue

    async def youtube_download_and_queue():
        temp_file_path = None
        try:
            await emit_upload_event(job_id, "youtube_download_started", {"url": youtube_url})

            # Generate a unique path prefix without creating a file — yt-dlp
            # appends the real extension via %(ext)s, so a pre-existing empty
            # placeholder would confuse the file-resolution logic.
            temp_file_path = os.path.join(tempfile.gettempdir(), f"{job_id}.ytdl")

            dl_info = await download_youtube_audio(youtube_url, temp_file_path, job_id)
            if dl_info is None:
                await emit_upload_error(job_id, "errorYoutubeDownloadFailed")
                return

            # yt-dlp may write to the exact outtmpl path, or append a real
            # extension (e.g. .ytdl.webm).  Use glob to find whatever it created.
            candidates = sorted(
                [p for p in glob.glob(temp_file_path + "*") if os.path.getsize(p) > 0],
                key=os.path.getsize,
                reverse=True,
            )
            if not candidates:
                log_message(f"{user_email}: YouTube download produced no file (job_id={job_id})")
                await emit_upload_error(job_id, "errorYoutubeDownloadFailed")
                return
            actual_path = candidates[0]

            file_size = os.path.getsize(actual_path)
            if max_file_size is not None and file_size > max_file_size:
                await emit_upload_error(
                    job_id, "errorFileTooLarge",
                    i18n_vars={"size": max_file_size_text},
                )
                os.unlink(actual_path)
                return

            # Use title from pre-download info fetch
            video_title = info.get("title", "youtube_audio")
            filename = video_title + ".opus"

            await emit_upload_event(job_id, "youtube_download_complete", {"filename": filename})

            # Use pre-fetched duration if available, fall back to file-size estimate
            estimated_duration = video_duration if video_duration > 0 else (file_size / (1024 * 1024)) * 60

            queue_depth = await queue_transcoding_job(
                job_id=job_id,
                filename=filename,
                user_email=user_email,
                input_path=actual_path,
                file_size_bytes=file_size,
                estimated_duration=estimated_duration,
                runpod_token=runpod_token,
                language=requested_lang,
                refresh_token=refresh_token,
                save_audio=save_audio_bool,
            )
            if queue_depth is None:
                await emit_upload_error(job_id, "errorServerBusy", status_code=503)

        except Exception as e:
            log_message(f"{user_email}: YouTube upload error (job_id={job_id}): {type(e).__name__}: {e}")
            logger.exception(f"{user_email}: YouTube upload traceback (job_id={job_id})")
            # Clean up any files yt-dlp may have created
            if temp_file_path:
                for p in glob.glob(temp_file_path + "*"):
                    try:
                        os.unlink(p)
                    except Exception:
                        pass
            await emit_upload_error(job_id, "errorYoutubeDownloadFailed")

    asyncio.create_task(youtube_download_and_queue())

    return StreamingResponse(
        upload_event_generator(job_id),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store"},
    )


async def handle_transcoding(job_id: str):
    """
    Handle transcoding of an uploaded file to Opus format.
    After transcoding completes, queues the job for transcription.
    """
    if job_id not in transcoding_running_jobs:
        log_message(f"Transcoding job {job_id} not found in running jobs")
        return
    transcoding_job = transcoding_running_jobs[job_id]
    input_path = transcoding_job.input_path
    
    # Create output path for transcoded file
    output_path = input_path + ".opus"

    duration_hint_seconds = None
    try:
        if transcoding_job.duration:
            duration_hint_seconds = float(transcoding_job.duration)
    except Exception:
        duration_hint_seconds = None

    await emit_upload_event(
        job_id,
        "transcoding_started",
        {
            "filename": transcoding_job.filename,
            "file_size_bytes": transcoding_job.get("file_size_bytes"),
        },
    )

    async def progress_callback(progress_seconds: float, duration_hint_value: Optional[float] = None):
        duration_for_percent = duration_hint_value or duration_hint_seconds or transcoding_job.duration or 0
        percent = None
        if duration_for_percent and duration_for_percent > 0:
            percent = max(0.0, min(100.0, (progress_seconds / duration_for_percent) * 100.0))
        payload = {
            "progress_seconds": progress_seconds,
            "duration_seconds": duration_for_percent,
            "progress_percent": percent,
            "filename": transcoding_job.filename,
        }
        await emit_upload_event(job_id, "transcoding_progress", payload)
    
    try:
        success = await transcode_to_opus(
            input_path,
            output_path,
            progress_callback=progress_callback,
            duration_hint=duration_hint_seconds,
        )
        
        if not success:
            log_message(
                f"{transcoding_job.user_email}: Transcoding failed for job {job_id} "
                f"(filename={transcoding_job.filename!r}, duration_hint={duration_hint_seconds})"
            )
            await emit_upload_error(job_id, "errorTranscodingFailed")
            # Clean up
            if job_id in transcoding_running_jobs:
                del transcoding_running_jobs[job_id]
            cleanup_temp_file(job_id)
            if os.path.exists(output_path):
                os.unlink(output_path)
            return

        # Get duration from the generated Opus file before replacing the original
        duration = await get_media_duration(output_path, duration_hint=duration_hint_seconds)
        if duration is None:
            log_message(
                f"{transcoding_job.user_email}: Could not determine duration after transcoding "
                f"for job {job_id} (filename={transcoding_job.filename!r}); failing job"
            )
            await emit_upload_error(job_id, "errorTranscodingFailed")
            if job_id in transcoding_running_jobs:
                del transcoding_running_jobs[job_id]
            cleanup_temp_file(job_id)
            if os.path.exists(output_path):
                try:
                    os.unlink(output_path)
                except Exception:
                    pass
            return

        # Replace original file with transcoded file
        try:
            if os.path.exists(input_path):
                os.unlink(input_path)
            os.rename(output_path, input_path)
            temp_files[job_id] = input_path
        except Exception as e:
            log_message(f"Error replacing file after transcoding for job {job_id}: {str(e)}")
            await emit_upload_error(job_id, "errorInternalServer")
            if job_id in transcoding_running_jobs:
                del transcoding_running_jobs[job_id]
            cleanup_temp_file(job_id)
            if os.path.exists(output_path):
                os.unlink(output_path)
            return
        
        # Update the job with actual duration
        transcoding_job.duration = duration
        
        # Remove from running jobs
        if job_id in transcoding_running_jobs:
            del transcoding_running_jobs[job_id]
        
        # Queue the job for transcription
        queued, queue_info = await queue_job(
            job_id,
            transcoding_job.user_email,
            transcoding_job.filename,
            transcoding_job.duration,
            transcoding_job.runpod_token,
            transcoding_job.language,
            transcoding_job.refresh_token,
            transcoding_job.save_audio
        )
        
        if not queued:
            log_message(f"Failed to queue job {job_id} after transcoding")
            if isinstance(queue_info, dict):
                await emit_upload_event(job_id, "error", queue_info)
            cleanup_temp_file(job_id)
        else:
            await emit_upload_event(
                job_id,
                "queue_position",
                {
                    "queue_depth": queue_info.get("queue_depth"),
                    "job_type": queue_info.get("job_type"),
                    "filename": transcoding_job.filename,
                },
            )
            await emit_upload_event(
                job_id,
                "eta",
                {
                    "eta_seconds": queue_info.get("time_ahead_seconds"),
                    "eta_display": queue_info.get("time_ahead_display"),
                    "job_type": queue_info.get("job_type"),
                },
            )
            if queue_info.get("shared_code"):
                await emit_upload_event(job_id, "shared", {"code": queue_info["shared_code"]})
            await emit_upload_event(
                job_id,
                "transcoding_complete",
                {
                    "queue_depth": queue_info.get("queue_depth"),
                    "job_type": queue_info.get("job_type"),
                },
            )
            file_size_gb = 0.0
            if getattr(transcoding_job, "file_size_bytes", None):
                file_size_gb = transcoding_job.file_size_bytes / (1024 ** 3)
            await db.incr_stat("transcoding_jobs", 1)
            await db.incr_stat("transcoding_total_gb", file_size_gb)
            await db.incr_stat("transcoding_total_duration_seconds", duration)
        
    except Exception as e:
        log_message(
            f"{transcoding_job.user_email}: Error in transcoding task for job {job_id} "
            f"(filename={transcoding_job.filename!r}): {type(e).__name__}: {e}"
        )
        logger.exception(f"Full traceback for transcoding task failure (job_id={job_id})")
        try:
            await emit_upload_error(job_id, "errorTranscodingFailed")
        except Exception:
            pass
        # Clean up
        if job_id in transcoding_running_jobs:
            del transcoding_running_jobs[job_id]
        cleanup_temp_file(job_id)
        if os.path.exists(output_path):
            try:
                os.unlink(output_path)
            except:
                pass


def cleanup_temp_file(job_id):
    # The job carries its folder and origin by now (job_desc, the hub's spec).
    job_folders.pop(job_id, None)
    job_origins.pop(job_id, None)
    job_upload_ids.pop(job_id, None)
    job_shared.pop(job_id, None)
    if job_id in temp_files:
        temp_file_path = temp_files[job_id]
        try:
            os.unlink(temp_file_path)
        except Exception as e:
            log_message(f"Error deleting temporary file: {str(e)}")
        finally:
            del temp_files[job_id]


async def validate_upload_request_metadata(
    request: Request,
    *,
    user_email: Optional[str],
    language: Optional[str],
    save_audio: Optional[str],
    file_size: Optional[int],
    refresh_token: Optional[str],
    shared: bool,
) -> tuple[Optional[dict], Optional[JSONResponse]]:
    """Whether this upload may go ahead. A shared file (shared_files.py) goes to
    ivrit.ai's storage, so the checks of the user's own Drive do not apply to it;
    shared_files.upload_refusal checks its own."""
    if in_hiatus_mode:
        return None, JSONResponse({"error": "errorServiceUnavailable", "i18n_key": "errorServiceUnavailable"}, status_code=503)

    if not user_email:
        return None, JSONResponse({"error": "errorUserEmailNotFound", "i18n_key": "errorUserEmailNotFound"}, status_code=401)

    # The user chose to transcribe on their own devices only: their audio is not
    # transcribed here, whatever a client asks (except what they share with ivrit.ai).
    if not shared and await db.get_local_only(user_email):
        return None, JSONResponse({"error": "errorLocalOnly", "i18n_key": "errorLocalOnly"}, status_code=403)

    normalized_runpod_token = get_session_runpod_token(request)
    has_private_credentials = bool(normalized_runpod_token)

    # Determine batch limit for this user
    if has_private_credentials:
        user_batch_limit = MAX_BATCH_PRIVATE
    elif in_local_mode:
        user_batch_limit = MAX_BATCH_LOCAL
    else:
        user_batch_limit = free_batch_limit()

    # Count active transcription jobs
    active_job_count = await active_transcriptions(user_email)

    # Count active transcoding jobs (queued + running)
    transcoding_count = 0
    async with transcoding_lock:
        queued_depth = transcoding_queue.qsize()
        running_depth = len(transcoding_running_jobs)
        queue_is_full = transcoding_queue.full()
        for queued_job in list(transcoding_queue.queue):
            if queued_job.user_email == user_email:
                transcoding_count += 1
        for existing_job_id, existing_job in transcoding_running_jobs.items():
            if existing_job.user_email == user_email:
                transcoding_count += 1

    total_active = active_job_count + transcoding_count
    if total_active >= user_batch_limit:
        return None, JSONResponse({"error": "errorBatchLimitReached", "i18n_key": "errorBatchLimitReached"}, status_code=400)

    # Reached from /upload/precheck too, so the client learns the server is busy
    # before streaming the file body. The check at enqueue time remains
    # authoritative for whoever loses the race.
    if queue_is_full:
        log_message(
            f"{user_email}: ERROR - Transcoding queue full at validation "
            f"(queued={queued_depth}/{MAX_TRANSCODING_QUEUED_JOBS}, "
            f"running={running_depth}/{MAX_PARALLEL_TRANSCODES})"
        )
        return None, JSONResponse({"error": "errorServerBusy", "i18n_key": "errorServerBusy"}, status_code=503)

    if save_audio is None:
        return None, JSONResponse({"error": "errorMissingSaveAudio", "i18n_key": "errorMissingSaveAudio"}, status_code=400)

    if not shared:
        if not in_local_mode and not refresh_token:
            return None, JSONResponse({"error": "errorDriveNotConnected", "i18n_key": "errorDriveNotConnected"}, status_code=401)

        try:
            user_identifier = get_user_identifier(refresh_token=refresh_token, user_email=user_email)
            folder_id = await file_storage_backend.ensure_folder(user_identifier)
        except GoogleDriveError as exc:
            error_text = str(exc).lower()
            if "access_token_scope_insufficient" in error_text or "insufficientpermission" in error_text:
                return None, JSONResponse({"error": "errorDrivePermissionsInsufficient", "i18n_key": "errorDrivePermissionsInsufficient"}, status_code=403)
            logger.error("Drive folder validation failed for %s: %s", user_email, exc)
            return None, JSONResponse({"error": "errorDriveAccessFailed", "i18n_key": "errorDriveAccessFailed"}, status_code=500)

        if not folder_id:
            logger.warning("Drive folder not available during upload validation for %s", user_email)
            return None, JSONResponse({"error": "errorDriveUnavailable", "i18n_key": "errorDriveUnavailable"}, status_code=401)

        # Refuse before the GPU runs rather than after: a transcript we cannot store is
        # one the user paid for and never receives. None means "could not determine".
        available_bytes = await file_storage_backend.get_available_storage_bytes(user_identifier)
        if available_bytes is not None and available_bytes <= 0:
            await db.incr_stat("gdrive_error_storage_full_precheck", 1)
            log_message(f"{user_email}: ERROR - storage full, rejecting upload")
            return None, JSONResponse(
                {"error": "errorDriveStorageFull", "i18n_key": "errorDriveStorageFull"}, status_code=507
            )

    if not language:
        return None, JSONResponse({"error": "errorMissingLanguage", "i18n_key": "errorMissingLanguage"}, status_code=400)

    languages_cfg = APP_CONFIG["languages"]
    if language not in languages_cfg:
        return None, JSONResponse({"error": "errorUnsupportedLanguage", "i18n_key": "errorUnsupportedLanguage"}, status_code=400)

    lang_cfg = languages_cfg[language]

    if (not lang_cfg["general_availability"]) and (not has_private_credentials):
        return None, JSONResponse({"error": "errorLanguageRequiresPrivateKey", "i18n_key": "errorLanguageRequiresPrivateKey"}, status_code=400)

    # In local mode, no file size limits
    if in_local_mode:
        max_file_size = None
        max_file_size_text = "unlimited"
    else:
        max_file_size = MAX_FILE_SIZE
        max_file_size_text = "3GB"

    if file_size is not None and max_file_size is not None and file_size > max_file_size:
        return None, JSONResponse({
            "error": "errorFileTooLarge",
            "i18n_key": "errorFileTooLarge",
            "i18n_vars": {"size": max_file_size_text}
        }, status_code=400)

    save_audio_bool = str(save_audio).lower() == "true"

    # Check RunPod endpoint if the user has their own key (never set in local mode)
    if normalized_runpod_token:
        endpoint_result = await check_runpod_endpoint(normalized_runpod_token)
        if not endpoint_result["success"]:
            log_message(f"{user_email}: RunPod endpoint check failed before an upload: {endpoint_result.get('error', '')}")
            if endpoint_result.get("missing"):
                return None, runpod_missing_scope_response(endpoint_result["missing"])
            return None, JSONResponse({
                "error": "errorEndpointCheckFailed",
                "i18n_key": "errorEndpointCheckFailed",
            }, status_code=400)

        if endpoint_result.get("needs_wait", False):
            action = endpoint_result.get("action", "updated")
            if action == "created":
                i18n_key = "errorEndpointCreated"
            else:
                i18n_key = "errorEndpointUpdated"
            return None, JSONResponse({"error": i18n_key, "i18n_key": i18n_key}, status_code=400)

    metadata = {
        "lang_cfg": lang_cfg,
        "has_private_credentials": has_private_credentials,
        "max_file_size": max_file_size,
        "max_file_size_text": max_file_size_text,
        "save_audio_bool": save_audio_bool,
        "normalized_runpod_token": normalized_runpod_token,
    }

    return metadata, None


@app.post("/upload/precheck", dependencies=[Depends(require_google_login)])
async def precheck_upload(request: Request):
    user_email = get_user_email(request)
    if not user_email:
        return JSONResponse({"error": "User email not found"}, status_code=401)

    refresh_token = get_refresh_token(request)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "errorInvalidJson", "i18n_key": "errorInvalidJson"}, status_code=400)

    file_size_raw = body.get("file_size")
    if file_size_raw is None:
        return JSONResponse({"error": "errorMissingFileSize", "i18n_key": "errorMissingFileSize"}, status_code=400)

    try:
        file_size = int(file_size_raw)
        if file_size < 0:
            raise ValueError
    except (TypeError, ValueError):
        return JSONResponse({"error": "errorInvalidFileSize", "i18n_key": "errorInvalidFileSize"}, status_code=400)

    shared = body.get("shared") is True
    if shared:
        refused = shared_files.upload_refusal(user_email, body.get("rights_confirmed") is True)
        if refused:
            return refused

    metadata, error_response = await validate_upload_request_metadata(
        request,
        user_email=user_email,
        language=body.get("language"),
        save_audio="true" if shared else body.get("save_audio"),
        file_size=file_size,
        refresh_token=refresh_token,
        shared=shared,
    )
    if error_response:
        return error_response

    response_payload = {
        "ok": True,
        "max_file_size": metadata["max_file_size"],
        "max_file_size_text": metadata["max_file_size_text"],
        "has_private_credentials": metadata["has_private_credentials"],
    }
    return JSONResponse(response_payload)


def clean_some_unicode_from_text(text):
    chars_to_remove = "\u061C"  # Arabic letter mark
    chars_to_remove += "\u200B\u200C\u200D"  # Zero-width space, non-joiner, joiner
    chars_to_remove += "\u200E\u200F"  # LTR and RTL marks
    chars_to_remove += "\u202A\u202B\u202C\u202D\u202E"  # LTR/RTL embedding, pop, override
    chars_to_remove += "\u2066\u2067\u2068\u2069"  # Isolate controls
    chars_to_remove += "\uFEFF"  # Zero-width no-break space

    return text.translate({ord(c): None for c in chars_to_remove})


@app.get("/download/{job_id}")
async def download_file(job_id: str, request: Request):
    # In hub mode RunPod (or an edge) is given a link signed for the job; nobody else can fetch it.
    if HUB_MODE and not hub.media_token_valid(job_id, request.query_params.get("t")):
        return JSONResponse({"error": "File not found"}, status_code=404)
    if job_id not in temp_files:
        return JSONResponse({"error": "File not found"}, status_code=404)

    return FileResponse(temp_files[job_id])





async def process_segment(job_id, segment, duration):
    """Process a single segment and update job results"""
    # Convert segment to dict using dataclasses.asdict
    segment_dict = dataclasses.asdict(segment)
    
    # Clean text
    segment_dict['text'] = clean_some_unicode_from_text(segment.text)
    
    # Clean word text
    for word in segment_dict['words']:
        word['word'] = clean_some_unicode_from_text(word['word'])

    job_results[job_id]["results"].append(segment_dict)

    return True


async def record_unfinished_job(job_desc, status):
    """Record a job that never produced a transcript, so the history shows failures."""
    now = time.time()
    await db.record_job_event(
        ts=int(now),
        job_type=job_desc.job_type,
        language=job_desc.language,
        audio_seconds=job_desc.duration,
        transcribe_seconds=now - getattr(job_desc, "transcribe_start_time", now),
        status=status,
    )


def job_failure_reason(job_desc, error: Exception) -> str:
    """The i18n key for a transcription that raised error: the user's own RunPod key
    refused (RunPod's 401 or 403, which retrying never mends), else the general one."""
    if (
        job_desc.uses_custom_runpod
        and isinstance(error, aiohttp.ClientResponseError)
        and error.status in (401, 403)
    ):
        return "errorRunpodKeyRefused"
    return "errorTranscriptionFailed"


async def note_runpod_key_outcome(job_desc, delivered: bool, failure_reason: Optional[str]):
    """Remember a job on the user's own key that failed for the key's sake, so the next
    upload on that key is warned of; forget it once a job on the key succeeds. Never
    raises (transcribe_job's cleanup path)."""
    try:
        key_hash = runpod_key_hash(job_desc.runpod_token)
        if delivered:
            if await db.get_runpod_refusal(job_desc.user_email, key_hash):
                await db.clear_runpod_refusal(job_desc.user_email)
        elif failure_reason in RUNPOD_KEY_FAILURES:
            await db.set_runpod_refusal(job_desc.user_email, key_hash, failure_reason, int(time.time()))
    except Exception as e:
        logger.error(f"Could not note the RunPod key outcome of job {job_desc.id}: {e!r}")


async def handle_failed_job(job_desc, consumed_seconds, failure_reason):
    """Make good on a job that never delivered a transcript.

    Refunds the quota it consumed and records it in the user's own library, so a
    failure is visible after a reload instead of vanishing with the in-memory
    queue entry that was standing in for it. failure_reason is an i18n key naming
    a cause the user can act on, or None when there is nothing specific to say.

    Never raises: this runs from transcribe_job's cleanup path, where the job has
    already failed and there is nothing left to salvage by propagating.

    A shared file's quota comes back as any file's; its reason is kept with the
    file, not in the user's library.
    """
    # Zero for jobs on the user's own RunPod credentials, which never touch the
    # quota in the first place — there is nothing to give back to them. In hub mode
    # the hub charged the job, and refunds it when the credit comes back failed.
    if HUB_MODE:
        refunded = not job_desc.uses_custom_runpod
    elif consumed_seconds:
        try:
            # Re-read rather than reusing the bucket consume() was called on: it is
            # minutes stale by now and may have been replaced by a concurrent job.
            user_bucket = await get_user_quota(job_desc.user_email)
            user_bucket.refund(consumed_seconds)
            await db.save_quota(
                job_desc.user_email,
                user_bucket.seconds_remaining,
                user_bucket.last_update,
                user_bucket.max_seconds,
            )
            refunded = True
            log_message(
                f"{job_desc.user_email}: refunded {consumed_seconds/60:.1f} minutes for failed job {job_desc.id}. "
                f"Remaining: {user_bucket.get_remaining_minutes():.1f} minutes"
            )
        except Exception as e:
            refunded = False
            logger.error(f"Failed to refund quota for job {job_desc.id}: {e}")
    else:
        refunded = False

    if job_desc.get("shared_id"):
        await shared_files.job_failed(db, shared_id=job_desc.shared_id, reason=failure_reason)
        return

    toc_entry = {
        # A real id, so the entry can be dismissed through /appdata/delete like any
        # other. No results file will ever exist under it, which that path tolerates.
        "results_id": str(uuid.uuid4()),
        "job_id": job_desc.id,
        "source_filename": job_desc.filename,
        "language": job_desc.language,
        "duration_seconds": job_desc.duration,
        "completed_at": datetime.now().isoformat(),
        "status": "Failed",
        "quota_refunded": refunded,
        "failure_reason": failure_reason,
        "toc_version": os.environ.get("TOC_VER", "1.0"),
    }

    try:
        folder = job_desc.get("folder")
        toc_lock = get_toc_lock(job_desc.user_email, folder)
        async with toc_lock:
            toc_data = await download_toc(job_desc.refresh_token, user_email=job_desc.user_email, folder=folder)
            if "entries" not in toc_data:
                toc_data["entries"] = []
            toc_data["entries"].append(toc_entry)
            success = await upload_toc(job_desc.refresh_token, toc_data, user_email=job_desc.user_email, folder=folder)
            if not success:
                await db.incr_stat("gdrive_error_toc_upload", 1)
                logger.error(f"Failed to record failed job {job_desc.id} in TOC")
    except Exception as e:
        logger.error(f"Failed to record failed job {job_desc.id} in TOC: {e}")


async def notify_job_finished(job_desc, status, results_id, failure_reason):
    """Tell the user a job finished ("completed" or "failed"): in the app's inbox,
    and by web push to browsers registered with this server.

    Never raises: the job's outcome must not depend on a notification getting
    through. Both go out together, since transcribe_job only releases the job's
    queue slot once this returns. A shared file's job sends nothing: it is not a
    transcript of the uploader's own, and its state shows in "Shared by me".
    """
    if job_desc.get("shared_id"):
        return
    await asyncio.gather(
        notify_inbox(job_desc, status, results_id, failure_reason),
        push_job_finished(job_desc, status, results_id),
    )


# The inbox message's words, by the transcript's language: whoever transcribes
# Hebrew or Yiddish reads Hebrew here.
INBOX_TEXT = {
    "he": {"completed": "התמלול מוכן", "failed": "התמלול לא הצליח"},
    "en": {"completed": "Transcript ready", "failed": "Transcription failed"},
}
# Why it failed, under the file's name: as the app says it on the failed file
# (web/transcription/strings.js). A reason not here leaves the name alone.
INBOX_FAILURE_TEXT = {
    "he": {
        "errorRunpodKeyRefused": "RunPod דחה את התמלול עם המפתח שלך: למפתח אין הרשאה לשלוח עבודות (ב-RunPod, בקטע Serverless endpoints של המפתח, אפשרו Read ו-Write), או שהוא בוטל. בדקו אותו בהגדרות, או הסירו אותו כדי לתמלל דרך ivrit.ai.",
        "errorRunpodEndpointNotFound": "לא נמצא endpoint בחשבון ה-RunPod שלך. בדקו את מפתח ה-RunPod בהגדרות.",
        "errorDriveStorageFull": "ה-Google Drive שלך מלא, ולכן לא ניתן לשמור את התמלול. פנו מקום ונסו שוב.",
        "errorMediaLost": "הקובץ לא נשמר אצלנו עד שהגיע תורו. שלחו אותו שוב.",
        "errorTranscriptionFailed": "שירות התמלול לא הצליח לעבד את הקובץ. נסו לשלוח אותו שוב.",
        "errorTranscriptionTimeout": "התמלול נמשך זמן רב מדי והופסק. נסו לשלוח את הקובץ שוב.",
        "errorTranscriptSaveFailed": "התמלול הסתיים, אבל לא ניתן היה לשמור אותו ב-Google Drive. נסו לשלוח את הקובץ שוב.",
    },
    "en": {
        "errorRunpodKeyRefused": "RunPod refused the job with your key: it isn't allowed to send jobs (in RunPod, allow Read and Write in the key's Serverless endpoints section), or it was revoked. Check it in Settings, or remove it to transcribe through ivrit.ai.",
        "errorRunpodEndpointNotFound": "No endpoint was found in your RunPod account. Check your RunPod key in Settings.",
        "errorDriveStorageFull": "Your Google Drive is full, so the transcript cannot be saved. Please free up space and try again.",
        "errorMediaLost": "The file was lost before its turn came. Please send it again.",
        "errorTranscriptionFailed": "The transcription service could not process this file. Please send it again.",
        "errorTranscriptionTimeout": "Transcription took too long and was stopped. Please send the file again.",
        "errorTranscriptSaveFailed": "The transcript was ready but could not be saved to your Google Drive. Please send the file again.",
    },
}


async def notify_inbox(job_desc, status, results_id, failure_reason):
    """A message in the user's inbox, through Communicator, that opens the
    transcript (or, on a failure, the folder it was going to, or Settings' RunPod
    section when the user's own key is to blame), with why it failed under the
    file's name. Deduped by job, so a retry after a restart sends nothing more."""
    if not COMMUNICATOR_SOURCE_KEY or not APP_SITE:
        return
    lang = "he" if (job_desc.get("language") or "he") in ("he", "yi") else "en"
    folder = job_desc.get("folder")
    base = os.environ.get("BASE_URL", "").rstrip("/")
    if not base:
        url = None
    elif status == "completed" and results_id:
        url = f"{base}/#t/{quote(results_id, safe='')}" + (f"?f={quote(folder, safe='')}" if folder else "")
    elif failure_reason in RUNPOD_KEY_FAILURES:
        url = f"{base}/#settings/runpod"
    else:
        url = f"{base}/#f/{quote(folder, safe='')}" if folder else f"{base}/#transcribe"
    message = {
        "email": job_desc.user_email,
        "title": INBOX_TEXT[lang].get(status, INBOX_TEXT[lang]["failed"]),
        "body": "\n".join(
            filter(None, [job_desc.get("filename"), INBOX_FAILURE_TEXT[lang].get(failure_reason or "")])
        ) or None,
        "url": url,
        "kind": f"transcript-{status}",
        "lang": lang,
        "dedupe_key": f"job:{job_desc.id}:{status}",
    }
    try:
        timeout = aiohttp.ClientTimeout(total=PUSH_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{app_site.communicator_url()}/api/source/v1/accounts/messages",
                json=message,
                headers={"authorization": f"Bearer {COMMUNICATOR_SOURCE_KEY}"},
            ) as res:
                # 404: no inbox account for this address (never opened the app).
                if res.status not in (202, 404):
                    logger.error(f"Inbox message for job {job_desc.id} refused: {res.status} {await res.text()}")
    except Exception as e:
        logger.error(f"Inbox message for job {job_desc.id} failed: {e!r}")


async def push_job_finished(job_desc, status, results_id):
    """Web push to the browsers registered with this server (transcribe.ivrit.ai's
    way, unused by the app). The service worker renders the text, so the payload
    carries only data plus the language the subscription was registered with."""
    if not PUSH_ENABLED:
        return

    try:
        subscriptions = await db.get_push_subscriptions(job_desc.user_email)
    except Exception as e:
        logger.error(f"Failed to load push subscriptions for {job_desc.user_email}: {e}")
        return

    async def push_one(sub):
        expired = False
        try:
            await webpush_async(
                subscription_info={
                    "endpoint": sub["endpoint"],
                    "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
                },
                data=json.dumps(
                    {
                        "status": status,
                        "filename": job_desc.filename,
                        "resultsId": results_id,
                        "lang": sub["lang"],
                    }
                ),
                vapid_private_key=VAPID_PRIVATE_KEY,
                # pywebpush fills in "aud" and "exp" on the dict it is handed, so
                # each call needs its own or the second push carries the first
                # push service's audience.
                vapid_claims={"sub": VAPID_SUBJECT},
                ttl=PUSH_TTL_SECONDS,
                # This is awaited on the job's completion path, and pywebpush
                # otherwise defaults to a 10000 second timeout.
                timeout=aiohttp.ClientTimeout(total=PUSH_TIMEOUT_SECONDS),
            )
        except WebPushException as e:
            # webpush_async attaches an aiohttp response, which reports .status.
            # 404 and 410 mean the push service considers this one gone for good.
            # 403 means it was created with a VAPID key pair we no longer hold;
            # the browser rebuilds it on the user's next visit either way.
            expired = e.response is not None and e.response.status in (403, 404, 410)
            if not expired:
                logger.error(f"Push notification failed for {job_desc.user_email}: {e}")
        except Exception as e:
            logger.error(f"Push notification failed for {job_desc.user_email}: {e}")

        if not expired:
            return
        try:
            await db.delete_push_subscription(sub["endpoint"], job_desc.user_email)
            log_message(f"{job_desc.user_email}: dropped expired push subscription")
        except Exception as e:
            logger.error(f"Failed to drop expired push subscription for {job_desc.user_email}: {e}")

    # In parallel, for the same reason as notify_job_finished.
    await asyncio.gather(*(push_one(sub) for sub in subscriptions))


async def store_transcript(*, refresh_token, user_email, folder, job_id, filename, language, duration,
                           completed_at, results, origin=None, opus_path=None, engine=None, made) -> Optional[str]:
    """A finished transcript into the user's Drive (My files): its results file, its
    audio (an opus file, when kept), its readable Doc, its entry in the folder's
    list, and its search index entry. Returns its results id, or None when the
    results file could not be written. Raises when the list could not be updated
    (DriveStorageFullError when Drive is full). For the server's own jobs and for
    transcripts made on the user's device (POST /appdata/local)."""
    toc_version = os.environ.get("TOC_VER", "1.0")
    completed_at_iso = completed_at.isoformat()
    results_id = str(uuid.uuid4())

    # Metadata AND results in one file, so the list can be rebuilt from the files.
    full_payload = {
        "results_id": results_id,
        "job_id": job_id,
        "source_filename": filename,
        "language": language,
        "duration_seconds": duration,
        "completed_at": completed_at_iso,
        "toc_version": toc_version,
        "results": results,
    }
    if engine:
        full_payload["engine"] = engine
    # How it was made (the reader's "How it was made"): with the results, not the list.
    if made:
        full_payload["made"] = made
    # The results file first, before the list refers to it.
    file_data = gzip.compress(json.dumps(full_payload).encode("utf-8"))
    user_identifier = get_user_identifier(refresh_token=refresh_token, user_email=user_email)
    upload_success = await file_storage_backend.upload_file(
        f"{results_id}.json.gz", file_data, "application/gzip", user_identifier, user_email, folder=folder,
    )
    if not upload_success:
        await db.incr_stat("gdrive_error_audio_upload", 1)
        logger.error(f"Failed to upload results file for {job_id}, skipping TOC update")
        return None

    if opus_path:
        try:
            if os.path.exists(opus_path):
                with open(opus_path, "rb") as f:
                    opus_data = f.read()
                opus_filename = f"{results_id}.opus"
                if await file_storage_backend.upload_file(
                    opus_filename, opus_data, "audio/opus", user_identifier, user_email, folder=folder,
                ):
                    log_message(f"{user_email}: Uploaded opus file for {job_id} as {opus_filename}")
                else:
                    await db.incr_stat("gdrive_error_audio_upload", 1)
                    logger.warning(f"Failed to upload opus file for {job_id}, but continuing")
            else:
                logger.warning(f"Opus file not found for {job_id} at {opus_path}, skipping audio upload")
        except Exception as e:
            logger.error(f"Error uploading opus file for {job_id}: {e}")

    toc_entry = {
        "results_id": results_id,
        "job_id": job_id,
        "source_filename": filename,
        "language": language,
        "duration_seconds": duration,
        "completed_at": completed_at_iso,
        "status": "Ready",
        "toc_version": toc_version,
    }
    if origin:
        toc_entry["origin"] = origin
    if engine:
        toc_entry["engine"] = engine
    # The readable copy, beside the JSON (never holding the transcript back).
    doc_id = await write_readable_doc(refresh_token, user_email, folder, toc_entry, results)
    if doc_id:
        toc_entry["doc_id"] = doc_id

    async with get_toc_lock(user_email, folder):
        toc_data = await download_toc(refresh_token, user_email=user_email, folder=folder)
        toc_data.setdefault("entries", []).append(toc_entry)
        if not await upload_toc(refresh_token, toc_data, user_email=user_email, folder=folder):
            await db.incr_stat("gdrive_error_toc_upload", 1)
            raise Exception("Failed to upload TOC")

    log_message(f"{user_email}: Uploaded transcription to TOC (results_id: {results_id})")
    asyncio.create_task(index_transcript(refresh_token, user_email, folder, toc_entry, results, None))
    return results_id


def media_url(job_id: str) -> str:
    """Where RunPod (or an edge) fetches the job's file: /download, signed in hub mode."""
    url = urljoin(os.environ["BASE_URL"], f"/download/{job_id}")
    return url + "?t=" + hub.media_token(job_id) if HUB_MODE else url


async def transcribe_job(job_desc, hub_entry=None):
    """Transcribe one job and save it to the user's Drive. In hub mode hub_entry is the
    credit it runs under: its pool says whether RunPod or Eliezer's edges run it, the
    RunPod job id is recorded there (so a restarted server can reattach), and the
    outcome is left in job_desc.outcome for the hub."""
    job_id = job_desc.id
    consumed_seconds = 0
    transcript_delivered = False
    failure_reason = None
    # Stopped by the stop signal: the job is not over, it moves to the next server.
    moved = False

    try:
        log_message(f"{job_desc.user_email}: beginning transcription of {job_desc}, file name={job_desc.filename}")

        temp_file_path = temp_files.get(job_id)
        duration = job_desc.duration
        # Fresh: a job can run again (granted anew after a restart).
        job_results[job_id] = {"results": [], "completion_time": None}

        if job_desc.get("shared_id") and not (temp_file_path and os.path.exists(temp_file_path)):
            # A shared file's audio outlives this server's temporary copy: back from
            # the bucket, for /download (RunPod, the edges) and for local transcription.
            temp_file_path = tempfile.NamedTemporaryFile(delete=False, suffix=".opus").name
            await shared_files.restore_audio(job_desc.shared_id, temp_file_path)
            temp_files[job_id] = temp_file_path

        # Consume quota only if not using custom RunPod credentials (in hub mode the
        # hub charged it when the job was registered)
        if not job_desc.uses_custom_runpod and not HUB_MODE:
            user_bucket = await get_user_quota(job_desc.user_email)
            user_bucket.consume(duration)
            await db.save_quota(
                job_desc.user_email,
                user_bucket.seconds_remaining,
                user_bucket.last_update,
                user_bucket.max_seconds,
            )
            # Only once the debit is durable: get_user_quota reads from the DB, so a
            # save_quota that raised would leave a refund with no debit behind it.
            consumed_seconds = duration
            remaining_minutes = user_bucket.get_remaining_minutes()
            log_message(f"{job_desc.user_email}: consumed {duration/60:.1f} minutes from quota. Remaining: {remaining_minutes:.1f} minutes")
        else:
            log_message(f"{job_desc.user_email}: using custom RunPod credentials, skipping quota consumption")

        transcribe_start_time = time.time()
        # Store the start time in the job description for ETA calculation
        job_desc.transcribe_start_time = transcribe_start_time
        capture_event(
            job_id,
            "transcribe-start",
            {"user": job_desc.user_email, "queued_seconds": transcribe_start_time - job_desc.qtime, "job-type": job_desc.job_type, "custom-runpod": job_desc.uses_custom_runpod},
        )

        log_message(f"{job_desc.user_email}: job {job_desc} has a duration of {duration} seconds")

        # Progress callback for transcription and diarization
        def progress_callback(progress_info):
            percent = int(progress_info.get("step_fraction", 0) * 100)
            description = progress_info.get("description", "")
            transcription_progress[job_id] = {"percent": percent, "description": description}

        # Resolve model by language from config
        lang_cfg = APP_CONFIG["languages"][job_desc.language]

        # Without speakers, when telling them apart fails (set for RunPod below).
        plain = None

        # Select appropriate model based on mode (local vs server)
        if in_local_mode:
            # Use ggml_model for local mode
            selected_model = lang_cfg["ggml_model"]

            # If model is a relative path, resolve it against models_dir
            if args.models_dir and not os.path.isabs(selected_model):
                selected_model = os.path.join(args.models_dir, selected_model)

            log_message(f"{job_desc.user_email}: using local model: {selected_model}")
            service = "local"
            m = ivrit.load_model(engine='whisper-cpp', model=selected_model)
            # In local mode, transcribe first without diarization
            segs = m.transcribe_async(path=temp_file_path, diarize=False, on_progress=progress_callback)

            # Collect all segments for diarization
            all_segments = []
            async for segment in segs:
                all_segments.append(segment)

            # Perform diarization separately after transcription
            from ivrit.diarization import diarize as diarize_func
            import torch
            diarize_device = "cuda" if torch.cuda.is_available() else "cpu"
            diarized_segments = diarize_func(
                audio=temp_file_path,
                transcription_segments=all_segments,
                verbose=True,
                engine="ivrit",
                device=diarize_device,
                on_progress=progress_callback
            )

            # Convert to async generator for consistent processing
            async def to_async_generator(segments):
                for segment in segments:
                    yield segment

            segs = to_async_generator(diarized_segments)
        elif hub_entry is not None and hub_entry["pool"] == hub.EDGES:
            # Granted on Eliezer's own GPUs: an edge fetches the file and transcribes
            # it as RunPod would.
            selected_model = lang_cfg["ct2_model"]
            log_message(f"{job_desc.user_email}: job {job_id} runs on Eliezer's edges, model {selected_model}")
            service = "edges"
            # A short one is transcribed by the zipformer too, on the edge (compare.py).
            compare_it = await compare.wanted(db, job_desc.language, duration)

            def transcribe(diarize, attach):
                spec = {"url": media_url(job_id), "model": selected_model, "engine": "stable-whisper", "diarize": diarize,
                        "compare": compare_it}
                return hub.transcribe_on_edge(hub_entry, job_id, spec, attach=attach, on_progress=progress_callback)

            segs = transcribe(diarize=True, attach=bool((hub_entry["backend"] or {}).get("edge")))
            plain = lambda: transcribe(diarize=False, attach=False)
        else:
            # Use ct2_model for server/RunPod mode
            selected_model = lang_cfg["ct2_model"]

            log_message(f"{job_desc.user_email}: using server model: {selected_model}")
            service = "own" if job_desc.uses_custom_runpod else "runpod"

            # Load model using ivrit package
            # Pass custom RunPod credentials if provided
            if job_desc.uses_custom_runpod:
                api_key = job_desc.runpod_token
                # Find the autogenerated endpoint
                endpoint_info = await find_runpod_endpoint(api_key)
                if not endpoint_info:
                    log_message(f"{job_desc.user_email}: failed to find autogenerated endpoint")
                    failure_reason = "errorRunpodEndpointNotFound"
                    raise Exception("No autogenerated endpoint found for the provided API key")
                endpoint_id = endpoint_info["id"]
                log_message(f"{job_desc.user_email}: using custom RunPod credentials - found endpoint: {endpoint_id}")
            else:
                api_key = os.environ["RUNPOD_API_KEY"]
                endpoint_id = os.environ["RUNPOD_ENDPOINT_ID"]
                log_message(f"{job_desc.user_email}: using default RunPod credentials")

            m = ivrit.load_model(engine='runpod', model=selected_model, api_key=api_key, endpoint_id=endpoint_id, core_engine='stable-whisper')

            def transcribe(diarize):
                if in_dev:
                    # In dev mode, use the local file
                    return m.transcribe_async(path=temp_file_path, diarize=diarize, on_progress=progress_callback)
                # In production mode, send file as URL
                return m.transcribe_async(url=media_url(job_id), diarize=diarize, on_progress=progress_callback)

            attach = None
            if hub_entry is not None:
                previous = hub_entry["backend"] or {}
                if previous.get("job") and previous.get("endpoint") == endpoint_id:
                    attach = previous["job"]

                def submitted(runpod_job_id, runpod_endpoint_id):
                    hub_entry["backend"] = {"job": runpod_job_id, "endpoint": runpod_endpoint_id}
                    # Tell the hub now, not at the next heartbeat: from here on a
                    # restart must reattach rather than need the file again.
                    hub_entry["report"].set()
                hub.report_runpod_submissions(submitted)

            # Process streaming results
            if attach:
                # Submitted before this server restarted: wait for that run rather than
                # paying for another, and fall back to one if it is gone.
                log_message(f"{job_desc.user_email}: reattaching job {job_id} to RunPod job {attach}")

                async def reattached():
                    try:
                        async for segment in hub.attach_runpod(api_key, endpoint_id, attach):
                            yield segment
                        return
                    except Exception as e:
                        if job_id not in temp_files:
                            raise
                        log_message(f"{job_desc.user_email}: reattaching {job_id} failed ({e}), transcribing again")
                    async for segment in transcribe(diarize=True):
                        yield segment
                segs = reattached()
            else:
                segs = transcribe(diarize=True)
            plain = lambda: transcribe(diarize=False)
        
        speakers = True
        try:
            received = 0
            try:
                async for segment in segs:
                    received += 1
                    await process_segment(job_id, segment, duration)
            except Exception as e:
                # Too little speech to tell voices apart (a short or quiet
                # recording) fails the whole RunPod job; its words are still
                # worth having, without speakers.
                if received or plain is None or "Diarization failed" not in str(e):
                    raise
                log_message(f"{job_desc.user_email}: no speakers for job {job_id} ({e}); transcribing without them")
                await db.incr_stat("jobs_without_speakers", 1)
                speakers = False
                async for segment in plain():
                    await process_segment(job_id, segment, duration)

        except Exception as e:
            log_message(f"Exception during transcription: {e}")
            print(traceback.format_exc())
            raise e
        
        log_message(f"{job_desc.user_email}: done transcribing job {job_id}, audio duration was {duration}.")
        if hub_entry is not None:
            # Its outcome is settled from here: on the stop signal this job finishes rather
            # than moving, or the next server would deliver it a second time.
            hub_entry["finishing"] = True

        transcribe_done_time = time.time()
        made = made_on_server(
            service=service,
            model=os.path.basename(selected_model) if in_local_mode else selected_model,
            speakers=speakers,
            seconds=transcribe_done_time - job_desc.transcribe_start_time,
        )
        capture_event(
            job_id,
            "transcribe-done",
            {
                "user": job_desc.user_email,
                "transcription_seconds": transcribe_done_time - job_desc.transcribe_start_time,
                "audio_duration_seconds": duration,
                "job-type": job_desc.job_type,
                "language": job_desc.language,
                "custom-runpod": job_desc.uses_custom_runpod,
            },
        )

        job_results[job_id]["completion_time"] = datetime.now()

        # Update global statistics
        await db.incr_stat(f"jobs_transcribed_{job_desc.job_type}", 1)
        await db.incr_stat(f"minutes_transcribed_{job_desc.job_type}", duration / 60.0)
        await db.incr_stat("total_jobs_started", 1)
        await db.incr_stat("total_minutes_processed", duration / 60.0)
        await db.record_job_event(
            ts=int(transcribe_done_time),
            job_type=job_desc.job_type,
            language=job_desc.language,
            audio_seconds=duration,
            transcribe_seconds=transcribe_done_time - job_desc.transcribe_start_time,
            status="completed",
        )

        if job_desc.get("shared_id"):
            try:
                await shared_files.store_results(
                    db, shared_id=job_desc.shared_id, job_id=job_id, filename=job_desc.filename,
                    language=job_desc.language, duration=duration,
                    completed_at=job_results[job_id]["completion_time"], results=job_results[job_id]["results"],
                )
                transcript_delivered = True
            except Exception as e:
                logger.error(f"Failed to store shared file {job_desc.shared_id}'s transcript: {e!r}")
                failure_reason = "errorTranscriptSaveFailed"
            return

        # After completion, store results separately and update TOC
        try:
            results_id = await store_transcript(
                refresh_token=job_desc.refresh_token,
                user_email=job_desc.user_email,
                folder=job_desc.get("folder"),
                job_id=job_id,
                filename=job_desc.filename,
                language=job_desc.language,
                duration=duration,
                completed_at=job_results[job_id]["completion_time"],
                results=job_results[job_id]["results"],
                origin=job_desc.get("origin"),
                opus_path=temp_files.get(job_id) if job_desc.save_audio else None,
                made=made,
            )
            if not results_id:
                failure_reason = "errorTranscriptSaveFailed"
                await notify_job_finished(job_desc, "failed", None, failure_reason)
                return
            transcript_delivered = True
            await notify_job_finished(job_desc, "completed", results_id, None)
        except DriveStorageFullError as e:
            await db.incr_stat("gdrive_error_storage_full", 1)
            logger.error(f"Drive full, cannot store transcription for {job_id}: {e}")
            failure_reason = "errorDriveStorageFull"
            await notify_job_finished(job_desc, "failed", None, failure_reason)
        except Exception as e:
            await db.incr_stat(
                "gdrive_error_toc_download" if "download" in str(e).lower() else "gdrive_error_toc_upload", 1
            )
            logger.error(f"Failed to upload transcription for {job_id}: {e}")
            # The transcript never reached the user's library, so it failed for them.
            failure_reason = "errorTranscriptSaveFailed"
            await notify_job_finished(job_desc, "failed", None, failure_reason)
    except TimeoutError as e:
        if hub_entry is not None:
            hub_entry["finishing"] = True
        await db.incr_stat("job_timeouts", 1)
        if job_desc.job_type == PRIVATE:
            await db.incr_stat("job_timeouts_private", 1)
        log_message(f"Error in transcription job {job_id}: {str(e)}")
        failure_reason = "errorTranscriptionTimeout"
        await emit_upload_error(job_id, failure_reason)
        await record_unfinished_job(job_desc, "timeout")
        await notify_job_finished(job_desc, "failed", None, failure_reason)
    except Exception as e:
        if hub_entry is not None:
            hub_entry["finishing"] = True
        log_message(f"Error in transcription job {job_id}: {str(e)}")
        # A cause named before the error was raised (no RunPod endpoint) is kept.
        failure_reason = failure_reason or job_failure_reason(job_desc, e)
        await emit_upload_error(job_id, failure_reason)
        await record_unfinished_job(job_desc, "failed")
        await notify_job_finished(job_desc, "failed", None, failure_reason)
    except asyncio.CancelledError:
        # By the user (a cancel), or by the stop signal (hand_back_credits), which moves
        # only a job not finishing; one finishing cut off as the server exits has failed.
        moved = hub.stopping and hub_entry is not None and not hub_entry["finishing"]
        raise
    finally:
        try:
            # Clean up transcription progress tracking
            transcription_progress.pop(job_id, None)

            # Remove job from the appropriate running jobs dictionary
            del running_jobs[job_desc.job_type][job_id]
            # Remove job from user's active jobs
            user_email = job_desc.user_email
            if user_email in user_jobs:
                user_jobs[user_email].discard(job_id)
                if not user_jobs[user_email]:
                    del user_jobs[user_email]
            cleanup_temp_file(job_id)
        finally:
            # Centralised because failure arrives here by four routes: the two
            # handlers above, the early return when the results upload fails, and
            # the handler around the TOC update. Runs after cleanup so the synthetic
            # "Being processed" entry /appdata/toc derives from running_jobs is gone
            # before the durable failure entry replaces it. A job moved to the next server
            # has no outcome here.
            job_desc.outcome = ("done", None) if transcript_delivered else ("failed", failure_reason or "failed")
            if not transcript_delivered and not moved:
                await handle_failed_job(job_desc, consumed_seconds, failure_reason)
            if job_desc.uses_custom_runpod and not moved:
                await note_runpod_key_outcome(job_desc, transcript_delivered, failure_reason)
        # The job thread will terminate itself in the next iteration of the transcribe_job function


async def submit_next_task(job_queue, running_jobs, max_parallel_jobs, queue_type):
    async with queue_locks[queue_type]:
        # Build per-user running count from current running jobs
        user_running_count = {}
        for j in running_jobs.values():
            user_running_count[j.user_email] = user_running_count.get(j.user_email, 0) + 1

        deferred = []
        while len(running_jobs) < max_parallel_jobs and not job_queue.empty():
            job_desc = job_queue.get()
            if user_running_count.get(job_desc.user_email, 0) < MAX_PARALLEL_JOBS_PER_USER:
                running_jobs[job_desc.id] = job_desc
                user_running_count[job_desc.user_email] = user_running_count.get(job_desc.user_email, 0) + 1
                asyncio.create_task(transcribe_job(job_desc))
            else:
                deferred.append(job_desc)
        for job_desc in deferred:
            job_queue.put(job_desc)


async def submit_next_transcoding_task():
    """Submit next transcoding task from queue if capacity available"""
    async with transcoding_lock:
        # Submit all possible tasks until max_parallel_jobs are reached or queue is empty
        while len(transcoding_running_jobs) < MAX_PARALLEL_TRANSCODES and not transcoding_queue.empty():
            transcoding_job = transcoding_queue.get()
            # Track start time for ETA calculation
            transcoding_job.transcode_start_time = time.time()
            transcoding_running_jobs[transcoding_job.id] = transcoding_job
            # Create async task for transcoding
            asyncio.create_task(handle_transcoding(transcoding_job.id))


async def cleanup_old_results():
    current_time = datetime.now()
    jobs_to_delete = []
    for job_id, job_data in job_results.items():
        if job_data["completion_time"] and (current_time - job_data["completion_time"]) > timedelta(minutes=30):
            jobs_to_delete.append(job_id)

    for job_id in jobs_to_delete:
        del job_results[job_id]




async def check_heartbeat_timeout():
    """Check if heartbeat has timed out in local mode and shutdown if needed."""
    global missed_heartbeat_count, heartbeat_received_this_period, last_heartbeat_check_time
    
    if not in_local_mode:
        return
    
    current_time = time.time()
    
    # Initialize last check time on first call
    if last_heartbeat_check_time is None:
        last_heartbeat_check_time = current_time
        return
    
    # Only check once per interval
    if current_time - last_heartbeat_check_time < HEARTBEAT_INTERVAL_SECONDS:
        return
    
    last_heartbeat_check_time = current_time
    
    # Check if heartbeat was received during this period
    if heartbeat_received_this_period:
        # Heartbeat received, reset counter
        missed_heartbeat_count = 0
        heartbeat_received_this_period = False
    else:
        # No heartbeat received, increment missed count
        missed_heartbeat_count += 1
        log_message(f"Heartbeat missed ({missed_heartbeat_count}/{HEARTBEAT_MISSED_THRESHOLD})")
    
    if missed_heartbeat_count >= HEARTBEAT_MISSED_THRESHOLD:
        log_message(f"Auto-shutdown: {missed_heartbeat_count} consecutive heartbeats missed (threshold: {HEARTBEAT_MISSED_THRESHOLD})")
        log_message("Shutting down server due to client inactivity...")
        # Give a moment for the log to be written
        await asyncio.sleep(0.5)
        os._exit(0)


async def sample_queue_depths():
    """Fold the current queue depths into this 15-minute bucket, keeping the peak."""
    global last_queue_sample_time

    now = time.time()
    if now - last_queue_sample_time < QUEUE_SAMPLE_INTERVAL_SECONDS:
        return
    last_queue_sample_time = now

    depths = {
        "queued_short": queues[SHORT].qsize(),
        "queued_long": queues[LONG].qsize(),
        "queued_private": queues[PRIVATE].qsize(),
        "running_short": len(running_jobs[SHORT]),
        "running_long": len(running_jobs[LONG]),
        "running_private": len(running_jobs[PRIVATE]),
        "transcoding_queued": transcoding_queue.qsize(),
        "transcoding_running": len(transcoding_running_jobs),
    }

    bucket_ts = int(now // QUEUE_SAMPLE_BUCKET_SECONDS) * QUEUE_SAMPLE_BUCKET_SECONDS
    existing = await db.get_queue_sample(bucket_ts)
    if existing:
        depths = {field: max(value, existing[field] or 0) for field, value in depths.items()}
    await db.save_queue_sample(bucket_ts, depths)


async def prune_stats_history():
    global last_history_prune_time

    now = time.time()
    if now - last_history_prune_time < HISTORY_PRUNE_INTERVAL_SECONDS:
        return
    last_history_prune_time = now

    await db.prune_history(
        int(now - JOB_EVENT_RETENTION_DAYS * 86400),
        int(now - QUEUE_SAMPLE_RETENTION_DAYS * 86400),
    )
    await usage.prune(db)


async def credit_loop():
    """Hub mode: take credits from the hub, and run the jobs they are for."""
    while True:
        try:
            free = HUB_MAX_RUNNING - len(hub_running)
            if free <= 0:
                await asyncio.sleep(1)
                continue
            for grant in await hub.client.wait(free, 20, byok=True):
                await start_granted(grant)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Credit loop: %r", e)
            await asyncio.sleep(5)


async def start_granted(grant: dict):
    job_id = grant["job_id"]
    running = hub_running.get(job_id)
    if running:
        # This server's credit lapsed (heartbeats lost) and the hub granted the job
        # again: it is still running here, now under the new credit.
        running["handle"] = grant["handle"]
        return
    # Held from here, with nothing awaited before: the stop signal hands every grant back,
    # started or not.
    entry = {
        "handle": grant["handle"],
        "pool": grant.get("pool"),
        "backend": grant.get("backend_ref"),
        "cancelled": False,
        "finishing": False,
        "task": None,
        "report": asyncio.Event(),
    }
    hub_running[job_id] = entry
    entry["task"] = asyncio.create_task(run_granted(grant, entry))


async def rebuild_job_desc(grant: dict):
    """A job registered before this server restarted, from what the hub kept of it."""
    spec = grant.get("spec") or {}
    email = spec.get("email")
    if not email:
        return None
    byok = grant["lane"] == "byok"
    refresh_token = await stored_refresh_token(email)
    # A shared file's transcript goes to the bucket, not Drive, so it needs no Drive
    # grant; a job on the user's own RunPod key needs one to read the key.
    if not refresh_token and (byok or not spec.get("shared_id")):
        return None
    runpod_token = ""
    if byok:
        try:
            runpod_token = await runpod_key_store.load(refresh_token)
        except Exception as e:
            logger.error("Could not load %s's RunPod key for job %s: %r", email, grant["job_id"], e)
            return None
        if not runpod_token:
            return None
    path = spec.get("path")
    if path and os.path.exists(path):
        temp_files[grant["job_id"]] = path
    duration = float(spec.get("duration") or 0)
    return box.Box(
        qtime=time.time(), utime=time.time(), id=grant["job_id"], filename=spec.get("filename"),
        user_email=email, duration=duration, runpod_token=runpod_token, uses_custom_runpod=byok,
        language=spec.get("language") or "he", refresh_token=refresh_token,
        save_audio=bool(spec.get("save_audio")),
        job_type=PRIVATE if byok else (SHORT if duration <= SHORT_JOB_THRESHOLD else LONG),
        folder=spec.get("folder"),
        origin=spec.get("origin"),
        shared_id=spec.get("shared_id"),
    )


async def run_granted(grant: dict, entry: dict):
    job_id = grant["job_id"]
    job_desc = hub_jobs.get(job_id) or await rebuild_job_desc(grant)
    if job_desc is None:
        entry["finishing"] = True
        logger.error("Granted job %s cannot be run here (no Drive grant or RunPod key); failing it", job_id)
        try:
            await hub.client.done(entry["handle"], "failed", error="lost")
        finally:
            hub_running.pop(job_id, None)
        await media_store.forget(job_id)
        return
    heartbeat = asyncio.create_task(credit_heartbeat(job_desc, entry))
    outcome = ("failed", "failed")
    try:
        if job_id not in temp_files:
            # Taken by a server since replaced (a deploy): its copy in the bucket.
            path = await media_store.fetch(job_id)
            if path:
                temp_files[job_id] = path
        # (A shared file's audio is in the bucket: transcribe_job brings it back.)
        if not entry["backend"] and job_id not in temp_files and not job_desc.get("shared_id"):
            # The file was kept by a server since replaced, not in the bucket, and
            # neither RunPod nor an edge had it: the user has to send it again.
            entry["finishing"] = True
            log_message(f"{job_desc.user_email}: file for job {job_id} is gone; failing it")
            await record_unfinished_job(job_desc, "failed")
            await notify_job_finished(job_desc, "failed", None, "errorMediaLost")
            await handle_failed_job(job_desc, 0, "errorMediaLost")
            outcome = ("failed", "media_lost")
        else:
            running_jobs[job_desc.job_type][job_id] = job_desc
            await transcribe_job(job_desc, hub_entry=entry)
            outcome = job_desc.get("outcome") or outcome
    except asyncio.CancelledError:
        if hub.stopping and not entry["finishing"]:
            # The stop signal: the job is not over, it moves to the next server, which
            # needs the credit (hand_back_credits) and the copy in the bucket.
            raise
        # A cancel by the user; or a finishing job cut off as the server exits: the
        # outcome it reached.
        outcome = (entry["finishing"] and job_desc.get("outcome")) or ("failed", "cancelled")
    except Exception as e:
        logger.error("Running granted job %s failed: %r", job_id, e)
    finally:
        heartbeat.cancel()
        hub_jobs.pop(job_id, None)
        if job_desc.user_email in user_jobs:
            user_jobs[job_desc.user_email].discard(job_id)
            if not user_jobs[job_desc.user_email]:
                del user_jobs[job_desc.user_email]
    # Settled: the stop signal waits for the credit's return rather than moving the job,
    # which is held (in hub_running) until the hub has the outcome.
    entry["finishing"] = True
    status, error = outcome
    try:
        await hub.client.done(entry["handle"], status, error=error, duration=job_desc.duration)
    finally:
        hub_running.pop(job_id, None)
    await media_store.forget(job_id)


async def media_sweep_loop():
    """Hub mode: delete the bucket's copies of files no job came back for, hourly."""
    while True:
        await media_store.sweep()
        await asyncio.sleep(3600)


async def credit_heartbeat(job_desc, entry: dict):
    """Keep the job's credit, tell the hub how far along it is, and stop it if asked."""
    while True:
        # Every HUB_HEARTBEAT_SECONDS, or at once when there is news (the RunPod job id).
        try:
            await asyncio.wait_for(entry["report"].wait(), HUB_HEARTBEAT_SECONDS)
        except asyncio.TimeoutError:
            pass
        entry["report"].clear()
        progress = transcription_progress.get(job_desc.id) or {}
        percent = progress.get("percent")
        eta = None
        started = job_desc.get("transcribe_start_time")
        if started and percent:
            eta = (time.time() - started) * (100 - percent) / max(percent, 1)
        try:
            answer = await hub.client.progress(
                entry["handle"], stage=progress.get("description") or "transcribing",
                percent=percent, eta_s=eta, backend_ref=entry["backend"],
            )
        except Exception as e:
            logger.warning("Heartbeat for job %s failed: %r", job_desc.id, e)
            continue
        if answer is None:
            # Lapsed; the hub grants the job again, and start_granted adopts the new credit.
            logger.warning("Credit for job %s lapsed; waiting to be granted it again", job_desc.id)
            continue
        if answer.get("cancel"):
            log_message(f"{job_desc.user_email}: job {job_desc.id} cancelled")
            entry["cancelled"] = True
            # An edge's task runs to completion; its result is simply not collected.
            runpod = entry["backend"] or {}
            if runpod.get("job"):
                api_key = job_desc.runpod_token or os.environ.get("RUNPOD_API_KEY", "")
                await hub.cancel_runpod(api_key, runpod["endpoint"], runpod["job"])
            if entry.get("task"):
                entry["task"].cancel()
            return


async def hand_back_credits(credit_task):
    """Hub mode, on the stop signal (a deploy): give the hub back every credit this server
    holds, so that the next server is granted them at once and picks each job up where it
    runs (attach_runpod, transcribe_on_edge) instead of after CREDIT_LEASE_SECONDS.

    A job moving stops here without an outcome: no refund, no Failed entry, no cancel of
    its RunPod run or edge task, its copy in the bucket kept, no /credits/done; it is
    released only once stopped, so nothing of it is written here after. One whose outcome
    is settled (finishing: delivering its transcript, failing, or returning its credit) is
    waited for instead; cut off at exit, it returns its credit with the outcome it reached.
    Bounded by HUB_HANDBACK_SECONDS: a credit not handed back by then lapses, as after a
    crash."""
    hub.stopping = True
    credit_task.cancel()
    moving = {job_id: entry for job_id, entry in hub_running.items() if not entry["finishing"]}
    finishing = [entry["task"] for entry in hub_running.values() if entry["finishing"]]
    for entry in moving.values():
        entry["task"].cancel()

    async def hand_back(job_id, entry):
        try:
            await asyncio.wait([entry["task"]])
            # Its RunPod run, should the last heartbeat not have carried it to the hub yet.
            if entry["backend"] and await hub.client.progress(entry["handle"], backend_ref=entry["backend"]) is None:
                logger.warning("Job %s was no longer this server's to hand back", job_id)
                return False
            await hub.client.release(entry["handle"])
        except Exception as e:
            logger.error("Could not hand job %s back to the hub: %r", job_id, e)
            return False
        log_message(f"Handed job {job_id} back to the hub")
        return True

    handbacks = [asyncio.create_task(hand_back(job_id, entry)) for job_id, entry in moving.items()]
    if not handbacks and not finishing:
        return
    started = time.monotonic()
    _, pending = await asyncio.wait(handbacks + finishing, timeout=HUB_HANDBACK_SECONDS)
    for task in handbacks:
        task.cancel()
    handed = sum(1 for task in handbacks if task not in pending and task.result())
    finished = sum(1 for task in finishing if task not in pending)
    log_message(
        f"Stop signal: handed {handed} of {len(handbacks)} job(s) back to the hub, and {finished} of "
        f"{len(finishing)} finishing job(s) finished, in {time.monotonic() - started:.1f} s"
    )


async def event_loop():
    while True:
        await submit_next_transcoding_task()
        if not HUB_MODE:
            await submit_next_task(queues[SHORT], running_jobs[SHORT], max_parallel_jobs[SHORT], SHORT)
            await submit_next_task(queues[LONG], running_jobs[LONG], max_parallel_jobs[LONG], LONG)
            await submit_next_task(queues[PRIVATE], running_jobs[PRIVATE], max_parallel_jobs[PRIVATE], PRIVATE)
        await cleanup_old_results()
        await check_heartbeat_timeout()
        # Bookkeeping only: a database blip must not take the scheduler down with it.
        try:
            await sample_queue_depths()
            await prune_stats_history()
        except Exception as e:
            logger.error(f"Failed to update stats history: {e}", exc_info=True)
        await asyncio.sleep(0.1)


# Global async resources
queue_locks = {
    SHORT: None,
    LONG: None,
    PRIVATE: None
}

def check_port_available(port: int) -> bool:
    """Check if a port is available for binding."""
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", port))
        sock.close()
        return True
    except OSError:
        return False


if APP_SITE:

    async def renewed_session(request: Request) -> Optional[dict]:
        """The session with its RunPod key re-read, if the cookie is due for renewal
        (as the page route does), else None."""
        session = get_session(request)
        if session is None or not auth_cookies.session_due_for_renewal(request):
            return None
        try:
            runpod_token = await runpod_key_store.load(session["refresh_token"])
            return {**session, "runpod_token": runpod_token, "runpod_key_load_failed": False}
        except (GoogleAPIError, InvalidToken) as exc:
            logger.warning("Session renewal skipped for %s: could not load RunPod key: %r", session["user_email"], exc)
            return None

    @app.get("/transcribe/boot", include_in_schema=False)
    async def transcribe_boot(request: Request):
        """What the app's Transcribe view needs to start: whether this browser is
        signed in (with Drive), and the user's RunPod key status. Renews the cookie."""
        session = get_session(request)
        if session is None:
            return JSONResponse({"signedIn": False}, headers={"Cache-Control": "no-store"})
        renewed = await renewed_session(request)
        current = renewed or session
        response = JSONResponse({
            "signedIn": True,
            "email": current["user_email"],
            "localOnly": await db.get_local_only(current["user_email"]),
            "runpodKeyStatus": {**runpod_key_status(current), "refused": await runpod_key_refusal(current)},
            "quotaIncreaseUrl": QUOTA_INCREASE_URL,
        }, headers={"Cache-Control": "no-store"})
        if renewed:
            auth_cookies.write_session(response, renewed)
            await remember_drive_grant(renewed["user_email"], renewed["refresh_token"])
        return response

    @app.get("/auth/session", include_in_schema=False)
    async def app_session_from_cookie(request: Request):
        """The app's own session (for Eliezer and Communicator) for whoever this
        browser is signed in as. Same-origin only: no CORS, so other sites cannot read it."""
        sessions = app.state.app_sessions
        session = get_session(request)
        if sessions is None:
            return JSONResponse({"error": "sign_in_unavailable"}, status_code=503)
        if session is None:
            return JSONResponse({"error": "signed_out"}, status_code=401)
        sub = session.get("google_sub")
        response_session = None
        if not sub:
            # Signed in before the session kept the account id: ask Google once.
            access_token = await get_access_token_from_refresh(session["refresh_token"])
            async with aiohttp.ClientSession() as http:
                async with http.get("https://www.googleapis.com/oauth2/v2/userinfo",
                                    headers={"Authorization": f"Bearer {access_token}"}) as r:
                    info = await r.json() if r.status == 200 else {}
            sub = str(info.get("id") or "")
            if not sub:
                return JSONResponse({"error": "signed_out"}, status_code=401)
            response_session = {**session, "google_sub": sub}
        # A cookie from before it kept the time of signing in: unknown.
        response = JSONResponse(sessions.issue(sub, session["user_email"], auth_time=session.get("signed_in_at")),
                                headers={"Cache-Control": "no-store"})
        if response_session:
            auth_cookies.write_session(response, response_session)
        return response

    async def app_user(request: Request) -> Optional[str]:
        """Who is asking: this browser's sign-in (the cookie) or the app's own session
        (Bearer). The email, or None."""
        session = get_session(request)
        if session:
            return session["user_email"]
        header = request.headers.get("authorization", "")
        sessions = app.state.app_sessions
        if sessions and header.startswith("Bearer "):
            try:
                return sessions.verify(header[7:])["email"]
            except Exception:
                return None
        return None

    @app.post("/shared/device", include_in_schema=False)
    async def share_device_transcript(request: Request):
        """A transcript kept on the user's device shared with ivrit.ai (shared_files.py):
        multipart meta {filename, language, duration_seconds, engine, rights_confirmed},
        results (as /appdata/local takes them), audio, and edits (the editor's overlay,
        optional). Shared as it is; nothing is transcribed again, so its length is the
        audio's as measured here, and how many a day is limited (shared_files.py)."""
        email = await app_user(request)
        too_large = JSONResponse({"error": "errorFileTooLarge", "i18n_key": "errorFileTooLarge",
                                  "i18n_vars": {"size": "3GB"}}, status_code=413)
        try:
            if int(request.headers.get("content-length") or 0) > MAX_FILE_SIZE:
                return too_large
        except ValueError:
            pass
        form = await request.form()
        try:
            meta = json.loads(form.get("meta") or "{}")
        except ValueError:
            meta = None
        if not isinstance(meta, dict):
            return JSONResponse({"error": "errorShareFailed", "i18n_key": "errorShareFailed"}, status_code=400)
        refused = shared_files.upload_refusal(email, meta.get("rights_confirmed") is True) or (
            await shared_files.device_share_refusal(db, email))
        if refused:
            return refused
        results_file, audio = form.get("results"), form.get("audio")
        if meta.get("engine") not in LOCAL_ENGINES or results_file is None or not hasattr(audio, "read"):
            return JSONResponse({"error": "errorShareFailed", "i18n_key": "errorShareFailed"}, status_code=400)
        results = checked_local_results(await results_file.read())
        try:
            duration = max(0.0, float(meta.get("duration_seconds") or 0))
        except (TypeError, ValueError):
            duration = 0.0
        too_long = shared_files.too_long(duration)
        if results is None or not duration or too_long:
            return JSONResponse(too_long or {"error": "errorShareFailed", "i18n_key": "errorShareFailed"},
                                status_code=too_long["status_code"] if too_long else 400)
        edits_file = form.get("edits")
        try:
            overlay = shared_files.checked_overlay(
                json.loads(await edits_file.read()) if edits_file is not None else {}, len(results))
        except ValueError:
            return JSONResponse({"error": "errorEditsInvalid", "i18n_key": "errorEditsInvalid"}, status_code=400)
        work = tempfile.mkdtemp(prefix="share-")
        try:
            source = os.path.join(work, "audio")
            size = 0
            with open(source, "wb") as f:
                while chunk := await audio.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_FILE_SIZE:
                        return too_large
                    f.write(chunk)
            opus_path = os.path.join(work, "audio.opus")
            if not await transcode_to_opus(source, opus_path, duration_hint=duration):
                return JSONResponse({"error": "errorShareFailed", "i18n_key": "errorShareFailed"}, status_code=400)
            # The length the device claimed only screened it; what is kept is the audio's.
            duration = await get_media_duration(opus_path, duration_hint=duration)
            too_long = shared_files.too_long(duration or 0)
            if not duration or too_long:
                return JSONResponse(too_long or {"error": "errorShareFailed", "i18n_key": "errorShareFailed"},
                                    status_code=too_long["status_code"] if too_long else 400)
            filename = os.path.basename(str(meta.get("filename") or "recording"))[:255] or "recording"
            code = await shared_files.create_shared(
                db, email=email, filename=filename, language=str(meta.get("language") or "he")[:8], duration=duration,
                origin="device", opus_path=opus_path, results=results, overlay=overlay,
                rights_confirmed_at=int(time.time()),
            )
        except Exception as e:
            logger.error("%s: sharing a transcript from the device failed: %r", email, e)
            return JSONResponse({"error": "errorServerBusy", "i18n_key": "errorServerBusy"}, status_code=503)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        log_message(f"{email}: shared a transcript from the device as {code}")
        return JSONResponse({"code": code})

    @app.get("/settings", include_in_schema=False)
    async def get_settings(request: Request):
        """The user's choices, and whether this server can reach their Drive."""
        email = await app_user(request)
        if not email:
            return JSONResponse({"error": "signed_out"}, status_code=401)
        return JSONResponse({
            "clipsToDrive": await db.get_clips_to_drive(email),
            "localOnly": await db.get_local_only(email),
            "driveConnected": bool(await db.get_drive_grant(email)),
        }, headers={"Cache-Control": "no-store"})

    @app.post("/settings", include_in_schema=False)
    async def save_settings(request: Request):
        email = await app_user(request)
        if not email:
            return JSONResponse({"error": "signed_out"}, status_code=401)
        body = await request.json()
        if "clipsToDrive" in (body or {}):
            await db.set_clips_to_drive(email, bool(body["clipsToDrive"]), int(time.time()))
        if "localOnly" in (body or {}):
            await db.set_local_only(email, bool(body["localOnly"]), int(time.time()))
        return await get_settings(request)

    CLIP_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")

    @app.post("/clips/save", include_in_schema=False)
    async def save_clip(request: Request):
        """A short transcript the app has (a voice message, a shared recording), kept
        in the user's clips folder in Drive, if they chose so: {id, title, text,
        duration, origin, created_at}. Saving one twice keeps one."""
        email = await app_user(request)
        if not email:
            return JSONResponse({"error": "signed_out"}, status_code=401)
        if not await db.get_clips_to_drive(email):
            return JSONResponse({"saved": False, "reason": "off"})
        refresh_token = await stored_refresh_token(email)
        if not refresh_token:
            return JSONResponse({"saved": False, "reason": "drive_not_connected"}, status_code=409)
        clip = await request.json()
        clip_id = str((clip or {}).get("id") or "")
        text = (clip or {}).get("text")
        if not CLIP_ID.match(clip_id) or not isinstance(text, str) or len(text) > 200_000:
            return JSONResponse({"error": "bad clip"}, status_code=400)
        entry = {
            "id": clip_id,
            "title": str(clip.get("title") or "")[:300] or None,
            "duration_seconds": clip.get("duration"),
            "origin": str(clip.get("origin") or "")[:40] or None,
            "created_at": clip.get("created_at"),
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }
        identifier = get_user_identifier(refresh_token=refresh_token, user_email=email)
        file_name = f"{hashlib.sha256(clip_id.encode()).hexdigest()[:32]}.json.gz"
        async with get_toc_lock(email + ":clips"):
            toc_id = await clips_storage_backend.find_file_by_name("toc.json.gz", identifier)
            toc = {"entries": []}
            if toc_id:
                raw = await clips_storage_backend.download_file_bytes(toc_id, identifier)
                if raw:
                    toc = json.loads(gzip.decompress(raw))
            if any(e.get("id") == clip_id for e in toc.get("entries", [])):
                return JSONResponse({"saved": True, "already": True})
            data = gzip.compress(json.dumps({**entry, "text": text}, ensure_ascii=False).encode())
            if not await clips_storage_backend.upload_file(file_name, data, "application/gzip", identifier, email):
                return JSONResponse({"saved": False, "reason": "drive_failed"}, status_code=502)
            toc.setdefault("entries", []).append({**entry, "file": file_name})
            toc_data = gzip.compress(json.dumps(toc, ensure_ascii=False).encode())
            ok = (await clips_storage_backend.update_file(toc_id, toc_data, "application/gzip", identifier, email)
                  if toc_id else
                  await clips_storage_backend.upload_file("toc.json.gz", toc_data, "application/gzip", identifier, email))
            if not ok:
                return JSONResponse({"saved": False, "reason": "drive_failed"}, status_code=502)
        try:
            async with search_lock(email, "clips"):
                index, index_id = await read_index(clips_storage_backend, identifier, None)
                index["docs"][clip_id] = search_index.clip_doc({**entry, "text": text})
                await write_index(clips_storage_backend, identifier, email, None, index, index_id)
        except Exception as e:
            logger.warning("Clip %s not indexed: %r", clip_id, e)
        return JSONResponse({"saved": True})

    @app.get("/clips/status", include_in_schema=False)
    async def clips_status(request: Request):
        """What is in the user's clips folder in Drive, read from Drive itself (its toc),
        so the app can show that saving works: {count, last_saved_at, folder_url}."""
        email = await app_user(request)
        if not email:
            return JSONResponse({"error": "signed_out"}, status_code=401)
        if not clips_storage_backend or not await db.get_clips_to_drive(email):
            return JSONResponse({"count": 0, "last_saved_at": None, "folder_url": None})
        refresh_token = await stored_refresh_token(email)
        if not refresh_token:
            return JSONResponse({"error": "drive_not_connected"}, status_code=409)
        identifier = get_user_identifier(refresh_token=refresh_token, user_email=email)
        toc_id = await clips_storage_backend.find_file_by_name("toc.json.gz", identifier)
        raw = await clips_storage_backend.download_file_bytes(toc_id, identifier) if toc_id else None
        entries = json.loads(gzip.decompress(raw)).get("entries", []) if raw else []
        folder_id = None
        if entries:
            # The folder holds them, so this finds it; with none saved, a check creates nothing.
            try:
                folder_id = await clips_storage_backend.ensure_folder(identifier)
            except Exception:
                pass
        last = max(filter(None, (_clip_saved_at(e.get("saved_at")) for e in entries)), default=None)
        return JSONResponse({
            "count": len(entries),
            "last_saved_at": last.isoformat() if last else None,
            "folder_url": f"https://drive.google.com/drive/folders/{folder_id}" if folder_id else None,
        }, headers={"Cache-Control": "no-store"})

    def _clip_saved_at(stamp):
        # Clips saved before saved_at carried its zone were stamped in UTC without one.
        try:
            when = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            return None
        return when if when.tzinfo else when.replace(tzinfo=timezone.utc)

    @app.post("/auth/drive", include_in_schema=False)
    async def connect_drive(request: Request):
        """The Android app's way in to Drive: an authorization code from the phone
        (Google's AuthorizationClient, offline access, drive.file) becomes this
        browser's session, as the web sign-in makes one. With the app's own session
        as Bearer, the code must be for the same account."""
        sessions = app.state.app_sessions
        # From the app's own pages only: another site must not sign a visitor in
        # as someone else.
        own_origin = os.environ["BASE_URL"].rstrip("/")
        if request.headers.get("origin") != own_origin or \
                not request.headers.get("content-type", "").startswith("application/json"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        body = await request.json()
        code = str((body or {}).get("code") or "")
        if not code:
            return JSONResponse({"error": "code required"}, status_code=400)
        async with aiohttp.ClientSession() as http:
            async with http.post("https://oauth2.googleapis.com/token", data={
                "code": code, "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
                # Codes issued to an Android app are exchanged with no redirect.
                "redirect_uri": "", "grant_type": "authorization_code",
            }) as r:
                tokens = await r.json()
            if "error" in tokens:
                logger.warning("Drive code exchange failed: %s", tokens.get("error"))
                return JSONResponse({"error": "exchange_failed"}, status_code=401)
            granted = set(tokens.get("scope", "").split())
            if "https://www.googleapis.com/auth/drive.file" not in granted or not tokens.get("refresh_token"):
                return JSONResponse({"error": "errorDrivePermissionsRequired"}, status_code=403)
            # Whose Drive: the phone asks for Drive access alone, which Drive itself
            # answers for (its "about"), where Google's userinfo would not.
            async with http.get("https://www.googleapis.com/drive/v3/about", params={"fields": "user"},
                                headers={"Authorization": f"Bearer {tokens['access_token']}"}) as r:
                about = await r.json() if r.status == 200 else {}
        email = (about.get("user") or {}).get("emailAddress")
        if not email:
            logger.warning("Drive code exchange: no account in Drive's answer (%s)", list(about))
            return JSONResponse({"error": "exchange_failed"}, status_code=401)
        sub = ""
        signed_in_at = None
        header = request.headers.get("authorization", "")
        if sessions and header.startswith("Bearer "):
            try:
                claims = sessions.verify(header[7:])
            except Exception as exc:
                logger.warning("Drive code exchange: app session rejected: %r", exc)
                return JSONResponse({"error": "invalid_session"}, status_code=401)
            if claims["email"].lower() != email.lower():
                logger.warning("Drive code exchange: Drive account differs from the app's")
                return JSONResponse({"error": "different_account"}, status_code=409)
            sub = claims["sub"]
            # Drive's consent is not a sign-in: the cookie keeps the session's.
            signed_in_at = claims.get("auth_time")
        refresh_token = tokens["refresh_token"]
        try:
            runpod_token, load_failed = await runpod_key_store.load(refresh_token), False
        except (GoogleAPIError, InvalidToken) as exc:
            logger.error("Failed to load stored RunPod key for %s: %r", email, exc)
            runpod_token, load_failed = "", True
        await remember_drive_grant(email, refresh_token)
        response = JSONResponse({"ok": True, "email": email})
        auth_cookies.write_session(response, {
            "user_email": email, "google_sub": sub, "signed_in_at": signed_in_at, "refresh_token": refresh_token,
            "runpod_token": runpod_token, "runpod_key_load_failed": load_failed,
        })
        return response


# Last: the app's pages answer whatever path no route above claims.
if APP_SITE:
    shared_files.install(app, db, app_user, WeeklyQuota())
    usage.install(app, db, app_user, usage.mirror_to(ph))
    compare.install(app, db, app_user)
    app_site.install_routes(app, GOOGLE_CLIENT_ID)
    bench.install(app, db)
    app_site.mount_pages(app)


if __name__ == "__main__":
    port = 4600 if in_dev else 4500

    # Check if port is available before starting
    if not check_port_available(port):
        logger.error(f"Port {port} is already in use. Another instance of the server may be running.")
        logger.error("Please close the other instance or use a different port.")
        print(f"\n*** ERROR: Port {port} is already in use. ***")
        print("Another instance of the transcription server may be running.")
        print("Please close it before starting a new one.\n")
        sys.exit(1)

    # Configure SSL if dev-https is enabled
    ssl_kwargs = {}
    if args.dev_https:
        if not args.dev_cert_folder:
            raise RuntimeError("--dev-cert-folder is required when --dev-https is enabled")

        cert_file = os.path.join(args.dev_cert_folder, "cert.pem")
        key_file = os.path.join(args.dev_cert_folder, "key.pem")

        if not os.path.exists(cert_file):
            raise RuntimeError(f"Certificate file not found: {cert_file}")
        if not os.path.exists(key_file):
            raise RuntimeError(f"Key file not found: {key_file}")

        ssl_kwargs = {"ssl_certfile": cert_file, "ssl_keyfile": key_file}

    uvicorn.run(app, host="0.0.0.0", port=port, log_config=None, **ssl_kwargs)
