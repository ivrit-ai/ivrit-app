"""The app's side of the shared transcription scheduler: Eliezer's hub.

Transcription capacity is shared between Eliezer's voice messages and the app's
files, so neither decides alone when a file goes to the GPUs. Instead the hub hands
out credits (status_site/credits.py in the eliezer repo): this server registers each
transcoded file there and keeps the file; the hub grants a credit when a slot is
free, in a fair order across everyone; this server then sends the file to RunPod
(by a signed link to /download), or, when the credit is from the hub's own GPUs (the
"edges" pool), hands it to the hub for an edge to fetch and transcribe the same way;
it reports progress while it runs, and returns the credit with the outcome. Quota is the hub's too: it charges a job when registered
and refunds it if the job ends with no transcript. On the stop signal (a deploy) it gives
the credits it holds back unfinished instead, and the next server, granted them at once,
picks each job up where it runs (app.hand_back_credits).

On by setting HUB_URL and APP_SERVER_TOKEN; without them (local mode, development)
the server schedules in its own memory, as before.
"""

import asyncio
import contextvars
import hashlib
import hmac
import logging
import os
import socket
import time
from typing import Optional

import aiohttp
import ivrit.audio as ivrit_audio
from ivrit.types import Segment

logger = logging.getLogger("transcribe_service.hub")

HUB_URL = os.environ.get("HUB_URL", "").rstrip("/")
# The pool of credits whose files Eliezer's edges transcribe (edge_files.py in the
# eliezer repo).
EDGES = "edges"
APP_SERVER_TOKEN = os.environ.get("APP_SERVER_TOKEN", "")
ENABLED = bool(HUB_URL and APP_SERVER_TOKEN)
# Which app server's jobs these are, when more than one shares the hub (staging
# beside production): each registers its jobs with this name and is granted only
# its own. Empty for production. Needs a hub that knows it; an older hub ignores it
# and would grant any server any job, so set it only once the hub has it.
APP = os.environ.get("HUB_APP", "").strip()
INSTANCE = os.environ.get("XHOSTD_INSTANCE_ID") or socket.gethostname()

# How long RunPod may take to start fetching a file after it is submitted. Credits
# keep RunPod from queueing, so this is generous.
MEDIA_LINK_SECONDS = 6 * 3600

# Set on the stop signal (app.hand_back_credits): the jobs this server runs are moving
# to the next server, not ending.
stopping = False


class HubError(Exception):
    def __init__(self, status: int, detail):
        super().__init__(f"hub answered {status}: {detail}")
        self.status = status
        self.detail = detail


def owner_of(user_email: str) -> str:
    """Who a job belongs to, at the hub: fairness, per-owner caps and quota."""
    return "e:" + user_email.strip().lower()


class HubClient:
    def __init__(self):
        self._session: Optional[aiohttp.ClientSession] = None

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(headers={
                "Authorization": f"Bearer {APP_SERVER_TOKEN}",
                "X-Instance-Id": INSTANCE,
            })
        return self._session

    async def close(self):
        if self._session is not None:
            await self._session.close()

    async def _call(self, method, path, *, json=None, params=None, timeout=30, ok=(200, 201)):
        async with self._http().request(
            method, HUB_URL + path, json=json, params=params,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            try:
                body = await response.json(content_type=None)
            except ValueError:
                body = None
            if response.status not in ok:
                raise HubError(response.status, (body or {}).get("detail") if isinstance(body, dict) else body)
            return response.status, body

    async def register(self, job_id, owner, duration, *, byok, spec, max_running=1):
        """The job, with its queue position and estimate. HubError 402 (quota, with
        remaining_seconds and wait_seconds) or 429 (too many waiting) on refusal."""
        payload = {
            "job_id": job_id, "owner": owner, "duration": duration, "byok": byok,
            "charge": not byok, "max_running": max_running, "spec": spec,
        }
        if APP:
            payload["app"] = APP
        _, body = await self._call("POST", "/credits/jobs", json=payload)
        return body

    async def wait(self, max_jobs, wait_seconds, byok=True):
        payload = {"max": max_jobs, "wait": wait_seconds, "byok": byok}
        if APP:
            payload["app"] = APP
        _, body = await self._call("POST", "/credits/wait", json=payload, timeout=wait_seconds + 30)
        return body["grants"]

    async def progress(self, handle, *, stage=None, percent=None, eta_s=None, backend_ref=None):
        """{cancel} - or None when the credit is no longer this server's."""
        try:
            _, body = await self._call("POST", "/credits/progress", json={
                "handle": handle, "stage": stage, "percent": percent, "eta_s": eta_s,
                "backend_ref": backend_ref,
            })
        except HubError as e:
            if e.status == 409:
                return None
            raise
        return body

    async def done(self, handle, status, *, error=None, duration=None):
        """Return the credit. Retried, since a lost answer would leave the job to be
        granted again; the hub accepts a repeat."""
        for attempt in range(5):
            try:
                await self._call("POST", "/credits/done", json={
                    "handle": handle, "status": status, "error": error, "duration": duration,
                }, ok=(200, 409))
                return
            except (aiohttp.ClientError, asyncio.TimeoutError, HubError) as e:
                logger.warning("returning credit %s failed (attempt %s): %s", handle, attempt + 1, e)
                await asyncio.sleep(2 * (attempt + 1))

    async def release(self, handle):
        await self._call("POST", "/credits/release", json={"handle": handle})

    async def cancel(self, job_id, owner):
        _, body = await self._call("POST", "/credits/cancel", json={"job_id": job_id, "owner": owner})
        return body["state"]

    async def jobs(self, owner=None, ids=None):
        params = {"owner": owner} if owner else {"ids": ",".join(ids or [])}
        _, body = await self._call("GET", "/credits/jobs", params=params)
        return body["jobs"]

    async def quota(self, owner):
        """{remaining_seconds, cap_seconds, refill_per_second, custom}."""
        _, body = await self._call("GET", "/credits/quota", params={"owner": owner})
        return body

    async def set_cap(self, owner, cap_seconds):
        """The owner's weekly cap, in place of everyone's (None: back to everyone's)."""
        _, body = await self._call("POST", "/credits/quota", json={"owner": owner, "cap_seconds": cap_seconds})
        return body

    async def submit_task(self, handle, spec):
        """Have an edge transcribe the job of this (edges) credit: spec is what RunPod
        would be sent - url, model, engine, diarize."""
        await self._call("POST", "/credits/task", json={"handle": handle, "spec": spec})

    async def task(self, job_id):
        """The job's edge task - {status, attempts, progress?, error?, segments?} - or
        None if it has none."""
        try:
            _, body = await self._call("GET", f"/credits/task/{job_id}", timeout=120)
        except HubError as e:
            if e.status == 404:
                return None
            raise
        return body

    async def status(self):
        _, body = await self._call("GET", "/credits/status")
        return body


client = HubClient()


# --- RunPod job ids
#
# A job's RunPod id is what lets a restarted server pick up a transcription already
# running instead of paying for it twice. ivrit submits the job deep inside
# transcribe_async; this subclass reports the id to whoever started that call.

_on_submit = contextvars.ContextVar("on_runpod_submit", default=None)


class _ReportingRunPodJob(ivrit_audio.AsyncRunPodJob):
    async def submit(self):
        await super().submit()
        report = _on_submit.get()
        if report and self.job_id:
            report(self.job_id, self.endpoint_id)

    async def cancel(self):
        # ivrit cancels the run whenever its stream is left, as it is when the stop signal
        # stops the job here: then the run carries on, for the next server to reattach to.
        if stopping:
            return None
        return await super().cancel()


ivrit_audio.AsyncRunPodJob = _ReportingRunPodJob


def report_runpod_submissions(callback):
    """Call callback(runpod_job_id, endpoint_id) for RunPod jobs this task submits."""
    _on_submit.set(callback)


async def attach_runpod(api_key, endpoint_id, runpod_job_id, poll_seconds=5):
    """The segments of a RunPod job submitted earlier, once it finishes: the worker
    keeps its whole output (return_aggregate_stream), so nothing streamed to a server
    that has since restarted is lost."""
    job = ivrit_audio.AsyncRunPodJob(api_key, endpoint_id, payload=None)
    job.job_id = runpod_job_id
    while True:
        body = await job.status_body()
        state = body.get("status")
        if state in ("IN_QUEUE", "IN_PROGRESS"):
            await asyncio.sleep(poll_seconds)
            continue
        if state != "COMPLETED":
            raise Exception(f"RunPod job {state}: {body.get('error')}")
        for chunk in body.get("output") or []:
            for entry in chunk if isinstance(chunk, list) else []:
                if entry.get("type") == "segments":
                    for element in entry["data"]:
                        yield Segment(**element)
                elif entry.get("type") == "error":
                    raise Exception(f"RunPod error: {entry.get('data')}")
        return


async def cancel_runpod(api_key, endpoint_id, runpod_job_id):
    job = ivrit_audio.AsyncRunPodJob(api_key, endpoint_id, payload=None)
    job.job_id = runpod_job_id
    try:
        await job.cancel()
    except Exception as e:
        logger.warning("cancelling RunPod job %s failed: %s", runpod_job_id, e)


# --- Eliezer's edges

async def transcribe_on_edge(entry, job_id, spec, *, attach, on_progress, poll_seconds=3):
    """The segments of a job an edge transcribes, as RunPod would send them: handed to
    the hub under the job's credit (entry["handle"]), or, with attach, the task handed
    over before this server restarted, if the hub still has it; then polled until done."""
    task = await client.task(job_id) if attach else None
    if task is None or task["status"] == "failed":
        await client.submit_task(entry["handle"], spec)
    while True:
        task = await client.task(job_id)
        if task is None:
            raise Exception("edge task gone")
        if task["status"] == "done":
            for element in task.get("segments") or []:
                yield Segment(**element)
            return
        if task["status"] == "failed":
            raise Exception(f"edge task failed: {task.get('error')}")
        progress = task.get("progress") or {}
        if progress.get("percent") is not None:
            on_progress({"step_fraction": progress["percent"] / 100, "description": progress.get("stage") or ""})
        await asyncio.sleep(poll_seconds)


# --- signed links to the media, for RunPod and the edges

def _media_key() -> bytes:
    secret = os.environ.get("MEDIA_LINK_KEY") or os.environ.get("SESSION_ENCRYPTION_KEY") or ""
    return hashlib.sha256(b"media-link:" + secret.encode()).digest()


def media_token(job_id: str, ttl: int = MEDIA_LINK_SECONDS) -> str:
    expires = int(time.time()) + ttl
    mac = hmac.new(_media_key(), f"{job_id}.{expires}".encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{mac}"


def media_token_valid(job_id: str, token: Optional[str]) -> bool:
    if not token or "." not in token:
        return False
    expires, mac = token.split(".", 1)
    if not expires.isdigit() or int(expires) < time.time():
        return False
    expected = hmac.new(_media_key(), f"{job_id}.{expires}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, expected)
