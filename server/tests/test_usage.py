"""End to end: the Android app's usage (usage.py), on the real server
(tests/hub_harness.py) with Postgres (Docker). Checks: reports signed out, with the
cookie and with the app's own session; what is refused or left out (not a report, other
platforms, unknown kinds, too old); the admins' numbers (installs, accounts, opens,
each day, notifications shown and tapped), for admins only; days past 13 months rolled
up into totals with no one in them; a deleted account's usage gone, with what its
install recorded signed out.

    python tests/test_usage.py
"""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer

import psycopg2

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, SERVER)

import test_hub_mode as stack  # noqa: E402  (its fake RunPod, sessions and API helpers)
from test_hub_mode import Api, RunPodHandler, check, free_port, results, wait_until  # noqa: E402

ADMIN, ANA, BEN = "ada@example.com", "ana@example.com", "ben@example.com"


def report(api, install, events, email=None, token=None, platform="android"):
    headers = {"Authorization": "Bearer " + token} if token else None
    body = {"install": install, "platform": platform, "version": "1.0 (320)", "events": events}
    return api.call("POST", "/usage", email, body=body, headers=headers)[0]


def at(seconds_ago):
    return int((time.time() - seconds_ago) * 1000)


def main():
    pg_port, app_port, rp_port = free_port(), free_port(), free_port()
    container = "usage-pg"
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
    time.sleep(1)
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
        RUNPOD_ENDPOINT_ID="ep-usage",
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

    from app_sessions import Sessions

    ben_token = Sessions("https://app.ivrit.ai", "test-client", stack.APP_SESSION_KEY).issue("ben-sub", BEN, auth_time=None)["token"]
    pg = None
    try:
        if not wait_until(alive, 90):
            raise RuntimeError("server did not start; see " + log.name)
        pg = psycopg2.connect(app_db)
        pg.autocommit = True
        sql = pg.cursor()

        def rows(where="TRUE"):
            sql.execute(f"SELECT kind, notification, install_id, user_email, app_version FROM usage_events WHERE {where} ORDER BY id")
            return sql.fetchall()

        # --- reports
        status = report(api, "install-anon-1", [{"kind": "open", "at": at(60)}])
        check("a report signed out is kept, with no account", status == 204
              and rows() == [("open", None, "install-anon-1", None, "1.0 (320)")], (status, rows()))
        status = report(api, "install-ana-1", [
            {"kind": "open", "at": at(300)},
            {"kind": "notification_shown", "notification": "transcript", "at": at(200)},
            {"kind": "notification_tapped", "notification": "transcript", "at": at(190)},
            {"kind": "notification_shown", "notification": "message", "at": at(100)},
            {"kind": "notification_shown", "notification": "something new", "at": at(90)},
            {"kind": "crashed", "at": at(80)},
            {"kind": "open", "at": at(40 * 86400)},
            {"kind": "open", "at": at(-3600)},
        ], email=ANA)
        kept = rows("install_id = 'install-ana-1'")
        check("with the cookie, under the account", status == 204 and {r[3] for r in kept} == {ANA}, (status, kept))
        check("...unknown kinds, and events from over 30 days ago or ahead, left out",
              [r[0] for r in kept] == ["open", "notification_shown", "notification_tapped", "notification_shown", "notification_shown"],
              kept)
        check("...an unknown notification counted as other", kept[-1][1] == "other", kept)
        status = report(api, "install-ben-1", [{"kind": "open", "at": at(10)}], token=ben_token)
        check("with the app's own session (the Android app), under its account",
              status == 204 and rows("install_id = 'install-ben-1'")[0][3] == BEN, (status, rows("install_id = 'install-ben-1'")))
        before = len(rows())
        refused = [
            report(api, "x", [{"kind": "open", "at": at(1)}]),
            report(api, "install-ios-1", [{"kind": "open", "at": at(1)}], platform="ios"),
            report(api, "install-many", [{"kind": "open", "at": at(1)}] * 201),
            api.call("POST", "/usage", raw=b"not json", headers={"Content-Type": "application/json"})[0],
        ]
        check("not a report (a bad install id, another platform, too many events, not JSON): 400",
              refused == [400, 400, 400, 400] and len(rows()) == before, (refused, len(rows()), before))

        # --- the admins' numbers
        check("the numbers are for admins only",
              api.call("GET", "/admin/usage", ANA)[0] == 403 and api.call("GET", "/admin/usage")[0] == 401)
        status, body = api.call("GET", "/admin/usage", ADMIN)
        numbers = json.loads(body) if status == 200 else {}
        day = next((w for w in numbers.get("windows", []) if w["days"] == 1), {})
        check("an admin sees the last day's installs, accounts and opens",
              day == {"days": 1, "installs": 3, "accounts": 2, "opens": 3}, (status, numbers.get("windows")))
        today = numbers.get("days", [{}])[-1]
        check("...each day's", today.get("day") == numbers.get("today") and today.get("opens") == 3
              and today.get("shown") == 3 and today.get("tapped") == 1, today)
        check("...and the notifications, shown and tapped",
              sorted(numbers.get("notifications", []), key=lambda n: n["notification"]) == [
                  {"notification": "message", "shown": 1, "tapped": 0},
                  {"notification": "other", "shown": 1, "tapped": 0},
                  {"notification": "transcript", "shown": 1, "tapped": 1},
              ], numbers.get("notifications"))
        check("...and since when it is counted", numbers.get("since") == numbers.get("today"), numbers.get("since"))

        # --- 13 months on: totals only
        old_day = (datetime.now() - timedelta(days=400)).date().isoformat()
        for install, email in (("install-old-1", ANA), ("install-old-1", ANA), ("install-old-2", None)):
            sql.execute(
                "INSERT INTO usage_events (at, day, kind, notification, platform, app_version, install_id, user_email) "
                "VALUES (%s, %s, 'open', NULL, 'android', '1.0', %s, %s)",
                (int(time.time()) - 400 * 86400, old_day, install, email),
            )
        import db as db_module
        import usage

        async def prune():
            database = db_module.Database(backend="postgres", dsn=app_db)
            await database.connect()
            try:
                await usage.prune(database)
                await usage.prune(database)
            finally:
                await database.close()

        asyncio.run(prune())
        sql.execute("SELECT kind, notification, events, installs, accounts FROM usage_daily WHERE day = %s ORDER BY kind", (old_day,))
        daily = sql.fetchall()
        check("days past 13 months become totals with no one in them, once",
              daily == [("*", "", 3, 2, 1), ("open", "", 3, 2, 1)], daily)
        check("...their events deleted, the rest kept", rows(f"day = '{old_day}'") == [] and len(rows()) == before, len(rows()))
        status, body = api.call("GET", "/admin/usage", ADMIN)
        check("...and counting goes back to the first day kept, events or totals",
              json.loads(body).get("since") == old_day, body[:200])

        # --- a deleted account
        report(api, "install-ana-1", [{"kind": "open", "at": at(5)}])
        api.call("POST", "/account/delete", ANA)
        left = rows()
        check("a deleted account's usage is gone, and what its install recorded signed out",
              not [r for r in left if r[3] == ANA or r[2] == "install-ana-1"], left)
        check("...others' stays", {r[2] for r in left} == {"install-anon-1", "install-ben-1"}, left)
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
