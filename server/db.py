"""Unified async SQL state layer.

Source of truth for durable data (quota buckets, stats counters).
Sessions stay in memory — they're keyed on an ephemeral cookie and re-login
after a restart is cheap, so there's nothing worth persisting.
Uses SQLite (aiosqlite) when running locally and Postgres (asyncpg) on xhost.

Write ``?``-style SQL everywhere; the Postgres adapter rewrites ``?`` -> ``$n``.
Both backends support ``INSERT ... ON CONFLICT(...) DO UPDATE`` with ``excluded``.

The schema is owned by Alembic (see ``alembic/``); ``run_migrations`` applies it
at startup. Runtime queries use the async drivers below, not SQLAlchemy.
"""

import re
import os
import asyncio
import logging
import secrets
import time

logger = logging.getLogger("transcribe_service.db")

# Depth columns of queue_samples, in the order they are bound to SQL parameters.
QUEUE_DEPTH_FIELDS = (
    "queued_short",
    "queued_long",
    "queued_private",
    "running_short",
    "running_long",
    "running_private",
    "transcoding_queued",
    "transcoding_running",
)


def run_migrations(url: str):
    """Apply Alembic migrations up to head against ``url`` (synchronous).

    ``url`` is a SQLAlchemy URL: ``sqlite:///abs/path/state.db`` locally or the
    ``postgresql://`` DSN on xhost. Uses sync drivers (stdlib sqlite3 / psycopg2)
    independently of the async runtime pool.
    """
    from alembic.config import Config
    from alembic import command

    if url.startswith("sqlite:///"):
        path = url[len("sqlite:///"):]
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    elif url.startswith("postgresql://"):
        # Name the driver: SQLAlchemy 2.1 defaults bare postgresql:// to psycopg (v3).
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]

    here = os.path.dirname(os.path.abspath(__file__))
    cfg = Config(os.path.join(here, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(here, "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    logger.info("Database migrations applied (head)")


class Database:
    def __init__(self, *, backend: str, dsn: str = None, path: str = None):
        assert backend in ("sqlite", "postgres")
        self.backend = backend
        self._dsn = dsn
        self._path = path
        self._pool = None          # postgres
        self._conn = None          # sqlite connection
        self._lock = None          # serialize sqlite writes

    # ---- connection lifecycle ----

    async def connect(self):
        if self.backend == "postgres":
            import asyncpg
            self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=5)
        else:
            import aiosqlite
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            self._conn = await aiosqlite.connect(self._path)
            self._conn.row_factory = aiosqlite.Row
            await self._conn.execute("PRAGMA journal_mode=WAL")
            self._lock = asyncio.Lock()
        logger.info("Database connected (backend=%s)", self.backend)

    async def close(self):
        if self._pool is not None:
            await self._pool.close()
        if self._conn is not None:
            await self._conn.close()

    def _q(self, sql: str) -> str:
        if self.backend != "postgres":
            return sql
        counter = {"i": 0}

        def repl(_):
            counter["i"] += 1
            return f"${counter['i']}"

        return re.sub(r"\?", repl, sql)

    async def execute(self, sql: str, *params):
        sql = self._q(sql)
        if self.backend == "postgres":
            await self._pool.execute(sql, *params)
        else:
            async with self._lock:
                await self._conn.execute(sql, params)
                await self._conn.commit()

    async def fetchrow(self, sql: str, *params):
        sql = self._q(sql)
        if self.backend == "postgres":
            row = await self._pool.fetchrow(sql, *params)
            return dict(row) if row else None
        else:
            async with self._lock:
                cur = await self._conn.execute(sql, params)
                row = await cur.fetchone()
                await cur.close()
            return dict(row) if row else None

    async def fetch(self, sql: str, *params):
        sql = self._q(sql)
        if self.backend == "postgres":
            rows = await self._pool.fetch(sql, *params)
            return [dict(r) for r in rows]
        else:
            async with self._lock:
                cur = await self._conn.execute(sql, params)
                rows = await cur.fetchall()
                await cur.close()
            return [dict(r) for r in rows]

    async def write_returning(self, sql: str, *params):
        """A write with RETURNING, as one statement: the row it returned, or None when
        it changed nothing (a conditional UPDATE that did not match, an INSERT ... ON
        CONFLICT DO NOTHING that met a conflict)."""
        sql = self._q(sql)
        if self.backend == "postgres":
            row = await self._pool.fetchrow(sql, *params)
            return dict(row) if row else None
        async with self._lock:
            cur = await self._conn.execute(sql, params)
            row = await cur.fetchone()
            await cur.close()
            await self._conn.commit()
        return dict(row) if row else None

    # ---- quota buckets ----

    async def get_quota(self, user_email: str):
        return await self.fetchrow(
            "SELECT seconds_remaining, last_update, max_seconds FROM quota_buckets WHERE user_email = ?",
            user_email,
        )

    async def save_quota(self, user_email: str, seconds_remaining: float, last_update: float, max_seconds: float):
        await self.execute(
            "INSERT INTO quota_buckets (user_email, seconds_remaining, last_update, max_seconds) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (user_email) DO UPDATE SET "
            "seconds_remaining = excluded.seconds_remaining, last_update = excluded.last_update, max_seconds = excluded.max_seconds",
            user_email,
            seconds_remaining,
            last_update,
            max_seconds,
        )

    # ---- Drive grants (refresh tokens, encrypted by the caller) ----

    async def save_drive_grant(self, user_email: str, encrypted_refresh_token: str, updated_at: int):
        await self.execute(
            "INSERT INTO drive_grants (user_email, refresh_token, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (user_email) DO UPDATE SET "
            "refresh_token = excluded.refresh_token, updated_at = excluded.updated_at",
            user_email,
            encrypted_refresh_token,
            updated_at,
        )

    async def get_drive_grant(self, user_email: str):
        row = await self.fetchrow("SELECT refresh_token FROM drive_grants WHERE user_email = ?", user_email)
        return row["refresh_token"] if row else None

    # ---- user settings ----

    async def get_clips_to_drive(self, user_email: str):
        row = await self.fetchrow("SELECT clips_to_drive FROM user_settings WHERE user_email = ?", user_email)
        return row["clips_to_drive"] if row else None

    async def set_clips_to_drive(self, user_email: str, on: bool, updated_at: int):
        await self.execute(
            "INSERT INTO user_settings (user_email, clips_to_drive, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (user_email) DO UPDATE SET "
            "clips_to_drive = excluded.clips_to_drive, updated_at = excluded.updated_at",
            user_email,
            on,
            updated_at,
        )

    async def get_local_only(self, user_email: str) -> bool:
        row = await self.fetchrow("SELECT local_only FROM user_settings WHERE user_email = ?", user_email)
        return bool(row and row["local_only"])

    async def set_local_only(self, user_email: str, on: bool, updated_at: int):
        await self.execute(
            "INSERT INTO user_settings (user_email, local_only, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (user_email) DO UPDATE SET "
            "local_only = excluded.local_only, updated_at = excluded.updated_at",
            user_email,
            on,
            updated_at,
        )

    # ---- the on-device benchmark (bench.py) ----

    async def add_bench_result(
        self,
        run_id: str,
        created_at: int,
        benchmark: str,
        device: str,
        engine: str,
        app: str,
        seconds: float,
        wer: float,
        verified: bool,
        body: str,
    ):
        await self.execute(
            "INSERT INTO bench_results (id, created_at, benchmark, device, engine, app, seconds, wer, verified, body) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            run_id,
            created_at,
            benchmark,
            device,
            engine,
            app,
            seconds,
            wer,
            verified,
            body,
        )

    async def get_bench_result(self, run_id: str):
        return await self.fetchrow("SELECT * FROM bench_results WHERE id = ?", run_id)

    async def bench_board(self, benchmark: str, verified_only: bool, limit: int):
        """Each phone's fastest run (of those verified, or of all), fastest first."""
        return await self.fetch(
            "SELECT * FROM bench_results b WHERE benchmark = ? AND (verified OR NOT ?) AND seconds = "
            "(SELECT MIN(seconds) FROM bench_results c "
            "WHERE c.benchmark = b.benchmark AND c.device = b.device AND (c.verified OR NOT ?)) "
            "ORDER BY seconds LIMIT ?",
            benchmark,
            verified_only,
            verified_only,
            limit,
        )

    async def bench_runs(self, benchmark: str, limit: int):
        """Every run, verified or not, newest first."""
        return await self.fetch(
            "SELECT * FROM bench_results WHERE benchmark = ? ORDER BY created_at DESC LIMIT ?",
            benchmark,
            limit,
        )

    # ---- web push subscriptions ----

    async def save_push_subscription(
        self, endpoint: str, user_email: str, p256dh: str, auth: str, lang: str, created_at: int
    ):
        await self.execute(
            "INSERT INTO push_subscriptions (endpoint, user_email, p256dh, auth, lang, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (endpoint) DO UPDATE SET "
            "user_email = excluded.user_email, p256dh = excluded.p256dh, "
            "auth = excluded.auth, lang = excluded.lang",
            endpoint,
            user_email,
            p256dh,
            auth,
            lang,
            created_at,
        )

    async def get_push_subscriptions(self, user_email: str) -> list:
        return await self.fetch(
            "SELECT endpoint, p256dh, auth, lang FROM push_subscriptions WHERE user_email = ?",
            user_email,
        )

    async def delete_push_subscription(self, endpoint: str, user_email: str):
        await self.execute("DELETE FROM push_subscriptions WHERE endpoint = ? AND user_email = ?", endpoint, user_email)

    async def delete_user(self, user_email: str):
        """Everything kept here about one account (its account is being deleted). What
        it gave to shared files stays, under its pseudonym instead of its address, so
        the files' history holds together without naming the person."""
        for table in ("quota_buckets", "drive_grants", "user_settings", "push_subscriptions", "consents"):
            await self.execute(f"DELETE FROM {table} WHERE user_email = ?", user_email)
        took_part = await self.fetchrow(
            "SELECT 1 AS yes FROM shared_versions WHERE saved_by = ? UNION ALL "
            "SELECT 1 FROM shared_files WHERE uploader_email = ? UNION ALL "
            "SELECT 1 FROM shared_hours_grants WHERE email = ? LIMIT 1",
            user_email,
            user_email,
            user_email,
        )
        if took_part:
            pseudonym = await self.pseudonym_for(user_email, int(time.time()))
            await self.execute("UPDATE shared_versions SET saved_by = ? WHERE saved_by = ?", pseudonym, user_email)
            await self.execute(
                "UPDATE shared_files SET uploader_email = ? WHERE uploader_email = ?", pseudonym, user_email
            )
            await self.execute("UPDATE shared_hours_grants SET email = ? WHERE email = ?", pseudonym, user_email)
        for table in ("uploaders", "shared_balance", "pseudonyms"):
            await self.execute(f"DELETE FROM {table} WHERE email = ?", user_email)

    # ---- shared files: uploaders ----

    async def add_uploader(self, email: str, added_by: str, added_at: int):
        await self.execute(
            "INSERT INTO uploaders (email, added_by, added_at) VALUES (?, ?, ?) ON CONFLICT (email) DO NOTHING",
            email,
            added_by,
            added_at,
        )

    async def remove_uploader(self, email: str):
        await self.execute("DELETE FROM uploaders WHERE email = ?", email)

    async def is_uploader(self, email: str) -> bool:
        return await self.fetchrow("SELECT 1 AS yes FROM uploaders WHERE email = ?", email) is not None

    async def list_uploaders(self) -> list:
        """Every uploader, with the hours left on their balance."""
        return await self.fetch(
            "SELECT u.email, u.added_by, u.added_at, COALESCE(b.seconds_remaining, 0) AS seconds_remaining "
            "FROM uploaders u LEFT JOIN shared_balance b ON b.email = u.email ORDER BY u.added_at"
        )

    # ---- shared files: the uploader's balance ----

    async def get_balance(self, email: str) -> float:
        row = await self.fetchrow("SELECT seconds_remaining FROM shared_balance WHERE email = ?", email)
        return float(row["seconds_remaining"]) if row else 0.0

    async def charge_balance(self, email: str, seconds: float, at: int):
        """Spend seconds from the balance, if it covers them, in one statement (two
        uploads at once cannot both spend the same hours): what is left, or None when
        it does not cover them."""
        row = await self.write_returning(
            "UPDATE shared_balance SET seconds_remaining = seconds_remaining - CAST(? AS DOUBLE PRECISION), "
            "updated_at = ? WHERE email = ? AND seconds_remaining >= CAST(? AS DOUBLE PRECISION) "
            "RETURNING seconds_remaining",
            seconds,
            at,
            email,
            seconds,
        )
        return float(row["seconds_remaining"]) if row else None

    async def add_balance(self, email: str, seconds: float, at: int) -> float:
        """Add seconds to the balance (negative takes them away, never below zero):
        what it is now."""
        row = await self.write_returning(
            "INSERT INTO shared_balance (email, seconds_remaining, updated_at) "
            "VALUES (?, CASE WHEN CAST(? AS DOUBLE PRECISION) < 0 THEN 0 ELSE CAST(? AS DOUBLE PRECISION) END, ?) "
            "ON CONFLICT (email) DO UPDATE SET updated_at = excluded.updated_at, seconds_remaining = "
            "CASE WHEN shared_balance.seconds_remaining + CAST(? AS DOUBLE PRECISION) < 0 THEN 0 "
            "ELSE shared_balance.seconds_remaining + CAST(? AS DOUBLE PRECISION) END "
            "RETURNING seconds_remaining",
            email,
            seconds,
            seconds,
            at,
            seconds,
            seconds,
        )
        return float(row["seconds_remaining"])

    async def record_hours_grant(self, grant_id: str, email: str, seconds: float, granted_by: str, note, at: int):
        await self.execute(
            "INSERT INTO shared_hours_grants (id, email, seconds, granted_by, note, granted_at) VALUES (?, ?, ?, ?, ?, ?)",
            grant_id,
            email,
            seconds,
            granted_by,
            note,
            at,
        )

    # ---- shared files: the files ----

    async def add_shared_file(
        self,
        shared_id: str,
        code: str,
        uploader_email: str,
        source_filename: str,
        language: str,
        duration_seconds: float,
        created_at: int,
        rights_confirmed_at: int,
        rights_text_version: str,
    ):
        await self.execute(
            "INSERT INTO shared_files (id, code, uploader_email, source_filename, language, duration_seconds, "
            "created_at, rights_confirmed_at, rights_text_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            shared_id,
            code,
            uploader_email,
            source_filename,
            language,
            duration_seconds,
            created_at,
            rights_confirmed_at,
            rights_text_version,
        )

    # A shared file with its latest version (null when nobody saved yet).
    _SHARED_WITH_LATEST = (
        "SELECT f.*, v.version, v.saved_by, v.saved_at FROM shared_files f "
        "LEFT JOIN shared_versions v ON v.shared_id = f.id "
        "AND v.version = (SELECT MAX(w.version) FROM shared_versions w WHERE w.shared_id = f.id) "
    )

    async def get_shared_by_code(self, code: str):
        return await self.fetchrow(self._SHARED_WITH_LATEST + "WHERE f.code = ?", code)

    async def get_shared(self, shared_id: str):
        return await self.fetchrow(self._SHARED_WITH_LATEST + "WHERE f.id = ?", shared_id)

    async def list_shared(self) -> list:
        return await self.fetch(self._SHARED_WITH_LATEST + "ORDER BY f.created_at DESC")

    async def list_shared_by(self, uploader_email: str) -> list:
        return await self.fetch(self._SHARED_WITH_LATEST + "WHERE f.uploader_email = ? ORDER BY f.created_at DESC",
                                uploader_email)

    async def set_shared_ready(self, shared_id: str, at: int):
        await self.execute("UPDATE shared_files SET ready_at = ?, failure_reason = NULL WHERE id = ?", at, shared_id)

    async def set_shared_failed(self, shared_id: str, reason: str):
        await self.execute("UPDATE shared_files SET failure_reason = ? WHERE id = ? AND ready_at IS NULL",
                           reason, shared_id)

    async def set_shared_link(self, shared_id: str, enabled: bool):
        await self.execute("UPDATE shared_files SET link_enabled = ? WHERE id = ?", enabled, shared_id)

    async def set_shared_code(self, shared_id: str, code: str):
        await self.execute("UPDATE shared_files SET code = ? WHERE id = ?", code, shared_id)

    async def set_shared_exported(self, shared_id: str, at: int, version):
        await self.execute(
            "UPDATE shared_files SET exported_at = ?, exported_version = ?, export_error = NULL WHERE id = ?",
            at,
            version,
            shared_id,
        )

    async def set_shared_export_error(self, shared_id: str, error: str):
        await self.execute("UPDATE shared_files SET export_error = ? WHERE id = ?", error, shared_id)

    # ---- shared files: versions ----

    async def get_shared_version(self, shared_id: str, version: int):
        return await self.fetchrow(
            "SELECT * FROM shared_versions WHERE shared_id = ? AND version = ?", shared_id, version
        )

    async def latest_shared_version(self, shared_id: str):
        return await self.fetchrow(
            "SELECT * FROM shared_versions WHERE shared_id = ? ORDER BY version DESC LIMIT 1", shared_id
        )

    async def add_shared_version(
        self, shared_id: str, version: int, base: int, object_key: str, saved_by: str, saved_at: int
    ) -> bool:
        """Claim this version number for a save: False when another save took it first."""
        row = await self.write_returning(
            "INSERT INTO shared_versions (shared_id, version, base, object_key, saved_by, saved_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (shared_id, version) DO NOTHING RETURNING version",
            shared_id,
            version,
            base,
            object_key,
            saved_by,
            saved_at,
        )
        return row is not None

    async def list_shared_versions(self, shared_id: str) -> list:
        return await self.fetch(
            "SELECT version, base, saved_by, saved_at FROM shared_versions WHERE shared_id = ? ORDER BY version",
            shared_id,
        )

    # ---- consents ----

    async def add_consent(self, user_email: str, kind: str, version: str, accepted_at: int):
        await self.execute(
            "INSERT INTO consents (user_email, kind, version, accepted_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (user_email, kind, version) DO NOTHING",
            user_email,
            kind,
            version,
            accepted_at,
        )

    async def get_consent(self, user_email: str, kind: str, version: str):
        return await self.fetchrow(
            "SELECT accepted_at FROM consents WHERE user_email = ? AND kind = ? AND version = ?",
            user_email,
            kind,
            version,
        )

    # ---- pseudonyms (exports name nobody) ----

    async def pseudonym_for(self, email: str, at: int) -> str:
        """This person's stand-in, made the first time it is asked for. An address that
        is a pseudonym already (its account deleted) is its own."""
        if email.startswith("p_"):
            return email
        await self.execute(
            "INSERT INTO pseudonyms (email, pseudonym, created_at) VALUES (?, ?, ?) ON CONFLICT (email) DO NOTHING",
            email,
            "p_" + secrets.token_hex(8),
            at,
        )
        row = await self.fetchrow("SELECT pseudonym FROM pseudonyms WHERE email = ?", email)
        return row["pseudonym"]

    # ---- stats counters ----

    async def incr_stat(self, key: str, amount: float):
        await self.execute(
            "INSERT INTO stats (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = stats.value + excluded.value",
            key,
            amount,
        )

    async def get_stats(self) -> dict:
        rows = await self.fetch("SELECT key, value FROM stats")
        return {r["key"]: r["value"] for r in rows}

    # ---- history: finished jobs and queue depth over time ----

    async def record_job_event(
        self, ts: int, job_type: str, language: str, audio_seconds: float, transcribe_seconds: float, status: str
    ):
        await self.execute(
            "INSERT INTO job_events (ts, job_type, language, audio_seconds, transcribe_seconds, status) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ts,
            job_type,
            language,
            audio_seconds,
            transcribe_seconds,
            status,
        )

    async def get_job_buckets(self, since_ts: int, bucket_seconds: int) -> list:
        """Jobs and audio grouped into fixed-width time buckets, split by status.

        Groups by the output ordinal: repeating the bucket expression in GROUP BY would
        bind a second pair of parameters, which Postgres refuses to match to the first.
        """
        return await self.fetch(
            "SELECT (ts / ?) * ? AS bucket, status, "
            "COUNT(*) AS jobs, SUM(audio_seconds) AS audio_seconds, SUM(transcribe_seconds) AS transcribe_seconds "
            "FROM job_events WHERE ts >= ? "
            "GROUP BY 1, status",
            bucket_seconds,
            bucket_seconds,
            since_ts,
        )

    async def get_job_languages(self, since_ts: int) -> list:
        return await self.fetch(
            "SELECT language, COUNT(*) AS jobs, SUM(audio_seconds) AS audio_seconds "
            "FROM job_events WHERE ts >= ? AND status = 'completed' "
            "GROUP BY language ORDER BY COUNT(*) DESC",
            since_ts,
        )

    async def get_job_types(self, since_ts: int) -> list:
        return await self.fetch(
            "SELECT job_type, COUNT(*) AS jobs, SUM(audio_seconds) AS audio_seconds "
            "FROM job_events WHERE ts >= ? AND status = 'completed' "
            "GROUP BY job_type",
            since_ts,
        )

    async def get_queue_sample(self, bucket_ts: int):
        return await self.fetchrow("SELECT * FROM queue_samples WHERE bucket_ts = ?", bucket_ts)

    async def save_queue_sample(self, bucket_ts: int, depths: dict):
        cols = ", ".join(QUEUE_DEPTH_FIELDS)
        placeholders = ", ".join("?" for _ in QUEUE_DEPTH_FIELDS)
        updates = ", ".join(f"{f} = excluded.{f}" for f in QUEUE_DEPTH_FIELDS)
        await self.execute(
            f"INSERT INTO queue_samples (bucket_ts, {cols}) VALUES (?, {placeholders}) "
            f"ON CONFLICT (bucket_ts) DO UPDATE SET {updates}",
            bucket_ts,
            *(depths[f] for f in QUEUE_DEPTH_FIELDS),
        )

    async def get_queue_samples(self, since_ts: int) -> list:
        return await self.fetch(
            "SELECT * FROM queue_samples WHERE bucket_ts >= ? ORDER BY bucket_ts", since_ts
        )

    async def prune_history(self, job_events_before: int, queue_samples_before: int):
        await self.execute("DELETE FROM job_events WHERE ts < ?", job_events_before)
        await self.execute("DELETE FROM queue_samples WHERE bucket_ts < ?", queue_samples_before)
