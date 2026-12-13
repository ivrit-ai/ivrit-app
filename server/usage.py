"""The Android app's usage: when it is opened, and its notifications shown and tapped,
to see how the app is used (how many people in a day, a week, a month; how often each
opens it; which notifications bring them back).

The app reports them (POST /usage), signed in or not, from a random id it made when
installed. They are kept here in full for 13 months, then only as daily totals with no
one in them (prune), and deleted with the account (db.delete_user). Each is mirrored to
PostHog under the account's pseudonym, or the install's id, never the address: this
table is the record, PostHog a copy. Admins read it at GET /admin/usage (the admin page).
"""

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

import shared_files

logger = logging.getLogger(__name__)

KINDS = {"open": "app-open", "notification_shown": "notification-shown", "notification_tapped": "notification-tapped"}
# Which notification (Notifications.java): a message from a service, a shared
# recording's transcript, one transcribed on the phone (or failed), the phone ready to
# transcribe, and the one-time "notifications work".
NOTIFICATIONS = {"message", "transcript", "local_ready", "local_failed", "prepared", "notifications_work"}
PLATFORMS = {"android"}
MAX_EVENTS = 200
# The app keeps what it could not send, a while: older reports are not believed.
MAX_AGE_SECONDS = 30 * 86400
RETENTION_DAYS = 395  # 13 months
ISRAEL = ZoneInfo("Asia/Jerusalem")
WINDOWS = (1, 7, 30, 90, 365)
SERIES_DAYS = 90
INSTALL_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def day_of(at: float) -> str:
    return datetime.fromtimestamp(at, ISRAEL).date().isoformat()


def today() -> datetime:
    return datetime.now(ISRAEL)


def rows_from(body: dict, email: Optional[str], now: float) -> Optional[list]:
    """The report's events as rows for db.add_usage_events, or None if it is not one.
    Events of unknown kinds, or from too long ago (or ahead), are left out."""
    install_id = body.get("install")
    platform = body.get("platform")
    events = body.get("events")
    if not isinstance(install_id, str) or not INSTALL_ID.match(install_id) or platform not in PLATFORMS:
        return None
    if not isinstance(events, list) or len(events) > MAX_EVENTS:
        return None
    version = str(body.get("version") or "")[:32] or None
    rows = []
    for event in events:
        if not isinstance(event, dict) or event.get("kind") not in KINDS:
            continue
        try:
            at = float(event.get("at")) / 1000
        except (TypeError, ValueError):
            continue
        if not (now - MAX_AGE_SECONDS <= at <= now + 300):
            continue
        notification = None
        if event["kind"] != "open":
            notification = event.get("notification") if event.get("notification") in NOTIFICATIONS else "other"
        rows.append((int(at), day_of(at), event["kind"], notification, platform, version, install_id, email))
    return rows


async def prune(db):
    """Days past the retention become totals, their events deleted."""
    await db.roll_up_usage((today() - timedelta(days=RETENTION_DAYS)).date().isoformat())


def install(app: FastAPI, db, app_user: Callable, mirror: Callable):
    """The usage API. app_user(request) is who is asking (an email, or None);
    mirror(distinct_id, event, properties, at) copies one event to PostHog."""

    @app.post("/usage", include_in_schema=False)
    async def report(request: Request):
        """{install, platform, version, events: [{kind, at (ms), notification?}]}: what
        the app did since it last reported. 204 once kept; 400 if it is not a report."""
        try:
            body = await request.json()
        except ValueError:
            body = None
        email = await app_user(request)
        email = shared_files.person(email) if email else None
        rows = rows_from(body, email, time.time()) if isinstance(body, dict) else None
        if rows is None:
            return JSONResponse({"error": "errorInvalidRequest"}, status_code=400)
        await db.add_usage_events(rows)
        who = await db.pseudonym_for(email, int(time.time())) if email else "install:" + body["install"]
        for at, _, kind, notification, platform, version, install_id, _ in rows:
            properties = {"platform": platform, "app_version": version, "install": install_id, "signed_in": bool(email)}
            if notification:
                properties["notification"] = notification
            mirror(who, KINDS[kind], properties, at)
        return Response(status_code=204)

    @app.get("/admin/usage", include_in_schema=False)
    async def usage_for_admins(request: Request):
        """For admins: installs, accounts and opens over the last day, week, month and
        more; each of the last 90 days; the notifications of the last 30, shown and tapped."""
        email = await app_user(request)
        if not email:
            return JSONResponse({"error": "signed_out"}, status_code=401)
        if not shared_files.is_admin(email):
            return JSONResponse({"error": "errorNotAdmin"}, status_code=403)
        now = today()

        def since(days: int) -> str:
            return (now - timedelta(days=days - 1)).date().isoformat()

        windows = []
        for days in WINDOWS:
            row = await db.usage_since(since(days))
            windows.append({"days": days, "installs": row["installs"], "accounts": row["accounts"], "opens": int(row["opens"] or 0)})
        start = since(SERIES_DAYS)
        series = await db.usage_rolled_up_days(start) + await db.usage_days(start)
        return JSONResponse(
            {
                "since": await db.usage_first_day(),
                "today": now.date().isoformat(),
                "windows": windows,
                "days": [{key: (int(value or 0) if key != "day" else value) for key, value in d.items()} for d in series],
                "notifications": [
                    {"notification": n["notification"], "shown": int(n["shown"] or 0), "tapped": int(n["tapped"] or 0)}
                    for n in await db.usage_notifications(since(30))
                ],
            },
            headers={"Cache-Control": "no-store"},
        )


def mirror_to(ph) -> Callable:
    """The mirror for a PostHog client (None: no copy)."""

    def mirror(distinct_id: str, event: str, properties: dict, at: int):
        if ph is None:
            return
        try:
            ph.capture(
                distinct_id=distinct_id,
                event=event,
                properties={**properties, "source": "app.ivrit.ai"},
                timestamp=datetime.fromtimestamp(at, timezone.utc),
            )
        except Exception as e:
            logger.warning("PostHog did not take a usage event: %r", e)

    return mirror
