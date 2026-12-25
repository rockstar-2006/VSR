"""Idempotent database & Redis cache layer for VTU Stipend Radar.

Supports:
- PostgreSQL (Supabase / Neon / Render) when DATABASE_URL is set.
- SQLite (data/app.db) automatically when DATABASE_URL is not set.
- Optional Redis (REDIS_URL) for OTP TTL storage & rate-limiting, with DB fallback.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import psycopg
    from psycopg.rows import dict_row

    HAS_PSYCOPG = True
except ImportError:
    HAS_PSYCOPG = False

try:
    import redis as redis_lib

    HAS_REDIS = True
except ImportError:
    HAS_REDIS = False

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SQLITE_PATH = DATA_DIR / "app.db"

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
REDIS_URL = os.environ.get("REDIS_URL", "").strip()

_db_lock = threading.Lock()
_redis_client: Any = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_postgres() -> bool:
    if not DATABASE_URL or "[YOUR-DATABASE-PASSWORD]" in DATABASE_URL:
        return False
    return bool(HAS_PSYCOPG and DATABASE_URL.startswith(("postgres://", "postgresql://")))


def get_redis() -> Any:
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    if REDIS_URL and HAS_REDIS:
        try:
            _redis_client = redis_lib.from_url(REDIS_URL, decode_responses=True)
            _redis_client.ping()
            return _redis_client
        except Exception as exc:
            print(f"[warn] Redis unavailable, using DB fallback: {exc}")
            _redis_client = False
    return None


def _safe_database_url(url: str) -> str:
    """URL-encode special characters (like '@') in the DB password automatically."""
    if "://" not in url or "@" not in url:
        return url
    scheme, rest = url.split("://", 1)
    if "/" in rest:
        authority, path_part = rest.split("/", 1)
        path_suffix = "/" + path_part
    else:
        authority, path_suffix = rest, ""
    if "@" not in authority or ":" not in authority.rsplit("@", 1)[0]:
        return url
    userinfo, hostport = authority.rsplit("@", 1)
    user, raw_pass = userinfo.split(":", 1)
    encoded_pass = urllib.parse.quote(urllib.parse.unquote(raw_pass), safe="")
    return f"{scheme}://{user}:{encoded_pass}@{hostport}{path_suffix}"


def _pg_conn():
    return psycopg.connect(_safe_database_url(DATABASE_URL), row_factory=dict_row)


def _sqlite_conn():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(SQLITE_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_schema() -> str:
    """Idempotently create all required tables in PostgreSQL (Supabase) or SQLite."""
    if is_postgres():
        stmts = [
            """
            CREATE TABLE IF NOT EXISTS users (
                id BIGSERIAL PRIMARY KEY,
                phone VARCHAR(20) UNIQUE NOT NULL,
                name VARCHAR(120) DEFAULT '',
                usn VARCHAR(40) DEFAULT '',
                branch VARCHAR(80) DEFAULT '',
                preferred_mode VARCHAR(20) DEFAULT 'ALL',
                min_stipend INTEGER DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS otp_codes (
                phone VARCHAR(20) PRIMARY KEY,
                code_hash VARCHAR(128) NOT NULL,
                expires_at BIGINT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at BIGINT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS internships (
                id BIGINT PRIMARY KEY,
                slug VARCHAR(255) NOT NULL,
                first_seen_at TIMESTAMPTZ NOT NULL,
                last_seen_at TIMESTAMPTZ NOT NULL,
                is_initial_seed BOOLEAN NOT NULL DEFAULT FALSE,
                payload JSONB NOT NULL,
                detail_cache JSONB
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS user_internship_actions (
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                internship_id BIGINT NOT NULL,
                saved BOOLEAN NOT NULL DEFAULT FALSE,
                applied BOOLEAN NOT NULL DEFAULT FALSE,
                skipped BOOLEAN NOT NULL DEFAULT FALSE,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (user_id, internship_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                endpoint TEXT PRIMARY KEY,
                user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS alert_types VARCHAR(40) DEFAULT 'ALL'",
            "ALTER TABLE users ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE otp_codes ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE internships ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE user_internship_actions ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE push_subscriptions ENABLE ROW LEVEL SECURITY",
        ]
        with _pg_conn() as conn:
            with conn.cursor() as cur:
                for s in stmts:
                    cur.execute(s)
            conn.commit()
        return "postgres"

    stmts = [
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT UNIQUE NOT NULL,
            name TEXT DEFAULT '',
            usn TEXT DEFAULT '',
            branch TEXT DEFAULT '',
            preferred_mode TEXT DEFAULT 'ALL',
            min_stipend INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS otp_codes (
            phone TEXT PRIMARY KEY,
            code_hash TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS internships (
            id INTEGER PRIMARY KEY,
            slug TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            is_initial_seed INTEGER NOT NULL DEFAULT 0,
            payload TEXT NOT NULL,
            detail_cache TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_internship_actions (
            user_id INTEGER NOT NULL,
            internship_id INTEGER NOT NULL,
            saved INTEGER NOT NULL DEFAULT 0,
            applied INTEGER NOT NULL DEFAULT 0,
            skipped INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, internship_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            endpoint TEXT PRIMARY KEY,
            user_id INTEGER,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """,
    ]
    with _db_lock, _sqlite_conn() as conn:
        for s in stmts:
            conn.execute(s)
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "alert_types" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN alert_types TEXT DEFAULT 'ALL'")
        conn.commit()
    return "sqlite"


# --- OTP Storage (Redis preferred, DB fallback) ---

def store_otp(phone: str, code_hash: str, ttl_seconds: int = 300) -> None:
    now = int(time.time())
    expires_at = now + ttl_seconds
    r = get_redis()
    if r:
        r.hset(f"otp:{phone}", mapping={"code_hash": code_hash, "attempts": "0", "created_at": str(now)})
        r.expire(f"otp:{phone}", ttl_seconds)
        return

    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO otp_codes (phone, code_hash, expires_at, attempts, created_at)
                VALUES (%s, %s, %s, 0, %s)
                ON CONFLICT (phone) DO UPDATE SET
                    code_hash = EXCLUDED.code_hash,
                    expires_at = EXCLUDED.expires_at,
                    attempts = 0,
                    created_at = EXCLUDED.created_at
                """,
                (phone, code_hash, expires_at, now),
            )
            conn.commit()
    else:
        with _db_lock, _sqlite_conn() as conn:
            conn.execute(
                """
                INSERT INTO otp_codes (phone, code_hash, expires_at, attempts, created_at)
                VALUES (?, ?, ?, 0, ?)
                ON CONFLICT(phone) DO UPDATE SET
                    code_hash = excluded.code_hash,
                    expires_at = excluded.expires_at,
                    attempts = 0,
                    created_at = excluded.created_at
                """,
                (phone, code_hash, expires_at, now),
            )
            conn.commit()


def get_otp_record(phone: str) -> dict[str, Any] | None:
    r = get_redis()
    if r:
        data = r.hgetall(f"otp:{phone}")
        if not data:
            return None
        return {
            "phone": phone,
            "code_hash": data["code_hash"],
            "attempts": int(data.get("attempts", 0)),
            "expires_at": int(time.time()) + max(0, r.ttl(f"otp:{phone}")),
        }

    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM otp_codes WHERE phone = %s", (phone,))
            row = cur.fetchone()
            return dict(row) if row else None
    else:
        with _db_lock, _sqlite_conn() as conn:
            row = conn.execute("SELECT * FROM otp_codes WHERE phone = ?", (phone,)).fetchone()
            return dict(row) if row else None


def increment_otp_attempts(phone: str) -> None:
    r = get_redis()
    if r:
        r.hincrby(f"otp:{phone}", "attempts", 1)
        return
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute("UPDATE otp_codes SET attempts = attempts + 1 WHERE phone = %s", (phone,))
            conn.commit()
    else:
        with _db_lock, _sqlite_conn() as conn:
            conn.execute("UPDATE otp_codes SET attempts = attempts + 1 WHERE phone = ?", (phone,))
            conn.commit()


def delete_otp(phone: str) -> None:
    r = get_redis()
    if r:
        r.delete(f"otp:{phone}")
        return
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM otp_codes WHERE phone = %s", (phone,))
            conn.commit()
    else:
        with _db_lock, _sqlite_conn() as conn:
            conn.execute("DELETE FROM otp_codes WHERE phone = ?", (phone,))
            conn.commit()


# --- Users & Profiles ---

def get_or_create_user_by_phone(phone: str) -> dict[str, Any]:
    now = utc_now_iso()
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (phone) VALUES (%s)
                ON CONFLICT (phone) DO NOTHING
                """,
                (phone,),
            )
            cur.execute("SELECT * FROM users WHERE phone = %s", (phone,))
            row = cur.fetchone()
            conn.commit()
            return dict(row)
    with _db_lock, _sqlite_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (phone, created_at, updated_at) VALUES (?, ?, ?)",
            (phone, now, now),
        )
        row = conn.execute("SELECT * FROM users WHERE phone = ?", (phone,)).fetchone()
        conn.commit()
        return dict(row)


def get_user_by_id(user_id: int) -> dict[str, Any] | None:
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
            return dict(row) if row else None
    with _db_lock, _sqlite_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None


def update_user_profile(
    user_id: int,
    name: str,
    usn: str,
    branch: str,
    preferred_mode: str,
    min_stipend: int,
    alert_types: str = "ALL",
) -> dict[str, Any] | None:
    now = utc_now_iso()
    if alert_types not in ("ALL", "STIPEND", "STIPEND_FREE"):
        alert_types = "ALL"
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE users
                SET name = %s, usn = %s, branch = %s, preferred_mode = %s, min_stipend = %s, alert_types = %s, updated_at = NOW()
                WHERE id = %s
                RETURNING *
                """,
                (name, usn, branch, preferred_mode, min_stipend, alert_types, user_id),
            )
            row = cur.fetchone()
            conn.commit()
            return dict(row) if row else None
    with _db_lock, _sqlite_conn() as conn:
        conn.execute(
            """
            UPDATE users
            SET name = ?, usn = ?, branch = ?, preferred_mode = ?, min_stipend = ?, alert_types = ?, updated_at = ?
            WHERE id = ?
            """,
            (name, usn, branch, preferred_mode, min_stipend, alert_types, now, user_id),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        conn.commit()
        return dict(row) if row else None


# --- User Internship Actions (Saved / Applied / Skipped) ---

def set_user_action(user_id: int, internship_id: int, field: str, value: bool) -> None:
    if field not in ("saved", "applied", "skipped"):
        return
    now = utc_now_iso()
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO user_internship_actions (user_id, internship_id, {field}, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (user_id, internship_id) DO UPDATE SET
                    {field} = EXCLUDED.{field},
                    updated_at = NOW()
                """,
                (user_id, internship_id, value),
            )
            conn.commit()
    else:
        int_val = 1 if value else 0
        with _db_lock, _sqlite_conn() as conn:
            conn.execute(
                f"""
                INSERT INTO user_internship_actions (user_id, internship_id, {field}, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, internship_id) DO UPDATE SET
                    {field} = excluded.{field},
                    updated_at = excluded.updated_at
                """,
                (user_id, internship_id, int_val, now),
            )
            conn.commit()


def get_user_actions(user_id: int) -> dict[str, list[int]]:
    saved: list[int] = []
    applied: list[int] = []
    skipped: list[int] = []
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT internship_id, saved, applied, skipped FROM user_internship_actions WHERE user_id = %s",
                (user_id,),
            )
            rows = cur.fetchall()
    else:
        with _db_lock, _sqlite_conn() as conn:
            rows = conn.execute(
                "SELECT internship_id, saved, applied, skipped FROM user_internship_actions WHERE user_id = ?",
                (user_id,),
            ).fetchall()

    for r in rows:
        iid = int(r["internship_id"])
        if r["saved"]:
            saved.append(iid)
        if r["applied"]:
            applied.append(iid)
        if r["skipped"]:
            skipped.append(iid)
    return {"saved": saved, "applied": applied, "skipped": skipped}


# --- Internships Persistence ---

def upsert_internships(
    listings: list[dict[str, Any]],
    now_iso: str,
    force_seed: bool = False,
) -> list[dict[str, Any]]:
    """Idempotently upsert listings; returns newly discovered non-seed items."""
    new_items: list[dict[str, Any]] = []
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM internships")
            is_initial_seed = force_seed or (cur.fetchone()["cnt"] == 0)
            for item in listings:
                iid = item.get("id")
                if not iid:
                    continue
                cur.execute("SELECT id FROM internships WHERE id = %s", (iid,))
                exists = cur.fetchone() is not None
                cur.execute(
                    """
                    INSERT INTO internships (id, slug, first_seen_at, last_seen_at, is_initial_seed, payload)
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (id) DO UPDATE SET
                        slug = EXCLUDED.slug,
                        last_seen_at = EXCLUDED.last_seen_at,
                        payload = EXCLUDED.payload
                    """,
                    (iid, item.get("slug", ""), now_iso, now_iso, is_initial_seed, json.dumps(item)),
                )
                if not exists and not is_initial_seed:
                    new_items.append(item)
            conn.commit()
        return new_items

    with _db_lock, _sqlite_conn() as conn:
        cnt = conn.execute("SELECT COUNT(*) AS cnt FROM internships").fetchone()["cnt"]
        is_initial_seed = force_seed or (cnt == 0)
        for item in listings:
            iid = item.get("id")
            if not iid:
                continue
            exists = conn.execute("SELECT id FROM internships WHERE id = ?", (iid,)).fetchone() is not None
            conn.execute(
                """
                INSERT INTO internships (id, slug, first_seen_at, last_seen_at, is_initial_seed, payload)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    slug = excluded.slug,
                    last_seen_at = excluded.last_seen_at,
                    payload = excluded.payload
                """,
                (iid, item.get("slug", ""), now_iso, now_iso, 1 if is_initial_seed else 0, json.dumps(item)),
            )
            if not exists and not is_initial_seed:
                new_items.append(item)
        conn.commit()
    return new_items


def update_internship_detail(internship_id: int, detail_cache: dict[str, Any]) -> None:
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE internships SET detail_cache = %s::jsonb WHERE id = %s",
                (json.dumps(detail_cache), internship_id),
            )
            conn.commit()
    else:
        with _db_lock, _sqlite_conn() as conn:
            conn.execute(
                "UPDATE internships SET detail_cache = ? WHERE id = ?",
                (json.dumps(detail_cache), internship_id),
            )
            conn.commit()


def count_internships() -> int:
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM internships")
            return int(cur.fetchone()["cnt"])
    with _db_lock, _sqlite_conn() as conn:
        return int(conn.execute("SELECT COUNT(*) AS cnt FROM internships").fetchone()["cnt"])


def get_all_internship_ids() -> set[int]:
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM internships")
            return {int(r["id"]) for r in cur.fetchall()}
    with _db_lock, _sqlite_conn() as conn:
        return {int(r["id"]) for r in conn.execute("SELECT id FROM internships").fetchall()}


def get_internships(limit: int = 100) -> list[dict[str, Any]]:
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, first_seen_at, last_seen_at, is_initial_seed, payload, detail_cache FROM internships ORDER BY is_initial_seed ASC, id DESC LIMIT %s",
                (limit,),
            )
            rows = cur.fetchall()
    else:
        with _db_lock, _sqlite_conn() as conn:
            rows = conn.execute(
                "SELECT id, first_seen_at, last_seen_at, is_initial_seed, payload, detail_cache FROM internships ORDER BY is_initial_seed ASC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        item = r["payload"] if isinstance(r["payload"], dict) else json.loads(r["payload"])
        fs = r["first_seen_at"]
        ls = r["last_seen_at"]
        item["first_seen_at"] = fs.isoformat() if hasattr(fs, "isoformat") else str(fs)
        item["last_seen_at"] = ls.isoformat() if hasattr(ls, "isoformat") else str(ls)
        item["is_initial_seed"] = bool(r["is_initial_seed"])
        dc = r["detail_cache"]
        if dc:
            item["detail_cache"] = dc if isinstance(dc, dict) else json.loads(dc)
        out.append(item)
    return out


# --- Push Subscriptions ---

def save_push_subscription(endpoint: str, p256dh: str, auth: str, user_id: int | None = None) -> int:
    now = utc_now_iso()
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO push_subscriptions (endpoint, user_id, p256dh, auth)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (endpoint) DO UPDATE SET
                    user_id = COALESCE(EXCLUDED.user_id, push_subscriptions.user_id),
                    p256dh = EXCLUDED.p256dh,
                    auth = EXCLUDED.auth
                """,
                (endpoint, user_id, p256dh, auth),
            )
            cur.execute("SELECT COUNT(*) AS cnt FROM push_subscriptions")
            cnt = cur.fetchone()["cnt"]
            conn.commit()
            return int(cnt)
    with _db_lock, _sqlite_conn() as conn:
        conn.execute(
            """
            INSERT INTO push_subscriptions (endpoint, user_id, p256dh, auth, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                user_id = COALESCE(excluded.user_id, push_subscriptions.user_id),
                p256dh = excluded.p256dh,
                auth = excluded.auth
            """,
            (endpoint, user_id, p256dh, auth, now),
        )
        cnt = conn.execute("SELECT COUNT(*) AS cnt FROM push_subscriptions").fetchone()["cnt"]
        conn.commit()
        return int(cnt)


def get_all_push_subscriptions() -> list[dict[str, Any]]:
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT ps.endpoint, ps.p256dh, ps.auth, COALESCE(u.alert_types, 'ALL') AS alert_types
                FROM push_subscriptions ps
                LEFT JOIN users u ON ps.user_id = u.id
                """
            )
            rows = cur.fetchall()
    else:
        with _db_lock, _sqlite_conn() as conn:
            rows = conn.execute(
                """
                SELECT ps.endpoint, ps.p256dh, ps.auth, COALESCE(u.alert_types, 'ALL') AS alert_types
                FROM push_subscriptions ps
                LEFT JOIN users u ON ps.user_id = u.id
                """
            ).fetchall()
    return [
        {
            "endpoint": r["endpoint"],
            "keys": {"p256dh": r["p256dh"], "auth": r["auth"]},
            "alert_types": r["alert_types"] or "ALL",
        }
        for r in rows
    ]


def get_push_subscription_count() -> int:
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM push_subscriptions")
            return int(cur.fetchone()["cnt"])
    with _db_lock, _sqlite_conn() as conn:
        return int(conn.execute("SELECT COUNT(*) AS cnt FROM push_subscriptions").fetchone()["cnt"])


def delete_push_subscription(endpoint: str) -> None:
    if is_postgres():
        with _pg_conn() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM push_subscriptions WHERE endpoint = %s", (endpoint,))
            conn.commit()
    else:
        with _db_lock, _sqlite_conn() as conn:
            conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
            conn.commit()
