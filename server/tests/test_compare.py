"""End to end: short recordings transcribed twice on Eliezer's edges (compare.py), on the real
server (tests/hub_harness.py) with Postgres (Docker). Checks: the length, by default and as
an admin sets it (admins only, within bounds); the edges' reports kept as numbers, their WER
worked out here; what is refused (not a report, another platform, edits that cannot be, too
long, no words); the admins' numbers (the total, WER's spread, by length, by edge, by run,
by day, the latest) and every row, for admins only. (That the edges get short Hebrew files
marked to compare: tests/test_hub_mode.py.)

    python tests/test_compare.py
"""

import json
import os
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer

import psycopg2

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, SERVER)

import test_hub_mode as stack  # noqa: E402  (its fake RunPod, sessions and API helpers)
from test_hub_mode import Api, RunPodHandler, check, free_port, results, wait_until  # noqa: E402

ADMIN, ANA = "ada@example.com", "ana@example.com"


def comparison(**changes):
    body = {
        "platform": "edge",
        "app": "ivrit 0.2.10",
        "device": "azure-1-t4",
        "model": "ivrit-ai/whisper-large-v3-turbo-ct2",
        "processor": "gpu",
        "gpu": "Tesla T4",
        "otherModel": "ivrit-ai/zipformer2-66m-streaming-he",
        "audioSeconds": 24.5,
        "seconds": 9.8,
        "otherSeconds": 1.2,
        "words": 40,
        "otherWords": 38,
        "edits": 6,
    }
    body.update(changes)
    return {k: v for k, v in body.items() if v is not None}


def main():
    pg_port, app_port, rp_port = free_port(), free_port(), free_port()
    container = "compare-pg"
    subprocess.run(["docker", "rm", "-f", container], capture_output=True)
    subprocess.run(
        ["docker", "run", "-d", "--name", container, "-e", "POSTGRES_PASSWORD=pw", "-p", f"127.0.0.1:{pg_port}:5432",
         "postgres:16-alpine"],
        check=True,
        capture_output=True,
    )
    wait_until(
        lambda: subprocess.run(["docker", "exec", container, "pg_isready", "-U", "postgres"], capture_output=True).returncode
        == 0,
        30,
    )
    app_db = f"postgresql://postgres:pw@127.0.0.1:{pg_port}/postgres"
    rp_server = ThreadingHTTPServer(("127.0.0.1", rp_port), RunPodHandler)
    threading.Thread(target=rp_server.serve_forever, daemon=True).start()

    work = stack.WORK
    tmp = os.path.join(work, "tmp")
    os.makedirs(tmp, exist_ok=True)
    env = dict(
        os.environ,
        TS_XHOST_MODE="1",
        DATABASE_URL=app_db,
        BASE_URL=f"http://127.0.0.1:{app_port}",
        GOOGLE_CLIENT_ID="test-client",
        GOOGLE_CLIENT_SECRET="test-secret",
        SESSION_ENCRYPTION_KEY=stack.SESSION_KEY,
        RUNPOD_API_KEY="rp-key",
        RUNPOD_ENDPOINT_ID="ep-compare",
        APP_SESSION_KEY=stack.APP_SESSION_KEY,
        RUNPOD_KEY_ENCRYPTION_KEY=stack.Fernet.generate_key().decode(),
        HARNESS_DATA=os.path.join(work, "drive"),
        HARNESS_RUNPOD_URL=f"http://127.0.0.1:{rp_port}",
        TMPDIR=tmp,
        ADMIN_EMAILS=ADMIN.upper(),
    )
    for key in ("HUB_URL", "APP_SERVER_TOKEN", "POSTHOG_API_KEY"):
        env.pop(key, None)
    log = open(os.path.join(work, "app.log"), "a")
    process = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "hub_harness.py"), str(app_port)],
        cwd=SERVER,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    api = Api(f"http://127.0.0.1:{app_port}")

    def alive():
        try:
            return api.call("GET", "/login")[0] == 200
        except OSError:
            return False

    def told():
        status, body = api.call("GET", "/admin/compare", ADMIN)
        return json.loads(body)["seconds"] if status == 200 else status

    def report(body):
        return api.call("POST", "/compare", body=body)[0]

    pg = None
    try:
        if not wait_until(alive, 90):
            raise RuntimeError("server did not start; see " + log.name)
        pg = psycopg2.connect(app_db)
        pg.autocommit = True
        sql = pg.cursor()

        def rows():
            sql.execute("SELECT device, soc, model, processor, beams, audio_seconds, words, other_words, edits, wer "
                        "FROM model_comparisons ORDER BY id")
            return sql.fetchall()

        # --- the length
        check("a minute, until an admin says otherwise", told() == 60, told())
        check("the phones' setting is gone", api.call("GET", "/compare/settings")[0] in (404, 405))
        refused = [
            api.call("POST", "/admin/compare/settings", ANA, body={"seconds": 30})[0],
            api.call("POST", "/admin/compare/settings", body={"seconds": 30})[0],
        ]
        check("only admins set it", refused == [403, 401] and told() == 60, (refused, told()))
        bad = [api.call("POST", "/admin/compare/settings", ADMIN, body={"seconds": s})[0] for s in (-1, 601, 2.5, "x", None)]
        check("...between none and ten minutes, whole seconds", bad == [400] * 5 and told() == 60, (bad, told()))
        status = api.call("POST", "/admin/compare/settings", ADMIN, body={"seconds": 45})[0]
        check("an admin sets the length", status == 200 and told() == 45, (status, told()))
        api.call("POST", "/admin/compare/settings", ADMIN, body={"seconds": 0})
        check("...none at all, too", told() == 0, told())

        # --- reports
        status = report(comparison())
        check("an edge's comparison is kept, as numbers, its WER worked out here", status == 204 and rows() == [
            ("azure-1-t4", None, "ivrit-ai/whisper-large-v3-turbo-ct2", "gpu", None, 24.5, 40, 38, 6, 0.15)], (status, rows()))
        report(comparison(device="azure-2-t4", audioSeconds=8, words=10, otherWords=4, edits=7, processor="cpu", gpu=None))
        report(comparison(audioSeconds=50, words=100, otherWords=100, edits=0, wer=0.9))
        report(comparison(device="=cmd|' /C calc'!A0", audioSeconds=58, words=20, otherWords=20, edits=1))
        before = len(rows())
        refused = [
            report(comparison(platform="android")),
            report(comparison(edits=1)),  # 40 words against 38: at least 2 edits
            report(comparison(edits=79)),  # at most 78
            report(comparison(audioSeconds=601)),
            report(comparison(words=0, otherWords=0, edits=0)),
            report(comparison(model="q8 0")),
            report(comparison(device=None)),
            api.call("POST", "/compare", raw=b"not json", headers={"Content-Type": "application/json"})[0],
        ]
        check("not one (a phone's, edits that cannot be, too long, no words, a bad model, no device, not JSON): 400",
              refused == [400] * 8 and len(rows()) == before, (refused, len(rows()), before))
        check("...a WER the edge sends is not taken: worked out here", rows()[2][9] == 0.0, rows()[2])

        # --- the admins' numbers
        check("the numbers are for admins only",
              api.call("GET", "/admin/compare", ANA)[0] == 403 and api.call("GET", "/admin/compare")[0] == 401
              and api.call("GET", "/admin/compare/rows", ANA)[0] == 403)
        status, body = api.call("GET", "/admin/compare", ADMIN)
        n = json.loads(body) if status == 200 else {}
        total = n.get("total", {})
        check("an admin sees the total: how many, mean and median WER, how many far apart",
              total.get("count") == 4 and abs(total.get("mean", 0) - (0.15 + 0.7 + 0 + 0.05) / 4) < 1e-9
              and abs(total.get("median", 0) - 0.1) < 1e-9 and total.get("far") == 1, total)
        # Turbo's seconds over the recording's: 9.8 s over 8, 24.5, 50 and 58 s; the median of the four.
        check("...each model's pace", abs(total.get("pace", 0) - (9.8 / 50 + 9.8 / 24.5) / 2) < 1e-9
              and total.get("otherPace") is not None, total)
        check("...WER's spread: none, then up to 5%, 10%, 20%, 30%, 50%, 100%, more",
              n.get("wer", {}).get("counts") == [1, 1, 0, 1, 0, 0, 1, 0], n.get("wer"))
        check("...by length", [g["count"] for g in n.get("lengths", [])] == [1, 0, 1, 0, 2, 0], n.get("lengths"))
        devices = {g["key"]: g["count"] for g in n.get("devices", [])}
        check("...by edge", devices.get("azure-1-t4") == 2 and devices.get("azure-2-t4") == 1, devices)
        check("...by run (model, processor, GPU)", {g["key"] for g in n.get("runs", [])}
              == {"ivrit-ai/whisper-large-v3-turbo-ct2 · gpu · Tesla T4", "ivrit-ai/whisper-large-v3-turbo-ct2 · cpu"},
              n.get("runs"))
        check("...by day, and the latest first", len(n.get("days", [])) == 1 and n.get("recent", [{}])[0].get("words") == 20,
              (n.get("days"), n.get("recent", [])[:1]))
        check("...and the setting, who set it", n.get("seconds") == 0 and n.get("setBy") == ADMIN, (n.get("seconds"), n.get("setBy")))
        status, body = api.call("GET", "/admin/compare/rows", ADMIN)
        table = json.loads(body) if status == 200 else {}
        check("every row, for analysis (the admin page saves it as CSV)",
              table.get("columns", [])[:3] == ["at", "day", "platform"] and len(table.get("rows", [])) == 4
              and table["rows"][0][table["columns"].index("device")] == "azure-1-t4", table)
    finally:
        if pg:
            pg.close()
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
        rp_server.shutdown()
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)

    failed = [name for name, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; app log: {log.name}" if failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
