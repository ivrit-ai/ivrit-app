"""Shared files: recordings ivrit.ai keeps in its own storage for volunteers to correct.

Anyone signed in can share a recording with ivrit.ai: a contribution to its dataset,
and a link others can correct it by. Either when uploading it (transcribed as any
file is, in the same queue and charged to the same weekly quota), or afterwards, a
transcript they already have in Drive or on their device, as it is (create_shared;
nothing is transcribed again). Its audio, its transcript and every saved correction
live in the app's bucket (the S3_* variables xhost gives the app), never in anyone's
Drive.

Each file has a link, /s/<code>. Anyone signed in who has the link can open the file
in the transcript screen and correct it, once they accepted the dataset license.
Every save is a new version and nothing is overwritten: a save says which version it
started from (base), and the server merges it, entry by entry, with whatever others
saved since (merge_overlays). Only when two people changed the same sentence does it
ask which to keep.

The bucket is private to xhost, so the server serves the audio itself: to RunPod and
the edges through /download/<job_id> (app.py), to the transcript screen through
/shared/<code>/audio, a link signed for an hour.

Admins (ADMIN_EMAILS) turn links off, replace them, raise someone's weekly quota cap,
and export files to another bucket (EXPORT_S3_*): per file, the audio, the
transcript, the latest edits, the version history and the consents, named as Donate
named them (<id>.opus, <id>.json.gz, ...), people by pseudonym only.

docs/shared-files.md has the decisions behind this.
"""

import asyncio
import gzip
import json
import logging
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from cachetools import TTLCache
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

import hub

logger = logging.getLogger("transcribe_service.shared_files")

ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
# The longest shared file: the transcript screen renders every sentence, and phones
# slow down on much longer ones (docs/shared-files.md).
MAX_SECONDS = float(os.environ.get("SHARED_MAX_HOURS", "3")) * 3600

# What a sharer confirms and what an editor accepts: both point at the ivrit.ai
# license, v2. A new wording gets a new version, and everyone is asked again.
RIGHTS_VERSION = "ivrit-v2-2024-10-01"
LICENSE_VERSION = "ivrit-v2-2024-10-01"
LICENSE_KIND = "dataset-license"

CODE = re.compile(r"^[A-Za-z0-9_-]{16}$")
SPEAKER = re.compile(r"^SPEAKER_(\d{2,3})$")
MAX_SPEAKER = 99
MAX_TEXT = 10_000
MAX_NAMES = 100
MAX_NAME = 100
MAX_SAVE_BYTES = 2 * 1024 * 1024
AUDIO_LINK_SECONDS = 3600
OVERLAY_KEYS = ("edits", "speakerNames", "speakerSwaps")

# Transcripts one person may share from their device a day: nothing is transcribed
# again, so the weekly quota doesn't bound what they put in the bucket.
DEVICE_SHARES_PER_DAY = int(os.environ.get("SHARED_DEVICE_PER_DAY", "10"))

# Rate limits, per person: links that lead nowhere (someone guessing), and saves.
MISSES_PER_HOUR = 30
SAVES_PER_HOUR = 120
SECONDS_BETWEEN_SAVES = 3
_misses = TTLCache(maxsize=10_000, ttl=3600)
_saves = TTLCache(maxsize=10_000, ttl=3600)
_last_save = TTLCache(maxsize=10_000, ttl=SECONDS_BETWEEN_SAVES)

# What saves are checked against (a file's segment count), and overlays already read
# (each version's object is written once, so it never goes stale).
_segment_counts = TTLCache(maxsize=256, ttl=3600)
_overlays = TTLCache(maxsize=512, ttl=3600)


# --- object storage


class Store:
    """One S3-compatible bucket, under a prefix. boto3 is synchronous; each call runs
    in a thread."""

    def __init__(self, *, endpoint: Optional[str], bucket: str, key_id: str, secret: str, region: str, prefix: str):
        self.bucket = bucket
        self.prefix = prefix
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint or None,
            aws_access_key_id=key_id,
            aws_secret_access_key=secret,
            region_name=region or "us-east-1",
            config=Config(
                # A custom endpoint (xhost's gateway, MinIO) is addressed by path.
                s3={"addressing_style": "path"} if endpoint else {},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                retries={"max_attempts": 4, "mode": "standard"},
            ),
        )

    @classmethod
    def from_env(cls, name: str) -> Optional["Store"]:
        """The bucket the <name>_* variables describe, or None when they are not set."""
        bucket = os.environ.get(f"{name}_BUCKET", "").strip()
        key_id = os.environ.get(f"{name}_ACCESS_KEY_ID", "").strip()
        secret = os.environ.get(f"{name}_SECRET_ACCESS_KEY", "").strip()
        if not (bucket and key_id and secret):
            return None
        return cls(
            endpoint=os.environ.get(f"{name}_ENDPOINT", "").strip(),
            bucket=bucket,
            key_id=key_id,
            secret=secret,
            region=os.environ.get(f"{name}_REGION", "").strip(),
            prefix=os.environ.get(f"{name}_PREFIX", "").strip(),
        )

    def _key(self, key: str) -> str:
        return self.prefix + key

    async def put_bytes(self, key: str, data: bytes, content_type: str):
        await asyncio.to_thread(
            self.client.put_object, Bucket=self.bucket, Key=self._key(key), Body=data, ContentType=content_type
        )

    async def put_file(self, key: str, path: str, content_type: str):
        # upload_file sends a large file in parts, never all of it in memory.
        await asyncio.to_thread(
            self.client.upload_file, path, self.bucket, self._key(key), ExtraArgs={"ContentType": content_type}
        )

    async def get_bytes(self, key: str) -> Optional[bytes]:
        def read():
            try:
                return self.client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"].read()
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                    return None
                raise

        return await asyncio.to_thread(read)

    async def download_file(self, key: str, path: str):
        await asyncio.to_thread(self.client.download_file, self.bucket, self._key(key), path)

    async def size(self, key: str) -> Optional[int]:
        def head():
            try:
                return self.client.head_object(Bucket=self.bucket, Key=self._key(key))["ContentLength"]
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
                    return None
                raise

        return await asyncio.to_thread(head)

    async def open(self, key: str, byte_range: Optional[str]):
        """The object, or the part of it a Range header asks for: (body, length,
        content_range or None)."""
        kwargs = {"Bucket": self.bucket, "Key": self._key(key)}
        if byte_range:
            kwargs["Range"] = byte_range
        answer = await asyncio.to_thread(self.client.get_object, **kwargs)
        return answer["Body"], answer["ContentLength"], answer.get("ContentRange")

    async def delete(self, key: str):
        await asyncio.to_thread(self.client.delete_object, Bucket=self.bucket, Key=self._key(key))

    async def copy_to(self, other: "Store", key: str, other_key: str, content_type: str):
        """An object into another bucket (another account, perhaps), streamed in parts,
        so a long recording never sits whole in memory."""

        def copy():
            body = self.client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"]
            other.client.upload_fileobj(
                body, other.bucket, other._key(other_key), ExtraArgs={"ContentType": content_type}
            )

        await asyncio.to_thread(copy)


store: Optional[Store] = Store.from_env("S3")


def enabled() -> bool:
    """Shared files need the app's bucket; without it they are off, not broken."""
    return store is not None


def audio_key(shared_id: str) -> str:
    return f"shared/{shared_id}/audio.opus"


def results_key(shared_id: str) -> str:
    return f"shared/{shared_id}/results.json.gz"


def version_key(shared_id: str) -> str:
    return f"shared/{shared_id}/versions/{uuid.uuid4()}.json.gz"


def gzipped_json(value) -> bytes:
    return gzip.compress(json.dumps(value, ensure_ascii=False).encode("utf-8"))


# --- who may do what


def person(email: str) -> str:
    """An address as everything here keys people: trimmed, lower case."""
    return email.strip().lower()


def is_admin(email: Optional[str]) -> bool:
    return bool(email) and person(email) in ADMIN_EMAILS


def hours(seconds: float) -> float:
    return round(seconds / 3600, 2)


def refusal(key: str, status: int, **extra) -> JSONResponse:
    return JSONResponse({"error": key, "i18n_key": key, **extra}, status_code=status)


# --- the edits overlay: checking a save, and merging it with others'


def empty_overlay() -> dict:
    return {key: {} for key in OVERLAY_KEYS}


def normalize_overlay(data: Optional[dict]) -> dict:
    data = data or {}
    return {key: dict(data.get(key) or {}) for key in OVERLAY_KEYS}


def checked_overlay(body: dict, segment_count: int) -> dict:
    """The overlay a save carries, as the editor writes it (transcript.js), or
    ValueError naming what is wrong with it."""
    out = empty_overlay()
    for key in OVERLAY_KEYS:
        value = body.get(key) or {}
        if not isinstance(value, dict):
            raise ValueError(f"{key} is not an object")
        out[key] = value

    def segment_index(text) -> str:
        if not (isinstance(text, str) and text.isdigit() and int(text) < segment_count):
            raise ValueError(f"no sentence {text!r}")
        return str(int(text))

    def speaker(text) -> str:
        match = SPEAKER.match(text) if isinstance(text, str) else None
        if not match or int(match.group(1)) > MAX_SPEAKER:
            raise ValueError(f"not a speaker: {text!r}")
        return text

    edits = {}
    for index, text in out["edits"].items():
        if not isinstance(text, str) or len(text) > MAX_TEXT:
            raise ValueError("a sentence's text is not text, or too long")
        edits[segment_index(index)] = text
    swaps = {segment_index(index): speaker(who) for index, who in out["speakerSwaps"].items()}
    if len(out["speakerNames"]) > MAX_NAMES:
        raise ValueError("too many speaker names")
    names = {}
    for who, name in out["speakerNames"].items():
        if not isinstance(name, str) or len(name) > MAX_NAME:
            raise ValueError("a speaker's name is not text, or too long")
        names[speaker(who)] = name
    return {"edits": edits, "speakerNames": names, "speakerSwaps": swaps}


_MISSING = object()


def merge_overlays(base: dict, latest: dict, mine: dict, resolve: Optional[str]):
    """Mine (a save that started from base) merged with latest (what is saved now):
    entry by entry, a sentence's text, a speaker's name, a sentence's speaker. Where
    only one side changed an entry since base, that side's value; where both changed
    it to different values, a conflict - unless resolve says whose to keep ("mine",
    "theirs"). A missing entry means "as transcribed", compared like any value.
    Returns (merged, conflicts), conflicts a list of {map, key, theirs, mine}."""
    merged = empty_overlay()
    conflicts = []
    for name in OVERLAY_KEYS:
        b, l, m = base[name], latest[name], mine[name]
        for key in sorted(set(b) | set(l) | set(m), key=lambda k: (len(k), k)):
            bv, lv, mv = b.get(key, _MISSING), l.get(key, _MISSING), m.get(key, _MISSING)
            if mv == bv:
                value = lv
            elif lv == bv or lv == mv:
                value = mv
            elif resolve == "mine":
                value = mv
            elif resolve == "theirs":
                value = lv
            else:
                conflicts.append(
                    {
                        "map": name,
                        "key": key,
                        "theirs": None if lv is _MISSING else lv,
                        "mine": None if mv is _MISSING else mv,
                    }
                )
                continue
            if value is not _MISSING:
                merged[name][key] = value
    return merged, conflicts


# --- reading what is stored


async def segment_count(shared_id: str) -> int:
    """How many sentences the transcript has (what saves are checked against)."""
    count = _segment_counts.get(shared_id)
    if count is None:
        raw = await store.get_bytes(results_key(shared_id))
        count = len(json.loads(gzip.decompress(raw))["results"]) if raw else 0
        _segment_counts[shared_id] = count
    return count


async def overlay_at(db, shared_id: str, version: int) -> dict:
    """The edits as saved in this version (0: none yet)."""
    if version <= 0:
        return empty_overlay()
    row = await db.get_shared_version(shared_id, version)
    if row is None:
        raise LookupError(f"no version {version}")
    key = row["object_key"]
    overlay = _overlays.get(key)
    if overlay is None:
        raw = await store.get_bytes(key)
        overlay = normalize_overlay(json.loads(gzip.decompress(raw)))
        _overlays[key] = overlay
    return overlay


# --- the upload's part (called from app.py's upload path)


def upload_refusal(email: Optional[str], rights_confirmed: bool) -> Optional[JSONResponse]:
    """Why this upload may not be shared, or None. The file's length is checked once
    it is known (prepare_job)."""
    if not enabled():
        return refusal("errorSharedUnavailable", 503)
    if not email:
        return refusal("errorNotAuthenticated", 401)
    if not rights_confirmed:
        return refusal("errorRightsRequired", 400)
    return None


async def device_share_refusal(db, email: str) -> Optional[JSONResponse]:
    """The refusal of one more share from the device today, or None."""
    since = int(time.time()) - 24 * 3600
    if await db.count_shared_by(person(email), "device", since) < DEVICE_SHARES_PER_DAY:
        return None
    return refusal("errorSharedDailyLimit", 429, i18n_vars={"count": DEVICE_SHARES_PER_DAY})


def too_long(duration: float) -> Optional[dict]:
    """The refusal of a file too long to share, or None."""
    if duration <= MAX_SECONDS:
        return None
    return {
        "error": "errorSharedTooLong",
        "i18n_key": "errorSharedTooLong",
        "status_code": 413,
        "i18n_vars": {"maxHours": hours(MAX_SECONDS), "fileHours": hours(duration)},
    }


async def prepare_job(*, duration: float, audio_path: str):
    """A transcoded shared upload, before it is queued: its length checked, its audio
    in the bucket. (True, shared_id) or (False, error payload); on refusal nothing is
    left behind."""
    refused = too_long(duration)
    if refused:
        return False, refused
    shared_id = str(uuid.uuid4())
    try:
        await store.put_file(audio_key(shared_id), audio_path, "audio/ogg")
    except Exception as e:
        logger.error("Could not keep shared audio %s: %r", shared_id, e)
        return False, {"error": "errorServerBusy", "i18n_key": "errorServerBusy", "status_code": 503}
    return True, shared_id


async def abandon_job(shared_id: str):
    """A prepared upload that was not queued after all: its audio gone."""
    try:
        await store.delete(audio_key(shared_id))
    except Exception as e:
        logger.warning("Could not delete abandoned shared audio %s: %r", shared_id, e)


async def commit_job(
    db, *, shared_id: str, email: str, filename: str, language: str, duration: float, rights_confirmed_at: int
) -> str:
    """The queued job's file, recorded: its link's code."""
    code = secrets.token_urlsafe(12)
    now = int(time.time())
    await db.add_shared_file(
        shared_id,
        code,
        person(email),
        filename,
        language,
        duration,
        "upload",
        now,
        None,
        rights_confirmed_at,
        RIGHTS_VERSION,
    )
    return code


async def restore_audio(shared_id: str, path: str):
    """The job's audio, back from the bucket (its server restarted since the upload)."""
    await store.download_file(audio_key(shared_id), path)


async def store_results(
    db,
    *,
    shared_id: str,
    job_id: str,
    filename: str,
    language: str,
    duration: float,
    completed_at: datetime,
    results: list,
):
    """The finished transcript, in the format of Drive's results file."""
    payload = {
        "results_id": shared_id,
        "job_id": job_id,
        "source_filename": filename,
        "language": language,
        "duration_seconds": duration,
        "completed_at": completed_at.isoformat(),
        "toc_version": os.environ.get("TOC_VER", "1.0"),
        "results": results,
    }
    await put_results(shared_id, payload)
    await db.set_shared_ready(shared_id, int(time.time()))


async def put_results(shared_id: str, payload: dict):
    await store.put_bytes(results_key(shared_id), gzipped_json(payload), "application/gzip")


async def job_failed(db, *, shared_id: str, reason: Optional[str]):
    """A job that will bring no transcript: the reason, for the person who shared it
    (the quota it was charged comes back as any failed file's does). Never raises (it
    runs on the job's failure path)."""
    try:
        await db.set_shared_failed(shared_id, reason or "errorTranscriptionFailed")
    except Exception as e:
        logger.error("Recording the failure of shared file %s failed: %r", shared_id, e)


async def create_shared(
    db,
    *,
    email: str,
    filename: str,
    language: str,
    duration: float,
    origin: str,
    opus_path: str,
    results: list,
    overlay: dict,
    rights_confirmed_at: int,
) -> str:
    """A transcript someone already has (in Drive, or on their device), shared as it
    is: its audio and transcript into the bucket, its edits so far as the first
    version. Its link's code. On failure nothing is left behind, and it raises."""
    email = person(email)
    shared_id = str(uuid.uuid4())
    now = int(time.time())
    payload = {
        "results_id": shared_id,
        "source_filename": filename,
        "language": language,
        "duration_seconds": duration,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "toc_version": os.environ.get("TOC_VER", "1.0"),
        "results": results,
    }
    first_version = version_key(shared_id) if overlay != empty_overlay() else None
    keys = [audio_key(shared_id), results_key(shared_id)] + ([first_version] if first_version else [])
    try:
        await store.put_file(audio_key(shared_id), opus_path, "audio/ogg")
        await put_results(shared_id, payload)
        if first_version:
            document = {**overlay, "version": 1, "base": 0, "saved_by": email, "saved_at": now}
            await store.put_bytes(first_version, gzipped_json(document), "application/gzip")
        code = secrets.token_urlsafe(12)
        await db.add_shared_file(
            shared_id,
            code,
            email,
            filename,
            language,
            duration,
            origin,
            now,
            now,
            rights_confirmed_at,
            RIGHTS_VERSION,
        )
        if first_version:
            await db.add_shared_version(shared_id, 1, 0, first_version, email, now)
    except Exception:
        for key in keys:
            try:
                await store.delete(key)
            except Exception as e:
                logger.warning("Could not delete %s after a failed share: %r", key, e)
        raise
    return code


# --- export


async def export_files(db, target: Store, shared_ids: list):
    """Each file to the export bucket, one after another, under <prefix><id>/: what
    Donate put in its archive, as separate objects, plus the version history.
    A file's folder is replaced by its present state each time it is exported."""
    for shared_id in shared_ids:
        try:
            await export_one(db, target, shared_id)
        except Exception as e:
            logger.error("Exporting shared file %s failed: %r", shared_id, e)
            await db.set_shared_export_error(shared_id, type(e).__name__)


async def export_one(db, target: Store, shared_id: str):
    f = await db.get_shared(shared_id)
    if f is None or f["ready_at"] is None:
        await db.set_shared_export_error(shared_id, "not_ready")
        return
    now = int(time.time())
    folder = f"{shared_id}/"
    await store.copy_to(target, audio_key(shared_id), f"{folder}{shared_id}.opus", "audio/ogg")
    await store.copy_to(target, results_key(shared_id), f"{folder}{shared_id}.json.gz", "application/gzip")
    version = f["version"] or 0
    if version:
        overlay = await overlay_at(db, shared_id, version)
        await target.put_bytes(f"{folder}{shared_id}.edits.json.gz", gzipped_json(overlay), "application/gzip")
    versions = await db.list_shared_versions(shared_id)
    editors = []
    for email in sorted({v["saved_by"] for v in versions}):
        consent = await db.get_consent(email, LICENSE_KIND, LICENSE_VERSION)
        editors.append(
            {
                "pseudonym": await db.pseudonym_for(email, now),
                "license_version": LICENSE_VERSION,
                "accepted_at": iso(consent["accepted_at"]) if consent else None,
            }
        )
    desc = {
        "user_email": await db.pseudonym_for(f["uploader_email"], now),
        "submitted_at": iso(f["rights_confirmed_at"]),
        "checkbox_confirmed": True,
        "original_filename": f["source_filename"],
        "results_id": shared_id,
        "language": f["language"],
        "rights_text_version": f["rights_text_version"],
        "shared_code": f["code"],
        "editors": editors,
    }
    history = [
        {
            "version": v["version"],
            "base": v["base"],
            "saved_by": await db.pseudonym_for(v["saved_by"], now),
            "saved_at": iso(v["saved_at"]),
        }
        for v in versions
    ]
    await target.put_bytes(
        f"{folder}{shared_id}.desc.json",
        json.dumps(desc, ensure_ascii=False, indent=2).encode("utf-8"),
        "application/json",
    )
    await target.put_bytes(
        f"{folder}{shared_id}.versions.json",
        json.dumps(history, ensure_ascii=False, indent=2).encode("utf-8"),
        "application/json",
    )
    await db.set_shared_exported(shared_id, now, version)


def iso(ts: Optional[int]) -> Optional[str]:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z") if ts else None


def codes_from(texts: list) -> list:
    """Codes, or ids, out of what an admin pasted: links (…/s/<code>), codes, ids."""
    out = []
    for text in texts:
        text = str(text or "").strip().rstrip("/")
        if not text:
            continue
        out.append(text.rsplit("/s/", 1)[-1].split("#")[0].split("?")[0])
    return out


# --- the routes


def install(app: FastAPI, db, app_user, quota):
    """The shared files' API. app_user(request) is who is asking (an email, or None).
    quota is someone's weekly quota, wherever it is kept (the hub, or this server):
    await quota.read(email) -> {remaining_seconds, cap_seconds, custom}, and
    await quota.set_cap(email, cap_seconds or None for the default)."""
    export_target = Store.from_env("EXPORT_S3")
    background: set = set()

    async def signed_in(request: Request):
        email = await app_user(request)
        return person(email) if email else None

    def signed_out() -> JSONResponse:
        return JSONResponse({"error": "signed_out"}, status_code=401)

    def no_store(body, status_code: int = 200) -> JSONResponse:
        return JSONResponse(body, status_code=status_code, headers={"Cache-Control": "no-store"})

    def too_often(cache: TTLCache, key, limit: int) -> bool:
        cache[key] = cache.get(key, 0) + 1
        return cache[key] > limit

    async def file_for(code: str, email: str):
        """The shared file this link names, for this person, or the answer to give."""
        if not enabled():
            return None, refusal("errorSharedUnavailable", 503)
        if _misses.get(email, 0) >= MISSES_PER_HOUR:
            return None, refusal("errorTooManyRequests", 429)
        f = await db.get_shared_by_code(code) if CODE.match(code) else None
        if f is None:
            too_often(_misses, email, MISSES_PER_HOUR)
            return None, refusal("sharedNotFound", 404)
        if not f["link_enabled"] and not is_admin(email):
            return None, refusal("sharedLinkOff", 410)
        return f, None

    def card(f: dict) -> dict:
        """What a list shows of a file."""
        return {
            "code": f["code"],
            "source_filename": f["source_filename"],
            "language": f["language"],
            "created_at": f["created_at"],
            "duration_seconds": f["duration_seconds"],
            "ready": f["ready_at"] is not None,
            "failed": f["failure_reason"],
            "link_enabled": bool(f["link_enabled"]),
            "version": f["version"] or 0,
            "saved_at": f["saved_at"],
        }

    @app.get("/shared/whoami", include_in_schema=False)
    async def whoami(request: Request):
        email = await signed_in(request)
        if not email:
            return signed_out()
        return no_store(
            {
                "email": email,
                "enabled": enabled(),
                "admin": is_admin(email),
                "maxHours": hours(MAX_SECONDS),
                "licenseAccepted": await db.get_consent(email, LICENSE_KIND, LICENSE_VERSION) is not None,
                "licenseVersion": LICENSE_VERSION,
                "rightsVersion": RIGHTS_VERSION,
            }
        )

    @app.get("/shared/mine", include_in_schema=False)
    async def mine(request: Request):
        email = await signed_in(request)
        if not email:
            return signed_out()
        return no_store({"files": [card(f) for f in await db.list_shared_by(email)]})

    @app.get("/shared/{code}", include_in_schema=False)
    async def open_file(code: str, request: Request):
        email = await signed_in(request)
        if not email:
            return signed_out()
        f, answer = await file_for(code, email)
        if answer:
            return answer
        body = {
            **card(f),
            "licenseAccepted": await db.get_consent(email, LICENSE_KIND, LICENSE_VERSION) is not None,
            "licenseVersion": LICENSE_VERSION,
        }
        if f["ready_at"] is not None:
            token = hub.media_token("shared:" + f["id"], AUDIO_LINK_SECONDS)
            body["audioUrl"] = f"/shared/{code}/audio?t={token}"
            body["completed_at"] = f["ready_at"]
        return no_store(body)

    @app.api_route("/shared/{code}/audio", methods=["GET", "HEAD"], include_in_schema=False)
    async def audio(code: str, request: Request):
        """The file's audio, for the transcript screen's player (which cannot send a
        sign-in): by a link signed for an hour, with ranges, so it can seek."""
        f = await db.get_shared_by_code(code) if enabled() and CODE.match(code) else None
        if f is None or not hub.media_token_valid("shared:" + f["id"], request.query_params.get("t")):
            return Response(status_code=403)
        if not f["link_enabled"]:
            return Response(status_code=410)
        if request.method == "HEAD":
            size = await store.size(audio_key(f["id"]))
            if size is None:
                return Response(status_code=404)
            return Response(
                headers={
                    "Content-Length": str(size),
                    "Accept-Ranges": "bytes",
                    "Content-Type": "audio/ogg",
                    "Cache-Control": "private, no-store",
                }
            )
        byte_range = request.headers.get("range")
        try:
            body, length, content_range = await store.open(audio_key(f["id"]), byte_range)
        except ClientError as e:
            error = e.response.get("Error", {}).get("Code")
            if error == "InvalidRange":
                return Response(status_code=416)
            if error in ("NoSuchKey", "404"):
                return Response(status_code=404)
            raise

        async def chunks():
            try:
                while chunk := await asyncio.to_thread(body.read, 1 << 20):
                    yield chunk
            finally:
                body.close()

        headers = {"Content-Length": str(length), "Accept-Ranges": "bytes", "Cache-Control": "private, no-store"}
        if content_range:
            headers["Content-Range"] = content_range
        return StreamingResponse(
            chunks(), status_code=206 if content_range else 200, media_type="audio/ogg", headers=headers
        )

    @app.get("/shared/{code}/results", include_in_schema=False)
    async def results(code: str, request: Request):
        email = await signed_in(request)
        if not email:
            return signed_out()
        f, answer = await file_for(code, email)
        if answer:
            return answer
        if f["ready_at"] is None:
            return refusal("sharedNotReady", 409)
        raw = await store.get_bytes(results_key(f["id"]))
        if raw is None:
            return refusal("sharedNotFound", 404)
        return Response(raw, media_type="application/gzip", headers={"Cache-Control": "private, no-store"})

    @app.get("/shared/{code}/edits", include_in_schema=False)
    async def edits(code: str, request: Request):
        email = await signed_in(request)
        if not email:
            return signed_out()
        f, answer = await file_for(code, email)
        if answer:
            return answer
        version = f["version"] or 0
        return no_store({"version": version, "saved_at": f["saved_at"], **(await overlay_at(db, f["id"], version))})

    @app.post("/shared/{code}/versions", include_in_schema=False)
    async def save(code: str, request: Request):
        """A save of the edits: {base, edits, speakerNames, speakerSwaps, resolve?}.
        Merged with what others saved since base; 201 with the merged edits, 200 if
        it changed nothing, 409 listing the sentences two people changed."""
        email = await signed_in(request)
        if not email:
            return signed_out()
        f, answer = await file_for(code, email)
        if answer:
            return answer
        if f["ready_at"] is None:
            return refusal("sharedNotReady", 409)
        if await db.get_consent(email, LICENSE_KIND, LICENSE_VERSION) is None:
            return refusal("licenseRequired", 403)
        if (email, f["id"]) in _last_save or too_often(_saves, email, SAVES_PER_HOUR):
            return refusal("errorTooManyRequests", 429)
        raw = await request.body()
        if len(raw) > MAX_SAVE_BYTES:
            return refusal("errorEditsTooLarge", 413)
        try:
            body = json.loads(raw)
            base = int(body.get("base"))
            resolve = body.get("resolve")
            if base < 0 or resolve not in (None, "mine", "theirs"):
                raise ValueError("base or resolve")
            mine_ = checked_overlay(body, await segment_count(f["id"]))
        except (ValueError, TypeError, AttributeError) as e:
            logger.info("Refused a save of shared file %s: %s", f["id"], e)
            return refusal("errorEditsInvalid", 400)

        for _ in range(3):
            latest = await db.latest_shared_version(f["id"])
            latest_version = latest["version"] if latest else 0
            if base > latest_version:
                return refusal("errorEditsInvalid", 400)
            base_overlay = await overlay_at(db, f["id"], base)
            latest_overlay = await overlay_at(db, f["id"], latest_version)
            merged, conflicts = merge_overlays(base_overlay, latest_overlay, mine_, resolve)
            if conflicts:
                return JSONResponse(
                    {
                        "error": "sharedConflict",
                        "i18n_key": "sharedConflict",
                        "conflicts": conflicts,
                        "latest": {"version": latest_version, "saved_at": latest["saved_at"] if latest else None},
                    },
                    status_code=409,
                )
            if merged == latest_overlay:
                return no_store(
                    {
                        "version": latest_version,
                        "saved_at": latest["saved_at"] if latest else None,
                        "overlay": merged,
                        "unchanged": True,
                    }
                )
            now = int(time.time())
            key = version_key(f["id"])
            # The object first: a number is claimed only for a save already kept.
            document = {**merged, "version": latest_version + 1, "base": base, "saved_by": email, "saved_at": now}
            await store.put_bytes(key, gzipped_json(document), "application/gzip")
            if await db.add_shared_version(f["id"], latest_version + 1, base, key, email, now):
                _overlays[key] = merged
                # Only a save that made a version counts: settling a conflict right
                # after it was reported is not saving too often.
                _last_save[(email, f["id"])] = True
                return no_store(
                    {
                        "version": latest_version + 1,
                        "saved_at": now,
                        "overlay": merged,
                        "mergedOthers": latest_overlay != base_overlay,
                    },
                    status_code=201,
                )
            # Someone saved this very moment: merge with theirs too.
        return refusal("errorServerBusy", 503)

    @app.post("/consents/dataset-license", include_in_schema=False)
    async def accept_license(request: Request):
        email = await signed_in(request)
        if not email:
            return signed_out()
        body = await request.json()
        if (body or {}).get("version") != LICENSE_VERSION:
            return refusal("errorLicenseVersion", 409, licenseVersion=LICENSE_VERSION)
        await db.add_consent(email, LICENSE_KIND, LICENSE_VERSION, int(time.time()))
        return no_store({"accepted": True})

    # --- admins

    async def admin(request: Request):
        email = await signed_in(request)
        if not email:
            return None, signed_out()
        if not enabled() or not is_admin(email):
            return None, refusal("errorNotAdmin", 403)
        return email, None

    def address(text) -> Optional[str]:
        text = str(text or "").strip().lower()
        return text if re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", text) and len(text) <= 254 else None

    async def numbers(email: str) -> dict:
        q = await quota.read(email)
        return {
            "email": email,
            "remaining_hours": hours(q["remaining_seconds"]),
            "cap_hours": hours(q["cap_seconds"]),
            "custom": bool(q["custom"]),
        }

    @app.get("/admin/quota", include_in_schema=False)
    async def quota_caps(request: Request):
        """The caps admins raised, each with where its bucket stands now."""
        _, answer = await admin(request)
        if answer:
            return answer
        caps = []
        for row in await db.list_quota_caps():
            caps.append(
                {**(await numbers(row["email"])), "note": row["note"], "set_by": row["set_by"], "set_at": row["set_at"]}
            )
        return no_store({"caps": caps})

    @app.get("/admin/quota/{who}", include_in_schema=False)
    async def quota_of(who: str, request: Request):
        _, answer = await admin(request)
        if answer:
            return answer
        who = address(who)
        if not who:
            return refusal("errorInvalidEmail", 400)
        return no_store(await numbers(who))

    @app.post("/admin/quota/{who}", include_in_schema=False)
    async def set_quota_cap(who: str, request: Request):
        """{hours, note?}: this person's weekly cap, in place of everyone's (raising it
        gives them the difference at once); {hours: null}: back to everyone's."""
        email, answer = await admin(request)
        if answer:
            return answer
        who = address(who)
        body = await request.json() or {}
        amount = body.get("hours")
        if amount is not None:
            try:
                amount = float(amount)
            except (TypeError, ValueError):
                amount = -1
            if not (0 < amount <= 10_000):
                return refusal("errorInvalidHours", 400)
        if not who:
            return refusal("errorInvalidEmail", 400)
        note = str(body.get("note") or "").strip()[:300] or None
        await quota.set_cap(who, None if amount is None else amount * 3600)
        if amount is None:
            await db.remove_quota_cap(who)
        else:
            await db.set_quota_cap(who, amount * 3600, note, email, int(time.time()))
        logger.info(
            "Quota cap: %s set %s's to %s (%s)",
            email,
            who,
            "the default" if amount is None else f"{amount:g} hours",
            note or "no note",
        )
        return no_store(await numbers(who))

    @app.get("/admin/shared", include_in_schema=False)
    async def all_files(request: Request):
        _, answer = await admin(request)
        if answer:
            return answer
        files = await db.list_shared()
        return no_store(
            {
                "exportConfigured": export_target is not None,
                "files": [
                    {
                        **card(f),
                        "id": f["id"],
                        "uploader_email": f["uploader_email"],
                        "origin": f["origin"],
                        "saved_by": f["saved_by"],
                        "exported_at": f["exported_at"],
                        "exported_version": f["exported_version"],
                        "export_error": f["export_error"],
                    }
                    for f in files
                ],
            }
        )

    @app.post("/admin/shared/{shared_id}/link", include_in_schema=False)
    async def link(shared_id: str, request: Request):
        """{enabled: bool} turns the link off or on; {newCode: true} replaces it, so a
        link that leaked leads nowhere."""
        _, answer = await admin(request)
        if answer:
            return answer
        f = await db.get_shared(shared_id)
        if f is None:
            return refusal("sharedNotFound", 404)
        body = await request.json() or {}
        if body.get("newCode"):
            await db.set_shared_code(shared_id, secrets.token_urlsafe(12))
        if "enabled" in body:
            await db.set_shared_link(shared_id, bool(body["enabled"]))
        f = await db.get_shared(shared_id)
        return no_store({"code": f["code"], "link_enabled": bool(f["link_enabled"])})

    @app.post("/admin/export", include_in_schema=False)
    async def export(request: Request):
        """{codes: [link, code or id, …]} or {all: true}: those files to the export
        bucket, in the background. The file list shows how each went."""
        _, answer = await admin(request)
        if answer:
            return answer
        if export_target is None:
            return refusal("exportNotConfigured", 503)
        body = await request.json() or {}
        files = await db.list_shared()
        if body.get("all"):
            chosen = [f["id"] for f in files if f["ready_at"] is not None]
        else:
            wanted = set(codes_from(body.get("codes") or []))
            chosen = [f["id"] for f in files if f["code"] in wanted or f["id"] in wanted]
        if not chosen:
            return refusal("exportNothing", 400)
        task = asyncio.create_task(export_files(db, export_target, chosen))
        background.add(task)
        task.add_done_callback(background.discard)
        return no_store({"total": len(chosen)}, status_code=202)
