"""End to end: shared files, on the real server (tests/hub_harness.py) with Postgres
(Docker), an S3 server standing in for the app's bucket and the export bucket
(moto), and the fake RunPod of test_hub_mode.py. No hub here: the server schedules
in its own memory (test_hub_mode.py covers shared files through the hub). Checks:

roles (admins by ADMIN_EMAILS, uploaders added by them); the uploader's balance
(none until given, charged by the file's length, refused when short, every top-up
recorded, never below zero); a shared upload transcribed into the bucket, not the
uploader's library or quota; its link (opened by anyone signed in, Drive or not;
unknown, malformed, turned off, replaced); its audio by a signed link, with ranges;
saves (the license first, checked, merged with others' by sentence, a conflict only
for the same sentence, resolved either way, nothing overwritten); export to the
other bucket under pseudonyms; a deleted account's history kept under its pseudonym.

    python tests/test_shared_files.py
"""

import gzip
import json
import os
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer

import boto3
import psycopg2
from moto.server import ThreadedMotoServer

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, SERVER)

import test_hub_mode as stack  # noqa: E402  (its fake RunPod, sessions and API helpers)
from test_hub_mode import Api, RunPodHandler, check, free_port, results, wait_until  # noqa: E402

ADMIN, UPLOADER, OTHER, VOLUNTEER, EDITOR = (
    "ada@example.com",
    "bea@example.com",
    "cal@example.com",
    "dana@example.com",
    "eli@example.com",
)
APP_BUCKET, EXPORT_BUCKET = "app-bucket", "export-bucket"


def main():
    pg_port, app_port, rp_port, s3_port = free_port(), free_port(), free_port(), free_port()
    container = "shared-files-pg"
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
    app_db = f"postgresql://postgres:pw@127.0.0.1:{pg_port}/postgres"

    s3 = ThreadedMotoServer(ip_address="127.0.0.1", port=s3_port)
    s3.start()
    s3_url = f"http://127.0.0.1:{s3_port}"
    client = boto3.client(
        "s3", endpoint_url=s3_url, aws_access_key_id="k", aws_secret_access_key="s", region_name="us-east-1"
    )
    client.create_bucket(Bucket=APP_BUCKET)
    client.create_bucket(Bucket=EXPORT_BUCKET)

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
        RUNPOD_ENDPOINT_ID="ep-shared",
        APP_SESSION_KEY=stack.APP_SESSION_KEY,
        RUNPOD_KEY_ENCRYPTION_KEY=stack.Fernet.generate_key().decode(),
        HARNESS_DATA=os.path.join(work, "drive"),
        HARNESS_RUNPOD_URL=f"http://127.0.0.1:{rp_port}",
        TMPDIR=tmp,
        S3_ENDPOINT=s3_url,
        S3_BUCKET=APP_BUCKET,
        S3_ACCESS_KEY_ID="k",
        S3_SECRET_ACCESS_KEY="s",
        S3_REGION="us-east-1",
        EXPORT_S3_ENDPOINT=s3_url,
        EXPORT_S3_BUCKET=EXPORT_BUCKET,
        EXPORT_S3_ACCESS_KEY_ID="k",
        EXPORT_S3_SECRET_ACCESS_KEY="s",
        EXPORT_S3_PREFIX="campaign/",
        ADMIN_EMAILS=f"{ADMIN.upper()}, someone@example.com",
        SHARED_MAX_HOURS="0.01",
    )
    env.pop("HUB_URL", None)
    env.pop("APP_SERVER_TOKEN", None)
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

    def js(answer):
        status, body = answer
        try:
            return status, json.loads(body) if body else None
        except ValueError:
            return status, body

    def get(email, path):
        return js(api.call("GET", path, email))

    def post(email, path, body):
        return js(api.call("POST", path, email, body=body))

    from app_sessions import Sessions

    def bearer(email):
        token = Sessions("https://app.ivrit.ai", "test-client", stack.APP_SESSION_KEY).issue(
            "sub-" + email, email, auth_time=None
        )["token"]
        return {"Authorization": "Bearer " + token}

    shared_fields = (("shared", "true"), ("rights_confirmed", "true"))
    pg = None
    try:
        if not wait_until(alive, 90):
            raise RuntimeError("server did not start; see " + log.name)
        pg = psycopg2.connect(app_db)
        pg.autocommit = True
        sql = pg.cursor()

        def rows(query, *args):
            sql.execute(query, args)
            return sql.fetchall()

        def value(query, *args):
            return rows(query, *args)[0][0]

        # --- roles
        check("someone signed out is asked to sign in", api.call("GET", "/shared/whoami")[0] == 401)
        status, me = get(OTHER, "/shared/whoami")
        check(
            "an ordinary user is neither admin nor uploader",
            status == 200 and not me["admin"] and not me["uploader"],
            me,
        )
        check("an ordinary user may not see the admins' list", get(OTHER, "/admin/uploaders")[0] == 403)
        status, me = get(ADMIN, "/shared/whoami")
        check(
            "ADMIN_EMAILS (any case, with spaces) makes an admin, who may upload",
            status == 200 and me["admin"] and me["uploader"] and me["enabled"],
            me,
        )
        check("an admin adds an uploader", post(ADMIN, "/admin/uploaders", {"email": " Bea@Example.com "})[0] == 200)
        check(
            "an address that is not one is refused",
            post(ADMIN, "/admin/uploaders", {"email": "not-an-address"})[0] == 400,
        )
        status, listing = get(ADMIN, "/admin/uploaders")
        check(
            "the list of uploaders has them, with no hours yet",
            status == 200 and [(u["email"], u["remaining_hours"]) for u in listing["uploaders"]] == [(UPLOADER, 0)],
            listing,
        )
        status, me = get(UPLOADER, "/shared/whoami")
        check("the uploader knows they may upload, with 0 hours", me["uploader"] and me["remainingHours"] == 0, me)

        # --- the balance, before the file
        short = make_audio("short.opus", 12)
        status, _, body = api.upload(OTHER, short, "short.opus", extra=shared_fields)
        check("someone not an uploader cannot share a file", status == 403, (status, body[:200]))
        status, _, body = api.upload(UPLOADER, short, "short.opus", extra=shared_fields)
        check("an uploader with no hours is refused before the file is sent", status == 402, (status, body[:200]))
        status, answer = post(ADMIN, f"/admin/uploaders/{UPLOADER}/hours", {"hours": 0.006, "note": "first campaign"})
        check("an admin gives the uploader hours", status == 200 and answer["remaining_hours"] == 0.01, answer)
        status, _, body = api.upload(UPLOADER, short, "short.opus", extra=(("shared", "true"),))
        check(
            "an upload without the rights confirmed is refused",
            status == 400 and b"errorRightsRequired" in body,
            (status, body[:200]),
        )
        status, answer = post(
            UPLOADER,
            "/upload/precheck",
            {"file_size": 1000, "language": "he", "shared": True, "rights_confirmed": True},
        )
        check(
            "the precheck accepts a shared upload (no Drive checks, no save_audio needed)",
            status == 200 and answer.get("ok"),
            answer,
        )
        status, quota_before = get(UPLOADER, "/quota")

        # --- a shared upload
        status, events, body = api.upload(UPLOADER, short, "שיחה א.opus", extra=shared_fields)
        shared_events = [e for e in events if e.get("type") == "shared"]
        code = shared_events[0]["code"] if shared_events else None
        check(
            "a shared upload is transcoded, queued, and given its link's code",
            status == 200 and code and len(code) == 16 and any(e.get("type") == "transcoding_complete" for e in events),
            events,
        )
        balance = lambda: value("SELECT seconds_remaining FROM shared_balance WHERE email = %s", UPLOADER)  # noqa: E731
        check("its length is charged to the balance (12 s of 21.6 s)", abs(balance() - 9.6) < 1.5, balance())

        def mine_file():
            status, answer = get(UPLOADER, "/shared/mine")
            files = [f for f in (answer or {}).get("files", []) if f["code"] == code]
            return files[0] if files else None

        file = wait_until(lambda: (mine_file() or {}).get("ready") and mine_file(), 60)
        check(
            "it is transcribed, and listed as ready in Shared by me",
            file and file["ready"] and not file["failed"],
            mine_file(),
        )
        shared_id = value("SELECT id FROM shared_files WHERE code = %s", code)
        keys = sorted(o["Key"] for o in client.list_objects_v2(Bucket=APP_BUCKET).get("Contents", []))
        check(
            "its audio and transcript are in the app's bucket",
            keys == [f"shared/{shared_id}/audio.opus", f"shared/{shared_id}/results.json.gz"],
            keys,
        )
        payload = json.loads(gzip.decompress(client.get_object(Bucket=APP_BUCKET, Key=keys[1])["Body"].read()))
        check(
            "the transcript has the format of Drive's results file",
            payload["results_id"] == shared_id
            and payload["source_filename"] == "שיחה א.opus"
            and payload["results"]
            and "toc_version" in payload,
            payload,
        )
        entries = api.toc(UPLOADER) or []
        check(
            "it is not in the uploader's own library",
            not any(e.get("source_filename") == "שיחה א.opus" for e in entries),
            entries,
        )
        status, quota_after = get(UPLOADER, "/quota")
        check("their weekly quota is untouched", quota_before == quota_after, (quota_before, quota_after))

        status, events, body = api.upload(UPLOADER, short, "שיחה ב.opus", extra=shared_fields)
        errors = [e for e in events if e.get("type") == "error"]
        check(
            "a file longer than what is left of the balance is refused once its length is known",
            errors and errors[0].get("i18n_key") == "errorSharedHours",
            events,
        )
        long_file = make_audio("long.opus", 40)
        post(ADMIN, f"/admin/uploaders/{UPLOADER}/hours", {"hours": 1})
        status, events, body = api.upload(UPLOADER, long_file, "long.opus", extra=shared_fields)
        errors = [e for e in events if e.get("type") == "error"]
        check(
            "a file over SHARED_MAX_HOURS (36 s here) is refused, and its hours not taken",
            errors and errors[0].get("i18n_key") == "errorSharedTooLong",
            events,
        )
        check("...the balance is as before it", abs(balance() - (9.6 + 3600)) < 1.5, balance())
        refused_rows = value("SELECT count(*) FROM shared_files")
        check("refused uploads leave no file behind", refused_rows == 1, refused_rows)
        status, answer = post(ADMIN, f"/admin/uploaders/{UPLOADER}/hours", {"hours": -5000})
        check("taking away more hours than there are leaves zero", answer["remaining_hours"] == 0, answer)
        grants = rows("SELECT seconds, granted_by, note FROM shared_hours_grants ORDER BY granted_at")
        check(
            "every top-up is recorded with who gave it and why",
            len(grants) == 3 and grants[0][1] == ADMIN and grants[0][2] == "first campaign",
            grants,
        )

        # --- the link
        status, opened = get(VOLUNTEER, f"/shared/{code}")
        check(
            "anyone signed in opens the link: the file, ready, the license not yet accepted",
            status == 200 and opened["ready"] and not opened["licenseAccepted"] and opened["audioUrl"],
            opened,
        )
        status, body = api.call("GET", f"/shared/{code}", headers=bearer(EDITOR))
        check("someone signed in to the app only (no Drive) opens it too", status == 200, (status, body[:200]))
        check("signed out, the link asks to sign in", api.call("GET", f"/shared/{code}")[0] == 401)
        check("an unknown code is not found", get(VOLUNTEER, "/shared/AAAAAAAAAAAAAAAA")[0] == 404)
        check("a malformed code is not found", get(VOLUNTEER, "/shared/x'%20OR%201=1")[0] == 404)
        status, page = api.call("GET", f"/s/{code}")
        check("/s/<code> serves the app's page", status == 200 and b"app.js" in page, status)

        audio_url = opened["audioUrl"]
        size = client.head_object(Bucket=APP_BUCKET, Key=f"shared/{shared_id}/audio.opus")["ContentLength"]
        status, audio = api.call("GET", audio_url)
        check("its audio plays by the signed link, whole", status == 200 and len(audio) == size, (status, len(audio)))
        status, part = api.call("GET", audio_url, headers={"Range": "bytes=10-109"})
        check("...and in part, so the player can seek", status == 206 and part == audio[10:110], (status, len(part)))
        check("...not with a forged signature", api.call("GET", audio_url[:-4] + "0000")[0] == 403)
        check("...not without one", api.call("GET", f"/shared/{code}/audio")[0] == 403)
        status, raw = api.call("GET", f"/shared/{code}/results", VOLUNTEER)
        check(
            "the transcript is served as Drive's is (gzip)",
            status == 200 and json.loads(gzip.decompress(raw))["results_id"] == shared_id,
            status,
        )

        # --- saves
        segments = len(payload["results"])
        save = lambda email, body: post(email, f"/shared/{code}/versions", body)  # noqa: E731
        status, answer = save(VOLUNTEER, {"base": 0, "edits": {"0": "תוקן"}})
        check(
            "a save before accepting the license is refused",
            status == 403 and answer["i18n_key"] == "licenseRequired",
            answer,
        )
        check(
            "the license is accepted (its version must match)",
            post(VOLUNTEER, "/consents/dataset-license", {"version": "old"})[0] == 409
            and post(VOLUNTEER, "/consents/dataset-license", {"version": opened["licenseVersion"]})[0] == 200,
        )
        status, answer = save(VOLUNTEER, {"base": 0, "edits": {str(segments): "x"}})
        check("a save naming a sentence the transcript does not have is refused", status == 400, answer)
        status, answer = save(
            VOLUNTEER,
            {
                "base": 0,
                "edits": {"0": "תוקן"},
                "speakerSwaps": {"0": "SPEAKER_03"},
                "speakerNames": {"SPEAKER_03": "דנה"},
            },
        )
        check(
            "a save (with a new speaker, named) becomes version 1",
            status == 201 and answer["version"] == 1 and not answer["mergedOthers"],
            answer,
        )
        time.sleep(3.2)
        status, answer = save(
            VOLUNTEER,
            {
                "base": 1,
                "edits": {"0": "תוקן"},
                "speakerSwaps": {"0": "SPEAKER_03"},
                "speakerNames": {"SPEAKER_03": "דנה"},
            },
        )
        check("a save that changes nothing makes no version", status == 200 and answer.get("unchanged"), answer)
        status, answer = save(VOLUNTEER, {"base": 1, "edits": {"0": "תוקן שוב"}})
        check("saving again within 3 seconds is refused", status == 429, answer)

        post(EDITOR, "/consents/dataset-license", {"version": opened["licenseVersion"]})
        status, answer = save(
            EDITOR,
            {
                "base": 1,
                "edits": {"0": "תוקן"},
                "speakerSwaps": {"0": "SPEAKER_03"},
                "speakerNames": {"SPEAKER_03": "דנה", "SPEAKER_00": "אבי"},
            },
        )
        check("a second person's save becomes version 2", status == 201 and answer["version"] == 2, answer)
        time.sleep(3.2)
        status, answer = save(
            VOLUNTEER,
            {"base": 1, "edits": {}, "speakerSwaps": {"0": "SPEAKER_03"}, "speakerNames": {"SPEAKER_03": "דנה"}},
        )
        check(
            "a save from an older version, of other entries, merges with no question",
            status == 201
            and answer["version"] == 3
            and answer["mergedOthers"]
            and answer["overlay"]["speakerNames"] == {"SPEAKER_03": "דנה", "SPEAKER_00": "אבי"}
            and answer["overlay"]["edits"] == {},
            answer,
        )
        time.sleep(3.2)
        status, answer = save(
            EDITOR,
            {
                "base": 2,
                "edits": {"0": "של אלי"},
                "speakerSwaps": {"0": "SPEAKER_03"},
                "speakerNames": {"SPEAKER_03": "דנה", "SPEAKER_00": "אבי"},
            },
        )
        check(
            "both changing the same sentence is a conflict, with theirs and mine",
            status == 409
            and answer["conflicts"] == [{"map": "edits", "key": "0", "theirs": None, "mine": "של אלי"}]
            and answer["latest"]["version"] == 3,
            answer,
        )
        time.sleep(3.2)
        status, answer = save(
            EDITOR,
            {
                "base": 2,
                "edits": {"0": "של אלי"},
                "speakerSwaps": {"0": "SPEAKER_03"},
                "speakerNames": {"SPEAKER_03": "דנה", "SPEAKER_00": "אבי"},
                "resolve": "mine",
            },
        )
        check(
            "keeping mine saves version 4, mine for that sentence",
            status == 201 and answer["version"] == 4 and answer["overlay"]["edits"] == {"0": "של אלי"},
            answer,
        )
        status, latest = get(VOLUNTEER, f"/shared/{code}/edits")
        check(
            "the link opens the latest version",
            status == 200 and latest["version"] == 4 and latest["edits"] == {"0": "של אלי"},
            latest,
        )
        versions = rows("SELECT version, base, saved_by FROM shared_versions ORDER BY version")
        objects = [
            o["Key"]
            for o in client.list_objects_v2(Bucket=APP_BUCKET, Prefix=f"shared/{shared_id}/versions/").get(
                "Contents", []
            )
        ]
        check(
            "every version is kept, each its own object, none overwritten",
            [v[0] for v in versions] == [1, 2, 3, 4]
            and len(objects) == 4
            and [v[2] for v in versions] == [VOLUNTEER, EDITOR, VOLUNTEER, EDITOR],
            (versions, objects),
        )

        # --- turning the link off, a new link
        status, link = post(ADMIN, f"/admin/shared/{shared_id}/link", {"enabled": False})
        check("an admin turns the link off", status == 200 and link["link_enabled"] is False, link)
        status, answer = get(VOLUNTEER, f"/shared/{code}")
        check("...it then says it is no longer active", status == 410 and answer["i18n_key"] == "sharedLinkOff", answer)
        check("...its audio stops at once", api.call("GET", audio_url)[0] == 410)
        check("...an admin still opens it", get(ADMIN, f"/shared/{code}")[0] == 200)
        post(ADMIN, f"/admin/shared/{shared_id}/link", {"enabled": True})
        check("...and on again, it opens", get(VOLUNTEER, f"/shared/{code}")[0] == 200)
        status, link = post(ADMIN, f"/admin/shared/{shared_id}/link", {"newCode": True})
        check(
            "a new link replaces a leaked one: the old leads nowhere, the new opens",
            status == 200
            and link["code"] != code
            and get(VOLUNTEER, f"/shared/{code}")[0] == 404
            and get(VOLUNTEER, f"/shared/{link['code']}")[0] == 200,
            link,
        )
        code = link["code"]
        status, listing = get(ADMIN, "/admin/shared")
        row = listing["files"][0] if status == 200 and listing["files"] else {}
        check(
            "the admins' list shows the file: uploader, length, last saved by and when",
            row.get("uploader_email") == UPLOADER
            and row.get("version") == 4
            and row.get("saved_by") == EDITOR
            and listing["exportConfigured"],
            row,
        )
        check(
            "an ordinary user may not change a link",
            post(OTHER, f"/admin/shared/{shared_id}/link", {"enabled": False})[0] == 403,
        )

        # --- guessing links
        for i in range(31):
            last = get(OTHER, f"/shared/BBBBBBBBBBBBBB{i:02d}")[0]
        check("guessing codes is stopped after 30 misses an hour", last == 429, last)

        # --- export
        status, answer = post(ADMIN, "/admin/export", {"codes": [f"https://app.ivrit.ai/s/{code}"]})
        check("an admin exports by a pasted link", status == 202 and answer["total"] == 1, answer)
        exported = wait_until(lambda: (get(ADMIN, "/admin/shared")[1]["files"][0].get("exported_version") == 4), 30)
        prefix = f"campaign/{shared_id}/"
        names = sorted(
            o["Key"][len(prefix) :]
            for o in client.list_objects_v2(Bucket=EXPORT_BUCKET, Prefix=prefix).get("Contents", [])
        )
        check(
            "the export has donate_data's files, plus the history",
            exported
            and names
            == sorted(
                [
                    f"{shared_id}.opus",
                    f"{shared_id}.json.gz",
                    f"{shared_id}.edits.json.gz",
                    f"{shared_id}.desc.json",
                    f"{shared_id}.versions.json",
                ]
            ),
            names,
        )
        read = lambda name: client.get_object(Bucket=EXPORT_BUCKET, Key=prefix + name)["Body"].read()  # noqa: E731
        desc = json.loads(read(f"{shared_id}.desc.json"))
        history = json.loads(read(f"{shared_id}.versions.json"))
        edits_ = json.loads(gzip.decompress(read(f"{shared_id}.edits.json.gz")))
        check(
            "its description has donate_data's fields, the rights and the editors",
            {
                "user_email",
                "submitted_at",
                "checkbox_confirmed",
                "original_filename",
                "results_id",
                "language",
                "rights_text_version",
                "editors",
            }
            <= set(desc)
            and desc["checkbox_confirmed"] is True
            and len(desc["editors"]) == 2
            and all(e["accepted_at"] for e in desc["editors"]),
            desc,
        )
        everything = json.dumps([desc, history])
        check(
            "no one is named in it: pseudonyms only",
            "@" not in everything and desc["user_email"].startswith("p_"),
            everything[:300],
        )
        check(
            "the latest edits and every version are in it",
            edits_["edits"] == {"0": "של אלי"} and [v["version"] for v in history] == [1, 2, 3, 4],
            (edits_, history),
        )
        check("the audio exported whole", len(read(f"{shared_id}.opus")) == size)

        # --- an account deleted
        pseudonym = value("SELECT pseudonym FROM pseudonyms WHERE email = %s", VOLUNTEER)
        status, body = api.call("POST", "/account/delete", VOLUNTEER)
        saved_by = [r[0] for r in rows("SELECT saved_by FROM shared_versions WHERE version IN (1, 3) ORDER BY version")]
        consents = value("SELECT count(*) FROM consents WHERE user_email = %s", VOLUNTEER)
        check(
            "a deleted account's versions stay, under the pseudonym its exports had",
            status == 200 and saved_by == [pseudonym, pseudonym] and consents == 0,
            (status, saved_by, consents),
        )
    finally:
        if pg:
            pg.close()
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
        s3.stop()
        rp_server.shutdown()
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)

    failed = [name for name, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; app log: {log.name}" if failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
