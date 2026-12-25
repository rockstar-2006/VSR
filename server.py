"""VTU Stipend Radar — Production-grade Poller, DB, Auth, Web Push & PWA Server."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import struct
import threading
import time
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


def _load_dotenv() -> None:
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


_load_dotenv()

import auth
import db

try:
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid
    from pywebpush import WebPushException, webpush

    PUSH_AVAILABLE = True
except ImportError:
    PUSH_AVAILABLE = False
    WebPushException = Exception  # type: ignore[assignment,misc]

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
DATA_DIR = BASE_DIR / "data"
VAPID_FILE = DATA_DIR / "vapid.json"
VAPID_PEM_FILE = DATA_DIR / "vapid_private.pem"

PORT = int(os.environ.get("PORT", "8080"))
POLL_INTERVAL_SECONDS = max(30, int(os.environ.get("POLL_INTERVAL_SECONDS", "120")))
VAPID_CLAIMS_SUB = os.environ.get("VAPID_CLAIMS_SUB", "mailto:admin@vtu-stipend-tracker.local")

LIST_API_TEMPLATE = (
    "https://vtuapi.internyet.in/api/v2/internships"
    "?page={page}&internship_type={itype}&sort_by=latest"
)
INTERNSHIP_TYPES = ("Stipend", "Free", "Paid", "Paid & Stipend")
DETAIL_API_BASE = "https://vtuapi.internyet.in/api/v2/internships/"

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://vtu.internyet.in/",
    "Origin": "https://vtu.internyet.in",
}

_poll_meta_lock = threading.Lock()
_poll_meta: dict[str, Any] = {
    "last_poll_at": None,
    "last_error": None,
    "total_remote": 0,
    "feed_version": 1,
}
_known_ids_lock = threading.Lock()
_known_ids: set[int] = set()
_feed_cache: list[dict[str, Any]] = []

_refresh_lock = threading.Lock()
_refresh_used: dict[str, float] = {}  # user/ip -> timestamp of manual refresh
REFRESH_COOLDOWN_SECONDS = 600  # 1 manual refresh per 10 mins per user/IP

_vapid_keys: dict[str, str] | None = None
_db_backend = "sqlite"


def refresh_feed_cache() -> None:
    global _feed_cache
    items = db.get_internships(2500)
    with _poll_meta_lock:
        _feed_cache = items
        _poll_meta["feed_version"] += 1


def _write_vsr_png(icon_path: Path, size: int) -> None:
    """Write a crisp Neo-Brutalist #D7FF00 PNG with black border & bold 'V' emblem."""
    w = h = size
    border_w = max(8, size // 16)
    stroke_w = max(10, size // 11)

    # V-shape vertices normalized to [0, size]
    ax, ay = size * 0.27, size * 0.28
    bx, by = size * 0.50, size * 0.74
    cx, cy = size * 0.73, size * 0.28

    def dist_seg(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
        vx, vy = x2 - x1, y2 - y1
        wx, wy = px - x1, py - y1
        c1 = vx * wx + vy * wy
        if c1 <= 0:
            return ((px - x1) ** 2 + (py - y1) ** 2) ** 0.5
        c2 = vx * vx + vy * vy
        if c2 <= c1:
            return ((px - x2) ** 2 + (py - y2) ** 2) ** 0.5
        t = c1 / c2
        projx, projy = x1 + t * vx, y1 + t * vy
        return ((px - projx) ** 2 + (py - projy) ** 2) ** 0.5

    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            is_border = x < border_w or x >= w - border_w or y < border_w or y >= h - border_w
            is_v = dist_seg(x, y, ax, ay, bx, by) <= stroke_w or dist_seg(x, y, bx, by, cx, cy) <= stroke_w
            if is_border or is_v:
                raw.extend((17, 17, 17, 255))  # #111111
            else:
                raw.extend((215, 255, 0, 255))  # #D7FF00

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")
    icon_path.write_bytes(png)


def ensure_png_icon() -> None:
    """Create crisp 192x192 and 512x512 Neo-Brutalist VSR PNG icons for Web Push & PWA."""
    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    _write_vsr_png(PUBLIC_DIR / "icon-192.png", 192)
    _write_vsr_png(PUBLIC_DIR / "icon-512.png", 512)
def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def send_push_payload(subscription: dict[str, Any], payload: dict[str, Any]) -> tuple[bool, str]:
    if not PUSH_AVAILABLE or not _vapid_keys:
        return False, "pywebpush not installed"
    try:
        webpush(
            subscription_info=subscription,
            data=json.dumps(payload),
            vapid_private_key=str(VAPID_PEM_FILE),
            vapid_claims={"sub": VAPID_CLAIMS_SUB},
            ttl=3600,
        )
        return True, "ok"
    except WebPushException as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        print(f"[warn] WebPush failed (status={status_code}): {exc}")
        if status_code in (404, 410):
            return False, "expired"
        return False, str(exc)
    except Exception as exc:
        print(f"[warn] WebPush unexpected error: {exc}")
        return False, str(exc)


def fetch_json(url: str, timeout: int = 15) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=REQUEST_HEADERS, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def init_vapid() -> None:
    global _vapid_keys
    if not PUSH_AVAILABLE:
        print("[info] pywebpush not installed; background Web Push disabled.")
        return

    env_pub = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
    env_priv = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    if env_pub and env_priv:
        env_priv = env_priv.replace("\\n", "\n").strip()
        if "BEGIN PRIVATE KEY" in env_priv or "BEGIN EC PRIVATE KEY" in env_priv:
            # Ensure proper PEM line breaks if pasted on one line
            if "\n" not in env_priv:
                env_priv = (
                    env_priv.replace("-----BEGIN PRIVATE KEY-----", "-----BEGIN PRIVATE KEY-----\n")
                    .replace("-----BEGIN EC PRIVATE KEY-----", "-----BEGIN EC PRIVATE KEY-----\n")
                    .replace("-----END PRIVATE KEY-----", "\n-----END PRIVATE KEY-----")
                    .replace("-----END EC PRIVATE KEY-----", "\n-----END EC PRIVATE KEY-----")
                )
            _vapid_keys = {"public_key": env_pub, "private_pem": env_priv}
        else:
            # Raw base64url VAPID private key string -> convert to PEM
            v = Vapid.from_string(env_priv)
            _vapid_keys = {"public_key": env_pub, "private_pem": v.private_pem().decode("utf-8")}
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        VAPID_PEM_FILE.write_text(_vapid_keys["private_pem"], encoding="utf-8")
        return

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if VAPID_FILE.exists():
        try:
            saved = json.loads(VAPID_FILE.read_text(encoding="utf-8"))
            if saved.get("public_key") and saved.get("private_pem"):
                _vapid_keys = saved
                VAPID_PEM_FILE.write_text(_vapid_keys["private_pem"], encoding="utf-8")
                return
        except Exception as exc:
            print(f"[warn] Failed to read vapid.json, regenerating: {exc}")

    vapid = Vapid()
    vapid.generate_keys()
    raw_pub = vapid.public_key.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    public_b64 = base64.urlsafe_b64encode(raw_pub).rstrip(b"=").decode("ascii")
    private_pem = vapid.private_pem().decode("utf-8")
    _vapid_keys = {"public_key": public_b64, "private_pem": private_pem}
    VAPID_FILE.write_text(json.dumps(_vapid_keys, indent=2), encoding="utf-8")
    VAPID_PEM_FILE.write_text(private_pem, encoding="utf-8")


def broadcast_push(item: dict[str, Any]) -> None:
    if not PUSH_AVAILABLE or not _vapid_keys:
        return
    subs = db.get_all_push_subscriptions()
    if not subs:
        return

    company = (item.get("company") or {}).get("name") or "Company"
    itype = item.get("type") or ""
    stipend = item.get("stipend")
    fee = item.get("fee")
    if itype == "Paid" and fee:
        try:
            pay_str = f"Paid (Fee Rs. {int(float(fee)):,})"
        except Exception:
            pay_str = "Paid"
    elif stipend and float(str(stipend).replace(",", "") or 0) > 0:
        pay_str = f"Stipend Rs. {int(float(str(stipend).replace(',', ''))):,}/mo"
    elif itype == "Free":
        pay_str = "Free (No Stipend)"
    else:
        pay_str = itype or "Internship"

    duration = item.get("duration") or ""
    mode = item.get("work_mode") or ""
    slug = item.get("slug") or ""

    payload = {
        "title": f"New VTU Internship: {item.get('title', 'Internship')}",
        "body": " - ".join(p for p in [company, pay_str, duration, mode] if p),
        "url": f"https://vtu.internyet.in/internships/{slug}",
        "tag": f"vtu-{item.get('id')}",
        "icon": "/icon-192.png",
        "badge": "/icon-192.png",
    }

    for sub in subs:
        pref = sub.get("alert_types", "ALL")
        if pref == "STIPEND" and itype != "Stipend":
            continue
        if pref == "STIPEND_FREE" and itype not in ("Stipend", "Free"):
            continue
        ok, reason = send_push_payload(sub, payload)
        if not ok and reason == "expired":
            db.delete_push_subscription(sub["endpoint"])


def enrich_detail(slug: str) -> dict[str, Any] | None:
    safe_slug = urllib.parse.quote(slug, safe="-_")
    try:
        payload = fetch_json(f"{DETAIL_API_BASE}{safe_slug}", timeout=12)
        return payload.get("data")
    except Exception as exc:
        print(f"[warn] Detail fetch failed for {slug}: {exc}")
        return None


def backfill_all_pages() -> dict[str, Any]:
    """Fetch all pages of Stipend, Free, Paid, and Paid & Stipend into DB as existing baseline."""
    now = utc_now_iso()
    total_saved = 0
    total_remote = 0
    for kind in INTERNSHIP_TYPES:
        encoded_kind = urllib.parse.quote(kind)
        page = 1
        last_page = 1
        while page <= last_page and page <= 100:
            try:
                url = LIST_API_TEMPLATE.format(page=page, itype=encoded_kind)
                payload = fetch_json(url, timeout=15)
                listings = payload.get("data") or []
                pagination = (payload.get("meta") or {}).get("pagination") or {}
                last_page = int(pagination.get("last_page") or 1)
                if page == 1:
                    total_remote += int(pagination.get("total") or len(listings))
                if listings:
                    db.upsert_internships(listings, now, force_seed=True)
                    total_saved += len(listings)
                page += 1
                time.sleep(0.2)
            except Exception as exc:
                print(f"[warn] Backfill {kind} page {page} failed: {exc}", flush=True)
                break
    if total_remote > 0:
        with _poll_meta_lock:
            _poll_meta["total_remote"] = total_remote
    if total_saved > 0:
        with _known_ids_lock:
            _known_ids.update(db.get_all_internship_ids())
        refresh_feed_cache()
    print(f"[info] Full backfill complete: processed {total_saved} listings", flush=True)
    return {"ok": True, "processed": total_saved}


def poll_once() -> dict[str, Any]:
    now = utc_now_iso()
    try:
        unseen_listings: list[dict[str, Any]] = []
        total_remote = 0
        for kind in INTERNSHIP_TYPES:
            encoded_kind = urllib.parse.quote(kind)
            payload = fetch_json(LIST_API_TEMPLATE.format(page=1, itype=encoded_kind), timeout=15)
            listings = payload.get("data") or []
            pagination = (payload.get("meta") or {}).get("pagination") or {}
            total_remote += int(pagination.get("total") or len(listings))
            with _known_ids_lock:
                for item in listings:
                    iid = item.get("id")
                    if iid and int(iid) not in _known_ids:
                        unseen_listings.append(item)

        # Only touch DB when brand-new IDs actually appear
        all_new: list[dict[str, Any]] = []
        if unseen_listings:
            all_new = db.upsert_internships(unseen_listings, now)
            with _known_ids_lock:
                for item in unseen_listings:
                    if item.get("id"):
                        _known_ids.add(int(item["id"]))

        with _poll_meta_lock:
            _poll_meta["last_poll_at"] = now
            _poll_meta["last_error"] = None
            _poll_meta["total_remote"] = total_remote

        for new_item in all_new:
            slug = new_item.get("slug")
            iid = new_item.get("id")
            if slug and iid:
                detail = enrich_detail(slug)
                if detail:
                    db.update_internship_detail(
                        int(iid),
                        {
                            "is_closed_or_removed": detail.get("is_closed_or_removed"),
                            "skills": detail.get("skills") or [],
                            "categories": detail.get("categories") or [],
                            "apply_locations": detail.get("apply_locations") or [],
                            "checked_at": utc_now_iso(),
                        },
                    )
            broadcast_push(new_item)

        if unseen_listings:
            refresh_feed_cache()

        return {"ok": True, "new_count": len(all_new), "total_remote": total_remote}
    except Exception as exc:
        with _poll_meta_lock:
            _poll_meta["last_poll_at"] = now
            _poll_meta["last_error"] = str(exc)
        print(f"[error] Poll failed: {exc}")
        return {"ok": False, "error": str(exc)}


def poller_loop() -> None:
    while True:
        poll_once()
        time.sleep(POLL_INTERVAL_SECONDS)


def get_feed_response(client_version: int | None = None) -> dict[str, Any]:
    with _poll_meta_lock:
        meta = dict(_poll_meta)
        items = _feed_cache
    if client_version is not None and client_version == meta["feed_version"]:
        return {
            **meta,
            "unchanged": True,
            "poll_interval_seconds": POLL_INTERVAL_SECONDS,
        }
    return {
        **meta,
        "unchanged": False,
        "poll_interval_seconds": POLL_INTERVAL_SECONDS,
        "items": items,
    }


def serialize_user(u: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": u["id"],
        "phone": u["phone"],
        "name": u.get("name") or "",
        "usn": u.get("usn") or "",
        "branch": u.get("branch") or "",
        "preferred_mode": u.get("preferred_mode") or "ALL",
        "min_stipend": int(u.get("min_stipend") or 0),
        "alert_types": u.get("alert_types") or "ALL",
    }


class AppHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def get_current_user(self) -> dict[str, Any] | None:
        cookies = auth.parse_cookie_header(self.headers.get("Cookie"))
        uid = auth.verify_session_token(cookies.get(auth.SESSION_COOKIE_NAME))
        if not uid:
            return None
        return db.get_user_by_id(uid)

    def read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 65536:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def send_json(self, status: int, data: Any, extra_headers: list[tuple[str, str]] | None = None) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def serve_static(self, rel_path: str) -> None:
        clean = rel_path.split("?", 1)[0].lstrip("/")
        if not clean:
            clean = "index.html"
        target = (PUBLIC_DIR / clean).resolve()
        if not str(target).startswith(str(PUBLIC_DIR.resolve())) or not target.is_file():
            target = PUBLIC_DIR / "index.html"

        mime_type, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".webmanifest" or target.name == "manifest.json":
            mime_type = "application/manifest+json"
        if not mime_type:
            mime_type = "application/octet-stream"

        content = target.read_bytes()
        is_text = mime_type.startswith("text/") or any(k in mime_type for k in ("json", "javascript", "svg"))
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{mime_type}; charset=utf-8" if is_text else mime_type)
        self.send_header("Content-Length", str(len(content)))
        if target.name in ("sw.js", "index.html"):
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]

        if path == "/api/health":
            self.send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "db": _db_backend,
                    "redis": bool(db.get_redis()),
                    "push": PUSH_AVAILABLE,
                    "time": utc_now_iso(),
                },
            )
            return

        if path == "/api/config":
            self.send_json(
                HTTPStatus.OK,
                {
                    "turnstileSiteKey": auth.TURNSTILE_SITE_KEY,
                    "smsProvider": auth.SMS_PROVIDER,
                    "dbBackend": _db_backend,
                    "redisEnabled": bool(db.get_redis()),
                    "pushEnabled": PUSH_AVAILABLE and _vapid_keys is not None,
                },
            )
            return

        if path == "/api/auth/me":
            user = self.get_current_user()
            if not user:
                self.send_json(HTTPStatus.OK, {"authenticated": False, "user": None, "actions": None})
                return
            actions = db.get_user_actions(int(user["id"]))
            self.send_json(
                HTTPStatus.OK,
                {"authenticated": True, "user": serialize_user(user), "actions": actions},
            )
            return

        if path == "/api/push/public-key":
            sub_count = db.get_push_subscription_count()
            if not PUSH_AVAILABLE or not _vapid_keys:
                self.send_json(
                    HTTPStatus.OK,
                    {"enabled": False, "publicKey": None, "subscriberCount": sub_count},
                )
                return
            self.send_json(
                HTTPStatus.OK,
                {"enabled": True, "publicKey": _vapid_keys["public_key"], "subscriberCount": sub_count},
            )
            return

        if path == "/api/internships":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            cv_raw = (qs.get("version") or [None])[0]
            client_version = int(cv_raw) if cv_raw and cv_raw.isdigit() else None
            self.send_json(HTTPStatus.OK, get_feed_response(client_version))
            return

        if path.startswith("/api/internships/"):
            slug = path[len("/api/internships/"):].strip("/")
            if not slug:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing slug"})
                return
            detail = enrich_detail(slug)
            if detail is None:
                self.send_json(HTTPStatus.BAD_GATEWAY, {"error": "Failed to fetch live detail from InternYet"})
                return
            iid = detail.get("id")
            if iid:
                db.update_internship_detail(
                    int(iid),
                    {
                        "is_closed_or_removed": detail.get("is_closed_or_removed"),
                        "skills": detail.get("skills") or [],
                        "categories": detail.get("categories") or [],
                        "apply_locations": detail.get("apply_locations") or [],
                        "checked_at": utc_now_iso(),
                    },
                )
            self.send_json(HTTPStatus.OK, {"data": detail, "checked_at": utc_now_iso()})
            return

        self.serve_static(path)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]

        if path == "/api/auth/request-otp":
            try:
                body = self.read_json_body()
                ip = self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip()
                ok, msg, demo_otp = auth.request_otp(body.get("phone", ""), body.get("turnstileToken", ""), ip)
                resp_data: dict[str, Any] = {"ok": ok, "message": msg}
                if demo_otp:
                    resp_data["demoOtp"] = demo_otp
                self.send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, resp_data)
            except Exception as exc:
                self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
            return

        if path == "/api/auth/verify-otp":
            try:
                body = self.read_json_body()
                ok, msg, user = auth.verify_otp_and_login(body.get("phone", ""), body.get("otp", ""))
                if not ok or not user:
                    self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": msg})
                    return
                token = auth.create_session_token(int(user["id"]))
                secure_flag = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
                cookie = (
                    f"{auth.SESSION_COOKIE_NAME}={token}; Path=/; Max-Age={auth.SESSION_TTL_SECONDS}; "
                    f"HttpOnly; SameSite=Lax{secure_flag}"
                )
                actions = db.get_user_actions(int(user["id"]))
                self.send_json(
                    HTTPStatus.OK,
                    {"ok": True, "message": msg, "user": serialize_user(user), "actions": actions},
                    extra_headers=[("Set-Cookie", cookie)],
                )
            except Exception as exc:
                self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
            return

        if path == "/api/auth/logout":
            cookie = f"{auth.SESSION_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
            self.send_json(HTTPStatus.OK, {"ok": True}, extra_headers=[("Set-Cookie", cookie)])
            return

        if path == "/api/user/action":
            user = self.get_current_user()
            if not user:
                self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Sign in required"})
                return
            try:
                body = self.read_json_body()
                iid = int(body.get("internshipId"))
                field = str(body.get("field"))
                val = bool(body.get("value"))
                db.set_user_action(int(user["id"]), iid, field, val)
                self.send_json(HTTPStatus.OK, {"ok": True, "actions": db.get_user_actions(int(user["id"]))})
            except Exception as exc:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/refresh":
            user = self.get_current_user()
            ip = self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip()
            actor_key = f"u:{user['id']}" if user else f"ip:{ip}"
            now_ts = time.time()
            with _refresh_lock:
                last_ts = _refresh_used.get(actor_key, 0.0)
                if now_ts - last_ts < REFRESH_COOLDOWN_SECONDS:
                    self.send_json(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        {
                            "ok": False,
                            "error": "Manual refresh limit reached (1 per 10 mins). Auto-updates run in the background.",
                            **get_feed_response(),
                        },
                    )
                    return
                _refresh_used[actor_key] = now_ts
            result = poll_once()
            refresh_feed_cache()
            self.send_json(HTTPStatus.OK, {"refresh": result, **get_feed_response()})
            return

        if path == "/api/backfill":
            admin_secret = os.environ.get("ADMIN_SECRET", "").strip()
            provided = (self.headers.get("X-Admin-Secret") or "").strip()
            if not admin_secret or provided != admin_secret:
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Admin access required"})
                return
            threading.Thread(target=backfill_all_pages, daemon=True).start()
            self.send_json(HTTPStatus.OK, {"ok": True, "message": "Full backfill started in background"})
            return

        if path == "/api/push/subscribe":
            if not PUSH_AVAILABLE or not _vapid_keys:
                self.send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Web Push not enabled"})
                return
            try:
                body = self.read_json_body()
                sub = body.get("subscription") or body
                endpoint = sub.get("endpoint")
                keys = sub.get("keys") or {}
                if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
                    self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid push subscription"})
                    return
                user = self.get_current_user()
                uid = int(user["id"]) if user else None
                count = db.save_push_subscription(endpoint, keys["p256dh"], keys["auth"], uid)
                self.send_json(HTTPStatus.OK, {"ok": True, "subscriberCount": count})
            except Exception as exc:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/push/unsubscribe":
            try:
                body = self.read_json_body()
                if body.get("endpoint"):
                    db.delete_push_subscription(body["endpoint"])
                self.send_json(HTTPStatus.OK, {"ok": True})
            except Exception as exc:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/push/test":
            if not PUSH_AVAILABLE or not _vapid_keys:
                self.send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Web Push not enabled"})
                return
            try:
                body = self.read_json_body()
                sub = body.get("subscription")
                if not sub or not sub.get("endpoint"):
                    self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing subscription"})
                    return
                ok, reason = send_push_payload(
                    sub,
                    {
                        "title": "VTU Stipend Radar — Push Active!",
                        "body": "You will now receive background alerts even when the browser is closed.",
                        "url": "https://vtu.internyet.in/internships?internshipType=Stipend&sortBy=latest",
                        "tag": "vtu-test",
                        "icon": "/icon-192.png",
                        "badge": "/icon-192.png",
                    },
                )
                self.send_json(HTTPStatus.OK, {"ok": ok, "error": None if ok else reason})
            except Exception as exc:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self.send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_PUT(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/api/profile":
            user = self.get_current_user()
            if not user:
                self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Sign in required"})
                return
            try:
                body = self.read_json_body()
                updated = db.update_user_profile(
                    int(user["id"]),
                    str(body.get("name") or "")[:120],
                    str(body.get("usn") or "")[:40].upper(),
                    str(body.get("branch") or "")[:80],
                    str(body.get("preferred_mode") or "ALL")[:20],
                    int(body.get("min_stipend") or 0),
                    str(body.get("alert_types") or "ALL")[:40],
                )
                self.send_json(HTTPStatus.OK, {"ok": True, "user": serialize_user(updated) if updated else None})
            except Exception as exc:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        self.send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})


def _startup_sync_and_poll() -> None:
    global _db_backend
    try:
        _db_backend = db.init_schema()
        print(f"Database: {_db_backend} | Redis: {bool(db.get_redis())} | SMS: {auth.SMS_PROVIDER}", flush=True)
        existing_count = db.count_internships()
        if existing_count == 0:
            backfill_all_pages()
        else:
            with _known_ids_lock:
                _known_ids.update(db.get_all_internship_ids())
            refresh_feed_cache()
        poll_once()
        poller_loop()
    except Exception as exc:
        print(f"[error] Background worker failed: {exc}", flush=True)


def main() -> None:
    ensure_png_icon()
    init_vapid()

    # Bind HTTP port immediately so Render detects the open port right away
    server = ThreadingHTTPServer(("0.0.0.0", PORT), AppHandler)
    print(f"VTU Stipend Radar running at http://0.0.0.0:{PORT}", flush=True)
    print(f"Web Push enabled: {PUSH_AVAILABLE and _vapid_keys is not None}", flush=True)

    threading.Thread(target=_startup_sync_and_poll, daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.server_close()


if __name__ == "__main__":
    main()
