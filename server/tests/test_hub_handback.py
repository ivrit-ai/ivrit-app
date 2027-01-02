"""End to end: the stop signal (a deploy) in hub mode. The server hands every credit it
holds back to the hub (hand_back_credits in app.py), so the next server is granted the
jobs at once and picks each up where it runs, rather than after the credit's lease.

The real hub (ELIEZER_DIR, as test_hub_mode.py runs it, with a 60 s lease: a job picked
up sooner was handed back, not left to lapse), its fake RunPod and edges, the real
server (hub_harness.py, several at once as in an overlap deploy, each its own disk and
instance id), the bucket on an S3 server (moto), Postgres in Docker. Checks:

without the hub, the stop signal changes nothing (the job dies as before); a running
RunPod job is handed back to the server already up, not failed, refunded, cancelled or
forgotten; a job granted but not started yet (its file still coming from the bucket)
is handed back too; a third server runs it from the RunPod run under way; a running
edge job and a running RunPod job together, handed over in an overlap deploy, finish
on the new server from the runs under way, each delivered once; a job delivering its
transcript when the signal comes finishes and returns its credit (done), so it is
delivered once and never granted again; a job cancelled through the hub ends, its
RunPod run cancelled and its copy deleted from the bucket; with the hub unreachable,
the handback still ends within the platform's 5 s.

Each server stopped holds as many jobs as it may run (HUB_MAX_RUNNING), so it has no
/credits/wait open at the hub when it stops: the hub keeps a wait whose caller has gone,
and may grant it the very jobs just handed back.

    ELIEZER_DIR=<dir with status_site/> ELIEZER_PYTHON=<python with the hub's requirements> \\
        python tests/test_hub_handback.py
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

import boto3
import psycopg
from cryptography.fernet import Fernet

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import test_hub_mode as stack  # noqa: E402
from test_hub_mode import (
    Api,
    FakeEdge,
    RunPodHandler,
    check,
    entry_for,
    free_port,
    results,
    rp,
    wait_until,
)  # noqa: E402

# xhostd's stop grace for a public instance (STOP_GRACE_PUBLIC_S).
STOP_GRACE = 5


def main():
    pg_port, hub_port, rp_port, s3_port = (free_port() for _ in range(4))
    container = "hub-handback-pg"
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

    rp_server = ThreadingHTTPServer(("127.0.0.1", rp_port), RunPodHandler)
    threading.Thread(target=rp_server.serve_forever, daemon=True).start()

    s3_env = dict(
        S3_ENDPOINT=f"http://127.0.0.1:{s3_port}",
        S3_BUCKET="app-files",
        S3_ACCESS_KEY_ID="k",
        S3_SECRET_ACCESS_KEY="s",
        S3_REGION="us-east-1",
    )
    # A process of its own, to be stopped (SIGSTOP) while a server fetches from it.
    s3_server = subprocess.Popen(
        [os.path.join(os.path.dirname(sys.executable), "moto_server"), "-p", str(s3_port)],
        stdout=open(os.path.join(stack.WORK, "s3.log"), "w"),
        stderr=subprocess.STDOUT,
    )
    s3 = boto3.client(
        "s3",
        endpoint_url=s3_env["S3_ENDPOINT"],
        aws_access_key_id="k",
        aws_secret_access_key="s",
        region_name="us-east-1",
    )
    wait_until(lambda: stack._s3_up(s3), 20)
    s3.create_bucket(Bucket="app-files")
    waiting_files = lambda: {o["Key"] for o in s3.list_objects_v2(Bucket="app-files").get("Contents", [])}

    # One RunPod slot; a credit lapses only after a minute.
    hub_env = dict(
        os.environ,
        DATABASE_URL=hub_db,
        QUEUE_TOKEN="queue-token",
        APP_SERVER_TOKEN=stack.TOKEN,
        CREDIT_POOLS="runpod=1",
        CREDIT_LEASE_SECONDS="60",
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
        stdout=open(os.path.join(stack.WORK, "hub.log"), "w"),
        stderr=subprocess.STDOUT,
    )
    hub_url = f"http://127.0.0.1:{hub_port}"

    data = os.path.join(stack.WORK, "drive")
    runpod_key_key = Fernet.generate_key().decode()
    servers = []

    def start_app(name, max_running, with_hub, slow_results):
        """A server with a disk (TMPDIR) and instance id of its own, as a new container; with
        slow_results, a file its transcripts' results files are announced in, each written a
        second late (hub_harness.py)."""
        port = free_port()
        tmp = os.path.join(stack.WORK, f"tmp-{name}")
        os.makedirs(tmp)
        env = dict(
            os.environ,
            TS_XHOST_MODE="1",
            DATABASE_URL=app_db,
            BASE_URL=f"http://127.0.0.1:{port}",
            GOOGLE_CLIENT_ID="test-client",
            GOOGLE_CLIENT_SECRET="test-secret",
            SESSION_ENCRYPTION_KEY=stack.SESSION_KEY,
            RUNPOD_API_KEY="rp-key",
            RUNPOD_ENDPOINT_ID="ep-shared",
            RUNPOD_KEY_ENCRYPTION_KEY=runpod_key_key,
            HARNESS_DATA=data,
            HARNESS_RUNPOD_URL=f"http://127.0.0.1:{rp_port}",
            TMPDIR=tmp,
            APP_SESSION_KEY=stack.APP_SESSION_KEY,
            XHOSTD_INSTANCE_ID=name,
            HUB_MAX_RUNNING=str(max_running),
            **s3_env,
        )
        if with_hub:
            env.update(HUB_URL=hub_url, APP_SERVER_TOKEN=stack.TOKEN)
        if slow_results:
            env.update(HARNESS_SLOW_RESULTS=slow_results)
        log = open(os.path.join(stack.WORK, f"app-{name}.log"), "w")
        process = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "hub_harness.py"), str(port)],
            cwd=SERVER,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        servers.append(process)
        api = Api(f"http://127.0.0.1:{port}")
        if not wait_until(lambda: alive(api), 60):
            raise RuntimeError("server did not start; see " + log.name)
        return process, api, log.name

    def alive(api):
        try:
            return api.call("GET", "/login")[0] == 200
        except OSError:
            return False

    def stop(process):
        """SIGTERM, as the platform sends it; the seconds until the server exited."""
        started = time.time()
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(30)
        except subprocess.TimeoutExpired:
            return None
        return time.time() - started

    fixtures = os.path.join(stack.WORK, "audio")
    os.makedirs(fixtures)

    def make_audio(name, seconds):
        path = os.path.join(fixtures, name)
        subprocess.run(
            [
                "ffmpeg",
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

    hubq = psycopg.connect(hub_db, autocommit=True)

    def job_row(job_id):
        """(held now, by whom, backend_ref) of the job's credit at the hub."""
        return hubq.execute(
            "SELECT receipt_handle IS NOT NULL AND visible_at > now(), leased_by, backend_ref "
            "FROM queue_messages WHERE job_id = %s",
            (job_id,),
        ).fetchone()

    def hub_status(job_id):
        return (hubq.execute("SELECT status FROM credit_jobs WHERE job_id = %s", (job_id,)).fetchone() or [None])[0]

    def job_of(email):
        """The owner's latest job at the hub."""
        row = hubq.execute(
            "SELECT job_id FROM credit_jobs WHERE owner = %s ORDER BY created_at DESC LIMIT 1", ("e:" + email,)
        ).fetchone()
        return row[0] if row else None

    def runpod_job_of(job_id):
        row = job_row(job_id)
        return (row[2] or {}).get("job") if row else None

    def entries(api, email, name):
        return [e for e in api.toc(email) or [] if e.get("source_filename") == name]

    def handed_back_lines(log_path):
        return [line for line in open(log_path, encoding="utf-8") if "back to the hub" in line]

    try:
        # --- without the hub, the stop signal changes nothing: the job dies as before
        rp.delay = 20.0
        plain, plain_api, _ = start_app("plain", 50, False, None)
        before = set(rp.jobs)
        plain_api.upload("ida@example.com", make_audio("plain.ogg", 10), "plain.ogg")
        wait_until(lambda: set(rp.jobs) - before, 30)
        runpod_id = next(iter(set(rp.jobs) - before), None)
        time.sleep(1)
        seconds = stop(plain)
        check("without the hub, a server stops on the signal", seconds is not None, seconds)
        check(
            "...its RunPod run cancelled, as before",
            runpod_id and rp.jobs[runpod_id]["status"] == "CANCELLED",
            runpod_id and rp.jobs[runpod_id]["status"],
        )

        # --- a running RunPod job, handed back to the server already up
        rp.delay = 12.0
        a, api_a, log_a = start_app("a", 1, True, None)
        runs_before = rp.runs
        api_a.upload("ann@example.com", make_audio("runpod.ogg", 20), "runpod.ogg")
        r1 = wait_until(lambda: (entry_for(api_a, "ann@example.com", "runpod.ogg") or {}).get("job_id"), 30)
        wait_until(lambda: runpod_job_of(r1), 30)
        rp_job = runpod_job_of(r1)
        check(
            "a job runs on RunPod, its run known to the hub", rp_job and rp.runs == runs_before + 1, (rp_job, rp.runs)
        )
        quota_before = json.loads(api_a.call("GET", "/quota", "ann@example.com")[1])["remainingMinutes"]
        # Its file will come from the bucket on the next server: the bucket stops answering.
        s3_server.send_signal(signal.SIGSTOP)
        b, api_b, log_b = start_app("b", 1, True, None)
        seconds = stop(a)
        check(
            "the stopped server exits within the platform's grace",
            seconds is not None and seconds < STOP_GRACE,
            seconds,
        )
        check(
            "...saying it handed the job back",
            any(r1 in line for line in handed_back_lines(log_a)),
            handed_back_lines(log_a),
        )
        taken = wait_until(lambda: (job_row(r1) or (None, None))[1] == "b", 5)
        check("...and the server already up is granted it at once, not after the lease", taken, job_row(r1))
        check(
            "...the job still running at the hub: not failed, nothing refunded",
            hub_status(r1) == "running",
            hub_status(r1),
        )
        check("...its RunPod run not cancelled", rp.jobs[rp_job]["status"] != "CANCELLED", rp.jobs[rp_job]["status"])
        check(
            "...no Failed entry for it",
            all(e.get("status") != "Failed" for e in entries(api_b, "ann@example.com", "runpod.ogg")),
        )

        # --- granted, not started (its file still coming from the bucket): handed back too
        time.sleep(1)
        signalled = time.time()
        b.send_signal(signal.SIGTERM)
        released = wait_until(lambda: job_row(r1) and not job_row(r1)[0], STOP_GRACE)
        check(
            "a job granted but not started is handed back on the signal, within the grace",
            released and time.time() - signalled < STOP_GRACE,
            job_row(r1),
        )
        check(
            "...saying so",
            wait_until(lambda: any(r1 in line for line in handed_back_lines(log_b)), 5),
            handed_back_lines(log_b),
        )
        s3_server.send_signal(signal.SIGCONT)
        b.wait(90)
        check("...its file still in the bucket", f"waiting/{r1}" in waiting_files(), waiting_files())

        # --- a third server runs it, from the RunPod run under way
        c, api_c, log_c = start_app("c", 2, True, None)
        done = wait_until(lambda: stack.ready(api_c, "ann@example.com", "runpod.ogg"), 60)
        check("a third server finishes the job, Ready", done and done["status"] == "Ready", done)
        check("...from the RunPod run under way (no second run)", rp.runs == runs_before + 1, (rp.runs, runs_before))
        check(
            "...delivered once",
            len(entries(api_c, "ann@example.com", "runpod.ogg")) == 1,
            entries(api_c, "ann@example.com", "runpod.ogg"),
        )
        quota_after = json.loads(api_c.call("GET", "/quota", "ann@example.com")[1])["remainingMinutes"]
        check(
            "...charged once, never refunded",
            hub_status(r1) == "done" and quota_after < quota_before + 0.15,
            (hub_status(r1), quota_before, quota_after),
        )
        check(
            "...and the bucket keeps its file no longer",
            wait_until(lambda: f"waiting/{r1}" not in waiting_files(), 10),
            waiting_files(),
        )

        # --- an edge job and a RunPod job together, handed over in an overlap deploy
        edges = [FakeEdge(hub_url, "gpu-a"), FakeEdge(hub_url, "gpu-b")]
        edge_runs = lambda: sum(e.runs for e in edges)
        for e in edges:
            e.delay = 15.0
        rp.delay = 15.0
        time.sleep(1)
        edge_runs_before, runs_before = edge_runs(), rp.runs
        api_c.upload("eve@example.com", make_audio("edge.ogg", 20), "edge.ogg")
        on_edge = wait_until(lambda: (entry_for(api_c, "eve@example.com", "edge.ogg") or {}).get("job_id"), 30)
        wait_until(
            lambda: hubq.execute(
                "SELECT 1 FROM edge_tasks WHERE job_id = %s AND status = 'running'", (on_edge,)
            ).fetchone(),
            30,
        )
        api_c.upload("rob@example.com", make_audio("both.ogg", 20), "both.ogg")
        on_runpod = wait_until(lambda: (entry_for(api_c, "rob@example.com", "both.ogg") or {}).get("job_id"), 30)
        rp_job = wait_until(lambda: runpod_job_of(on_runpod), 30)
        check(
            "one job runs on an edge and one on RunPod",
            edge_runs() == edge_runs_before + 1 and rp.runs == runs_before + 1 and rp_job,
            (edge_runs(), rp.runs),
        )
        d, api_d, log_d = start_app("d", 50, True, None)
        seconds = stop(c)
        check("the old server exits within the grace", seconds is not None and seconds < STOP_GRACE, seconds)
        check(
            "...having handed both back",
            all(any(j in line for line in handed_back_lines(log_c)) for j in (on_edge, on_runpod)),
            handed_back_lines(log_c),
        )
        check(
            "...the new server granted both at once",
            wait_until(lambda: all((job_row(j) or (None, None))[1] == "d" for j in (on_edge, on_runpod)), 5),
            (job_row(on_edge), job_row(on_runpod)),
        )
        task = hubq.execute("SELECT status, attempts FROM edge_tasks WHERE job_id = %s", (on_edge,)).fetchone()
        check("...the edge task kept as it runs (not cancelled, not started again)", task == ("running", 1), task)
        check("...the RunPod run not cancelled", rp.jobs[rp_job]["status"] != "CANCELLED", rp.jobs[rp_job]["status"])
        check(
            "...both still running at the hub", [hub_status(on_edge), hub_status(on_runpod)] == ["running", "running"]
        )
        both = wait_until(
            lambda: all(
                stack.ready(api_d, u, n) for u, n in (("eve@example.com", "edge.ogg"), ("rob@example.com", "both.ogg"))
            ),
            60,
        )
        check(
            "both finish on the new server, Ready",
            both
            and all(
                stack.ready(api_d, u, n)["status"] == "Ready"
                for u, n in (("eve@example.com", "edge.ogg"), ("rob@example.com", "both.ogg"))
            ),
        )
        check(
            "...from the runs under way (no second edge or RunPod run)",
            edge_runs() == edge_runs_before + 1 and rp.runs == runs_before + 1,
            (edge_runs(), rp.runs),
        )
        check(
            "...each delivered once",
            len(entries(api_d, "eve@example.com", "edge.ogg")) == 1
            and len(entries(api_d, "rob@example.com", "both.ogg")) == 1,
        )
        for e in edges:
            e.stopped.set()
        time.sleep(3)
        # The edges gone: files go to RunPod again.
        hubq.execute("DELETE FROM file_edges")
        stop(d)

        # --- a job delivering its transcript when the signal comes: it finishes and returns
        # its credit, so it is never granted again
        announced = os.path.join(stack.WORK, "results-e")
        e_app, api_e, _ = start_app("e", 1, True, announced)
        rp.delay = 3.0
        runs_before = rp.runs
        api_e.upload("kay@example.com", make_audio("deliver.ogg", 20), "deliver.ogg")
        delivering = wait_until(lambda: os.path.exists(announced), 60, 0.1)
        deliver = job_of("kay@example.com")
        seconds = stop(e_app)
        check(
            "a server stopped while delivering a transcript exits within the grace",
            delivering and seconds is not None and seconds < STOP_GRACE,
            (delivering, seconds),
        )
        check(
            "...having returned the job's credit as done (not handed back)",
            hub_status(deliver) == "done" and job_row(deliver) is None,
            (hub_status(deliver), job_row(deliver)),
        )
        f_app, api_f, _ = start_app("f", 1, True, None)
        time.sleep(3)
        delivered = entries(api_f, "kay@example.com", "deliver.ogg")
        check(
            "...delivered once, Ready, and never granted again",
            [x.get("status") for x in delivered] == ["Ready"]
            and rp.runs == runs_before + 1
            and job_row(deliver) is None,
            (delivered, rp.runs - runs_before, job_row(deliver)),
        )

        # --- cancelled through the hub: the job ends, and the bucket's copy goes with it
        rp.delay = 60.0
        api_f.upload("lea@example.com", make_audio("cancel.ogg", 20), "cancel.ogg")
        cancel_id = wait_until(lambda: job_of("lea@example.com"), 30)
        rp_job = wait_until(lambda: runpod_job_of(cancel_id), 30)
        check("a running job's file is kept in the bucket", f"waiting/{cancel_id}" in waiting_files(), waiting_files())
        request = urllib.request.Request(
            hub_url + "/credits/cancel",
            data=json.dumps({"job_id": cancel_id, "owner": "e:lea@example.com"}).encode(),
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + stack.TOKEN},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            state = json.loads(response.read())["state"]
        # Its server hears of it at its next heartbeat (HUB_HEARTBEAT_SECONDS).
        ended = wait_until(lambda: hub_status(cancel_id) == "failed", 45)
        check("...cancelled at the hub, the job ends", state == "stopping" and ended, (state, hub_status(cancel_id)))
        check(
            "...its RunPod run cancelled, and its copy deleted from the bucket",
            rp.jobs[rp_job]["status"] == "CANCELLED"
            and wait_until(lambda: f"waiting/{cancel_id}" not in waiting_files(), 10),
            (rp.jobs[rp_job]["status"], waiting_files()),
        )

        # --- the hub unreachable: the handback still ends within the grace
        rp.delay = 30.0
        api_f.upload("hal@example.com", make_audio("stuck.ogg", 20), "stuck.ogg")
        stuck = wait_until(lambda: job_of("hal@example.com"), 30)
        wait_until(lambda: (job_row(stuck) or (None, None))[1] == "f", 30)
        time.sleep(1)
        hub.send_signal(signal.SIGSTOP)
        seconds = stop(f_app)
        hub.send_signal(signal.SIGCONT)
        check(
            "with the hub unreachable, the server still exits within the grace",
            seconds is not None and seconds < STOP_GRACE,
            seconds,
        )
        check("...not having failed the job", hub_status(stuck) == "running", hub_status(stuck))
    finally:
        for process in servers:
            if process.poll() is None:
                process.kill()
        s3_server.send_signal(signal.SIGCONT)
        hub.send_signal(signal.SIGCONT)
        hub.terminate()
        hubq.close()
        rp_server.shutdown()
        s3_server.terminate()
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)

    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    if failed:
        print("logs:", stack.WORK)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
