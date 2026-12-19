"""Short recordings transcribed twice: by Turbo, as the user gets it, and by the zipformer
too, to see how far apart the two models are (and, later, to ask the users whose
recordings set them far apart to donate them).

On Eliezer's edges: a Hebrew file the edges run, up to `seconds` long (0 for none, which
admins set on the admin page), goes to them marked "compare" (wanted()); after handing
back Turbo's segments, the edge runs the zipformer the apps carry over the same sound on
its CPU and reports here (POST /compare; platform "edge", its instance as the device):
numbers only, never the words, and no one in it (no account). Admins read the numbers at
GET /admin/compare (the admin page), and every row at GET /admin/compare/rows (which the
admin page saves as CSV).
"""

import json
import logging
import re
import statistics
import time
from datetime import timedelta

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

import shared_files
from usage import day_of, today

logger = logging.getLogger(__name__)

SETTING = "compare_seconds"
DEFAULT_SECONDS = 60
MAX_SECONDS = 600
PLATFORMS = {"edge"}
# The zipformer's language: other files the edges run are not compared.
LANGUAGE = "he"
PROCESSORS = {"gpu", "cpu"}
NAME = re.compile(r"^[A-Za-z0-9_.:/-]{1,80}$")
WINDOW_DAYS = 90
RECENT = 50
# WER's bounds on the admin page: none at all, then up to each of these, then more.
WER_EDGES = (0.05, 0.1, 0.2, 0.3, 0.5, 1.0)
LENGTH_EDGES = (10, 20, 30, 45, 60)
# A difference worth a second look (and, later, asking to donate).
FAR = 0.3


def text(value, limit: int):
    value = str(value or "").strip()[:limit]
    return value or None


def number(value, low: float, high: float):
    """value as a float within [low, high], or None."""
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if low <= value <= high else None


def whole(value, low: int, high: int):
    value = number(value, low, high)
    return int(value) if value is not None and value == int(value) else None


def row_from(body: dict, now: float):
    """The report as a row of db.COMPARISON_COLUMNS, or None if it is not one."""
    platform = body.get("platform")
    device = text(body.get("device"), 80)
    model = body.get("model")
    other_model = body.get("otherModel")
    processor = body.get("processor")
    audio = number(body.get("audioSeconds"), 0.1, MAX_SECONDS)
    words = whole(body.get("words"), 1, 100_000)
    other_words = whole(body.get("otherWords"), 0, 100_000)
    edits = whole(body.get("edits"), 0, 200_000)
    if platform not in PLATFORMS or not device or audio is None or None in (words, other_words, edits):
        return None
    if not (isinstance(model, str) and NAME.match(model)) or not (
        isinstance(other_model, str) and NAME.match(other_model)
    ):
        return None
    # Edits can neither be fewer than the counts' difference nor more than their sum.
    if not abs(words - other_words) <= edits <= words + other_words:
        return None
    return (
        int(now),
        day_of(now),
        platform,
        text(body.get("app"), 32),
        device,
        text(body.get("soc"), 40),
        model,
        processor if processor in PROCESSORS else None,
        text(body.get("gpu"), 80),
        whole(body.get("beams"), 1, 16),
        other_model,
        audio,
        number(body.get("seconds"), 0, 36_000),
        number(body.get("otherSeconds"), 0, 36_000),
        words,
        other_words,
        edits,
        edits / words,
    )


def bucket(value: float, edges: tuple) -> int:
    """Which bucket of edges a value falls in: 0 up to the first edge, ..., len(edges) past the last."""
    return next((i for i, edge in enumerate(edges) if value <= edge), len(edges))


def summary(rows: list) -> dict:
    """Count, mean, median and 90th percentile of WER; Turbo's and the other's pace
    (their seconds over the recording's)."""
    wers = [r["wer"] for r in rows]
    pace = [r["seconds"] / r["audio_seconds"] for r in rows if r["seconds"] is not None]
    other_pace = [r["other_seconds"] / r["audio_seconds"] for r in rows if r["other_seconds"] is not None]
    return {
        "count": len(rows),
        "mean": statistics.fmean(wers) if wers else None,
        "median": statistics.median(wers) if wers else None,
        "p90": statistics.quantiles(wers, n=10)[-1] if len(wers) >= 2 else (wers[0] if wers else None),
        "far": sum(1 for w in wers if w > FAR),
        "pace": statistics.median(pace) if pace else None,
        "otherPace": statistics.median(other_pace) if other_pace else None,
        "audioSeconds": sum(r["audio_seconds"] for r in rows),
    }


def grouped(rows: list, key) -> list:
    """summary() of each group, the largest first."""
    groups = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    return sorted(({"key": k, **summary(v)} for k, v in groups.items()), key=lambda g: -g["count"])


def stats(rows: list) -> dict:
    wer_counts = [0] * (len(WER_EDGES) + 2)
    length_rows = [[] for _ in range(len(LENGTH_EDGES) + 1)]
    for r in rows:
        wer_counts[0 if r["wer"] == 0 else 1 + bucket(r["wer"], WER_EDGES)] += 1
        length_rows[bucket(r["audio_seconds"], LENGTH_EDGES)].append(r)
    return {
        "total": summary(rows),
        "wer": {"edges": WER_EDGES, "counts": wer_counts},
        "lengths": [
            {"upTo": LENGTH_EDGES[i] if i < len(LENGTH_EDGES) else None, **summary(g)}
            for i, g in enumerate(length_rows)
        ],
        "devices": grouped(rows, lambda r: r["device"]),
        "runs": grouped(rows, lambda r: " · ".join(x for x in (r["model"], r["processor"], r["gpu"]) if x)),
        "days": sorted(grouped(rows, lambda r: r["day"]), key=lambda g: g["key"]),
        "recent": [dict(r) for r in rows[-RECENT:][::-1]],
    }


async def seconds_now(db) -> int:
    row = await db.get_setting(SETTING)
    return json.loads(row["value"]) if row else DEFAULT_SECONDS


async def wanted(db, language: str, duration: float) -> bool:
    """Whether a recording in this language and this long is to be compared: Hebrew (the
    zipformer's), up to the length admins set."""
    return language == LANGUAGE and 0 < duration <= await seconds_now(db)


def install(app: FastAPI, db, app_user):
    """The comparisons' API. app_user(request) is who is asking (an email, or None)."""

    async def admin(request: Request):
        email = await app_user(request)
        if not email:
            return None, JSONResponse({"error": "signed_out"}, status_code=401)
        if not shared_files.is_admin(email):
            return None, JSONResponse({"error": "errorNotAdmin"}, status_code=403)
        return email, None

    @app.post("/compare", include_in_schema=False)
    async def report(request: Request):
        """{platform, app, device, soc, model, processor, gpu, beams, otherModel, audioSeconds,
        seconds, otherSeconds, words, otherWords, edits}: one recording transcribed by both.
        204 once kept; 400 if it is not one."""
        try:
            body = await request.json()
        except ValueError:
            body = None
        row = row_from(body, time.time()) if isinstance(body, dict) else None
        if row is None:
            return JSONResponse({"error": "errorInvalidRequest"}, status_code=400)
        await db.add_comparison(row)
        return Response(status_code=204)

    @app.get("/admin/compare", include_in_schema=False)
    async def compare_for_admins(request: Request):
        """For admins: the setting, and the comparisons of the last 90 days, in numbers."""
        _, answer = await admin(request)
        if answer:
            return answer
        setting = await db.get_setting(SETTING)
        since = (today() - timedelta(days=WINDOW_DAYS - 1)).date().isoformat()
        rows = await db.comparisons_since(since)
        return JSONResponse(
            {
                "seconds": await seconds_now(db),
                "default": DEFAULT_SECONDS,
                "max": MAX_SECONDS,
                "setBy": setting["set_by"] if setting else None,
                "setAt": setting["set_at"] if setting else None,
                "since": since,
                "far": FAR,
                **stats(rows),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/admin/compare/rows", include_in_schema=False)
    async def compare_rows(request: Request):
        """For admins: every comparison kept, {columns, rows: [[...]]}, for analysis elsewhere."""
        _, answer = await admin(request)
        if answer:
            return answer
        columns = [c.strip() for c in db.COMPARISON_COLUMNS.split(",")]
        rows = await db.comparisons_since("")
        return JSONResponse(
            {"columns": columns, "rows": [[r[c] for c in columns] for r in rows]},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/admin/compare/settings", include_in_schema=False)
    async def set_seconds(request: Request):
        """{seconds}: recordings up to this long are transcribed twice (0: none)."""
        # Read before answering: a refusal sent with the body unread resets the connection.
        try:
            body = await request.json()
        except ValueError:
            body = None
        email, answer = await admin(request)
        if answer:
            return answer
        seconds = whole(body.get("seconds"), 0, MAX_SECONDS) if isinstance(body, dict) else None
        if seconds is None:
            return JSONResponse({"error": "errorInvalidRequest"}, status_code=400)
        await db.set_setting(SETTING, json.dumps(seconds), email, int(time.time()))
        logger.info("Comparisons: %s set the length to %s seconds", email, seconds)
        return JSONResponse({"seconds": seconds}, headers={"Cache-Control": "no-store"})
