"""End to end: shared files through Eliezer's hub. The real hub (ELIEZER_DIR, as
test_hub_mode.py runs it), its fake edges and fake RunPod (from test_hub_mode.py),
the real server with an S3 server for its bucket (moto), Postgres in Docker. Checks:

a shared file's job is queued as any of its owner's files, in the usual lane, and
charged to their weekly quota; it does not show among their own files; a server
killed while it waits, its temporary copy gone too, runs it later from the bucket;
an admin raising one person's cap raises it at the hub, at once, and back; a job
another app server (staging) registered is never granted to this one.

Needs the hub's app partition and set-cap endpoint (credits.py).

    ELIEZER_DIR=<dir with status_site/> ELIEZER_PYTHON=<python with the hub's requirements> \\
        python tests/test_shared_hub.py
"""

import json
import os
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer

import boto3
import psycopg
from moto.server import ThreadedMotoServer

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import test_hub_mode as stack  # noqa: E402
from test_hub_mode import Api, FakeEdge, RunPodHandler, check, free_port, results, wait_until  # noqa: E402

ADMIN, SHARER = "ada@example.com", "bea@example.com"
SHARED = (("shared", "true"), ("rights_confirmed", "true"))


def main():
    pg_port, hub_port, app_port, rp_port, s3_port = (free_port() for _ in range(5))
    container = "shared-hub-pg"
    subprocess.run(["docker", "rm", "-f", container], capture_output=True)
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            container,
            "-e",
            "POSTGRES_PASSWORD=pw",
            "-p",
            f"127.0.0.1:{pg_port}:5432",
            "postgres:16-alpine",
        ],
        check=True,
        capture_output=True,
    )
    wait_until(
        lambda: subprocess.run(
            ["docker", "exec", container, "pg_isready", "-U", "postgres"], capture_output=True
        ).returncode
        == 0,
        30,
    )
    time.sleep(1)
    subprocess.run(
        ["docker", "exec", container, "psql", "-U", "postgres", "-c", "CREATE DATABASE app;"],
        check=True,
        capture_output=True,
    )
    hub_db = f"postgresql://postgres:pw@127.0.0.1:{pg_port}/postgres"
    app_db = f"postgresql://postgres:pw@127.0.0.1:{pg_port}/app"

    s3 = ThreadedMotoServer(ip_address="127.0.0.1", port=s3_port)
    s3.start()
    s3_url = f"http://127.0.0.1:{s3_port}"
    boto3.client(
        "s3", endpoint_url=s3_url, aws_access_key_id="k", aws_secret_access_key="s", region_name="us-east-1"
    ).create_bucket(Bucket="app")
    rp_server = ThreadingHTTPServer(("127.0.0.1", rp_port), RunPodHandler)
    threading.Thread(target=rp_server.serve_forever, daemon=True).start()

    work = stack.WORK
    hub_url = f"http://127.0.0.1:{hub_port}"
    hub_env = dict(
        os.environ,
        DATABASE_URL=hub_db,
        QUEUE_TOKEN="queue-token",
        APP_SERVER_TOKEN=stack.TOKEN,
        # No RunPod: files wait for an edge, so a shared one can be left waiting.
        CREDIT_POOLS="runpod=0",
        FILE_QUOTA_MINUTES_PER_WEEK="1",
        CREDIT_LEASE_SECONDS="6",
        QUEUE_SWEEP_INTERVAL_SECONDS="1",
        PORT=str(hub_port),
        WHATSAPP_GRAPH_URL="http://127.0.0.1:9",
        TELEGRAM_API_URL="http://127.0.0.1:9",
    )
    hubdir = os.path.join(stack.ELIEZER, "status_site")
    subprocess.run(
        [stack.ELIEZER_PYTHON, "-c", "import app; app.init_db(); app.init_queue_db()"],
        cwd=hubdir,
        env=hub_env,
        check=True,
    )
    hub = subprocess.Popen(
        [
            stack.ELIEZER_PYTHON,
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(hub_port),
            "--no-access-log",
        ],
        cwd=hubdir,
        env=hub_env,
        stdout=open(os.path.join(work, "hub.log"), "w"),
        stderr=subprocess.STDOUT,
    )

    tmp = os.path.join(work, "tmp")
    os.makedirs(tmp, exist_ok=True)
    app_env = dict(
        os.environ,
        TS_XHOST_MODE="1",
        DATABASE_URL=app_db,
        BASE_URL=f"http://127.0.0.1:{app_port}",
        GOOGLE_CLIENT_ID="test-client",
        GOOGLE_CLIENT_SECRET="test-secret",
        SESSION_ENCRYPTION_KEY=stack.SESSION_KEY,
        RUNPOD_API_KEY="rp-key",
        RUNPOD_ENDPOINT_ID="ep-shared",
        APP_SESSION_KEY=stack.APP_SESSION_KEY,
        RUNPOD_KEY_ENCRYPTION_KEY=stack.Fernet.generate_key().decode(),
        HUB_URL=hub_url,
        APP_SERVER_TOKEN=stack.TOKEN,
        HARNESS_DATA=os.path.join(work, "drive"),
        HARNESS_RUNPOD_URL=f"http://127.0.0.1:{rp_port}",
        TMPDIR=tmp,
        TEMP=tmp,
        TMP=tmp,
        S3_ENDPOINT=s3_url,
        S3_BUCKET="app",
        S3_ACCESS_KEY_ID="k",
        S3_SECRET_ACCESS_KEY="s",
        ADMIN_EMAILS=ADMIN,
    )
    app_env.pop("HUB_APP", None)
    log = open(os.path.join(work, "app.log"), "a")
    api = Api(f"http://127.0.0.1:{app_port}")

    def start_app():
        process = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "hub_harness.py"), str(app_port)],
            cwd=SERVER,
            env=app_env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        if not wait_until(lambda: _alive(api), 90):
            raise RuntimeError("server did not start; see " + log.name)
        return process

    import imageio_ffmpeg

    def make_audio(name, seconds):
        path = os.path.join(work, name)
        subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(),
                "-y",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:duration={seconds}",
                "-c:a",
                "libopus",
                "-b:a",
                "24k",
                path,
            ],
            check=True,
        )
        return path

    def shared_state(code):
        status, body = api.call("GET", "/shared/mine", SHARER)
        files = [f for f in json.loads(body)["files"] if f["code"] == code] if status == 200 else []
        return files[0] if files else None

    def upload_shared(name):
        status, events, body = api.upload(SHARER, audio, name, extra=SHARED)
        codes = [e["code"] for e in events if e.get("type") == "shared"]
        return status, (codes[0] if codes else None), events

    app = None
    edges = []
    hubq = psycopg.connect(hub_db, autocommit=True)
    try:
        app = start_app()
        audio = make_audio("shared.opus", 10)
        quota = lambda: json.loads(api.call("GET", "/quota", SHARER)[1])  # noqa: E731

        # --- queued as any file of theirs; waits for an edge
        status, code, events = upload_shared("waits.opus")
        check("anyone's shared upload is queued at the hub", status == 200 and code, events)
        job = wait_until(
            lambda: hubq.execute(
                "SELECT owner, lane, charged FROM credit_jobs WHERE spec->>'filename' = 'waits.opus'"
            ).fetchone(),
            10,
        )
        check("...under its owner, in the usual lane, charged", job == (f"e:{SHARER}", "file_short", True), job)
        check("...to their weekly quota (10 s of 60)", abs(quota()["remainingMinutes"] - 50 / 60) < 0.02, quota())
        entries = api.toc(SHARER) or []
        check(
            "it is not among their own files, waiting or not",
            not any(e.get("source_filename") == "waits.opus" for e in entries),
            entries,
        )

        # --- the server killed while it waits, its temporary copy gone too
        for name in os.listdir(tmp):
            if name.endswith(".opus") or name.startswith("tmp"):
                try:
                    os.unlink(os.path.join(tmp, name))
                except OSError:
                    pass
        app.kill()
        app.wait(10)
        app = start_app()
        edges = [FakeEdge(hub_url, "gpu-c"), FakeEdge(hub_url, "gpu-d")]
        done = wait_until(lambda: (shared_state(code) or {}).get("ready"), 90)
        fetched = [f for e in edges for f in e.fetches]
        check(
            "after a restart, with its temporary copy gone, it runs from the bucket",
            done and fetched and all(s == 200 for _, s in fetched),
            (shared_state(code), fetched),
        )

        # --- an admin raises one person's cap, at the hub
        status, body = api.call("POST", f"/admin/quota/{SHARER}", ADMIN, body={"hours": 0.05, "note": "campaign"})
        answer = json.loads(body) if status == 200 else body
        bucket = hubq.execute(
            "SELECT cap, custom_cap FROM quota_buckets WHERE user_key = %s AND kind = 'secs_week'", (f"e:{SHARER}",)
        ).fetchone()
        check(
            "an admin raises one person's cap at the hub (3 min), the difference theirs at once",
            status == 200
            and bucket == (180, True)
            and quota()["maxMinutesPerWeek"] == 3
            and abs(quota()["remainingMinutes"] - 170 / 60) < 0.02,
            (answer, bucket, quota()),
        )
        status, body = api.call("GET", "/admin/quota", ADMIN)
        caps = json.loads(body)["caps"] if status == 200 else body
        check("...listed with what is left of it", caps and caps[0]["custom"] and caps[0]["cap_hours"] == 0.05, caps)
        api.call("POST", f"/admin/quota/{SHARER}", ADMIN, body={"hours": None})
        check("...and back to everyone's", quota()["maxMinutesPerWeek"] == 1, quota())

        # --- another app server's job is never granted here
        r = urllib_post(
            hub_url + "/credits/jobs",
            {
                "job_id": "staging-job-1",
                "owner": "e:x@example.com",
                "duration": 5,
                "byok": False,
                "charge": False,
                "app": "staging",
                "spec": {"email": "x@example.com"},
            },
        )
        time.sleep(8)
        status_ = hubq.execute("SELECT status FROM credit_jobs WHERE job_id = 'staging-job-1'").fetchone()
        check(
            "a job registered for staging is never granted to production's server",
            r == 201 and status_ == ("queued",),
            (r, status_),
        )
    finally:
        for e in edges:
            e.stopped.set()
        if app:
            app.kill()
        hub.kill()
        s3.stop()
        rp_server.shutdown()
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)

    failed = [name for name, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; logs in {work}" if failed else ""))
    sys.exit(1 if failed else 0)


def urllib_post(url, body):
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {stack.TOKEN}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code


def _alive(api):
    try:
        return api.call("GET", "/login")[0] == 200
    except OSError:
        return False


if __name__ == "__main__":
    main()
