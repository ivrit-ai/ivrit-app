"""Runs the server for test_hub_mode.py: the real app, with two things swapped out -
Google Drive becomes a local directory (HARNESS_DATA, one folder per refresh token),
and RunPod's API is HARNESS_RUNPOD_URL (the test's fake), a user's own endpoint
taken as ready (the key check's reads of it go to the fake too). Everything else - sessions,
uploads, transcoding, the hub, signed media links, Drive writes - runs for real.

    python tests/hub_harness.py <port>
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.dirname(HERE)
sys.path.insert(0, SERVER)
os.chdir(SERVER)

port = int(sys.argv[1])
sys.argv = [sys.argv[0]]  # app.py parses its own arguments at import

import ivrit.audio as ivrit_audio  # noqa: E402

RUNPOD = os.environ["HARNESS_RUNPOD_URL"]
_init = ivrit_audio.AsyncRunPodJob.__init__


def _init_fake(self, api_key, endpoint_id, payload):
    _init(self, api_key, endpoint_id, payload)
    self.base_url = f"{RUNPOD}/v2/{endpoint_id}"


ivrit_audio.AsyncRunPodJob.__init__ = _init_fake

import app  # noqa: E402
import uvicorn  # noqa: E402
from local_file_utils import LocalFileStorageBackend  # noqa: E402

app.file_storage_backend = LocalFileStorageBackend(base_dir=os.environ["HARNESS_DATA"])
app.clips_storage_backend = LocalFileStorageBackend(base_dir=os.path.join(os.environ["HARNESS_DATA"], "clips"))
app.runpod_key_store.backend = app.file_storage_backend


# A user's own RunPod key: its endpoint taken as ready (RunPod's endpoint API is not faked).
async def _own_endpoint(runpod_token):
    return {"success": True, "action": "up_to_date", "endpoint_id": "ep-own", "endpoint_name": "ivrit-ai", "needs_wait": False}


async def _find_own_endpoint(runpod_token):
    return {"id": "ep-own", "name": "ivrit-ai"}


app.check_runpod_endpoint = _own_endpoint
app.find_runpod_endpoint = _find_own_endpoint
# Settings' key check (diagnose_runpod_key) asks the fake too: RunPod's REST API under
# /rest, its job gateway as the jobs' own.
app.RUNPOD_V2_URL = f"{RUNPOD}/rest/v2"
app.RUNPOD_JOBS_URL = f"{RUNPOD}/v2"

# For test_hub_handback.py: a transcript's results file written a second late, its name
# first added to the file HARNESS_SLOW_RESULTS names, so a stop signal can land mid-delivery.
if os.environ.get("HARNESS_SLOW_RESULTS"):
    import asyncio

    _upload_file = app.file_storage_backend.upload_file

    async def _slow_results(filename, *args, **kwargs):
        stem = filename.removesuffix(".json.gz")
        if stem != filename and "." not in stem and stem not in ("toc", "search"):
            with open(os.environ["HARNESS_SLOW_RESULTS"], "a") as f:
                f.write(filename + "\n")
            await asyncio.sleep(1)
        return await _upload_file(filename, *args, **kwargs)

    app.file_storage_backend.upload_file = _slow_results

# For browser tests: sign this browser in as the server's sign-in would (no Google).
if os.environ.get("HARNESS_TEST_LOGIN"):
    from fastapi.responses import RedirectResponse

    async def test_login(email: str, sub: str, to: str = "/"):
        await app.remember_drive_grant(email, "rt-" + email.split("@")[0])
        response = RedirectResponse(to, status_code=303)
        app.auth_cookies.write_session(response, {
            "user_email": email, "google_sub": sub, "refresh_token": "rt-" + email.split("@")[0],
            "runpod_token": "", "runpod_key_load_failed": False,
        })
        return response

    app.app.add_api_route("/__test/login", test_login, methods=["GET"])
    # Ahead of the pages, which answer every path otherwise.
    app.app.router.routes.insert(0, app.app.router.routes.pop())

# As production runs it (launch.sh): open requests held up the stop signal's shutdown 2 s at most.
uvicorn.run(app.app, host="127.0.0.1", port=port, log_level="info", timeout_graceful_shutdown=2)
