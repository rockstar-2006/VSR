"""Production-grade Phone OTP, Cloudflare Turnstile CAPTCHA, and HMAC session auth."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import db

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SECRET_FILE = DATA_DIR / "session_secret.key"

TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "").strip()
TURNSTILE_SECRET_KEY = os.environ.get("TURNSTILE_SECRET_KEY", "").strip()

SMS_PROVIDER = os.environ.get("SMS_PROVIDER", "onscreen").strip().lower()
FAST2SMS_API_KEY = os.environ.get("FAST2SMS_API_KEY", "").strip()
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
TWILIO_FROM_NUMBER = os.environ.get("TWILIO_FROM_NUMBER", "").strip()

SESSION_COOKIE_NAME = "vtu_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600
OTP_TTL_SECONDS = 300
MAX_OTP_ATTEMPTS = 5

_rate_mem: dict[str, list[int]] = {}


def get_session_secret() -> bytes:
    env_sec = os.environ.get("SESSION_SECRET", "").strip()
    if env_sec:
        return env_sec.encode("utf-8")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if SECRET_FILE.exists():
        return SECRET_FILE.read_bytes().strip()
    secret = secrets.token_hex(32).encode("utf-8")
    SECRET_FILE.write_bytes(secret)
    return secret


def normalize_phone(raw: str) -> str | None:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 10 and digits[0] in "6789":
        return f"+91{digits}"
    if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
        return f"+{digits}"
    if 10 <= len(digits) <= 15 and (raw or "").strip().startswith("+"):
        return f"+{digits}"
    return None


def hash_otp(phone: str, otp: str) -> str:
    msg = f"{phone}:{otp}".encode("utf-8")
    return hmac.new(get_session_secret(), msg, hashlib.sha256).hexdigest()


def check_otp_rate_limit(phone: str, ip: str) -> bool:
    """Allow max 3 OTP requests per 10 minutes per phone/IP."""
    r = db.get_redis()
    if r:
        key = f"rl:otp:{phone}"
        cnt = r.incr(key)
        if cnt == 1:
            r.expire(key, 600)
        return cnt <= 3

    now = int(time.time())
    key = f"{phone}:{ip}"
    stamps = [t for t in _rate_mem.get(key, []) if now - t < 600]
    if len(stamps) >= 3:
        _rate_mem[key] = stamps
        return False
    stamps.append(now)
    _rate_mem[key] = stamps
    return True


def verify_turnstile(token: str, remote_ip: str = "") -> tuple[bool, str]:
    if not TURNSTILE_SECRET_KEY:
        return True, "Turnstile not configured (dev mode)"
    if not token:
        return False, "Please complete the CAPTCHA verification."
    try:
        data = urllib.parse.urlencode(
            {
                "secret": TURNSTILE_SECRET_KEY,
                "response": token,
                "remoteip": remote_ip,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data=data,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        if result.get("success"):
            return True, "ok"
        return False, "CAPTCHA verification failed. Please retry."
    except Exception as exc:
        return False, f"CAPTCHA check error: {exc}"


def send_sms_otp(phone: str, otp: str) -> tuple[bool, str]:
    """Send 6-digit OTP via configured SMS_PROVIDER or log to console in dev."""
    if SMS_PROVIDER == "fast2sms" and FAST2SMS_API_KEY:
        try:
            local_10 = phone[-10:]
            payload = json.dumps(
                {
                    "route": "otp",
                    "variables_values": otp,
                    "numbers": local_10,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                "https://www.fast2sms.com/dev/bulkV2",
                data=payload,
                headers={"authorization": FAST2SMS_API_KEY, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            if res.get("return"):
                return True, "OTP sent via SMS"
            return False, str(res.get("message") or "Fast2SMS error")
        except Exception as exc:
            return False, f"SMS delivery failed: {exc}"

    if SMS_PROVIDER == "twilio" and TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER:
        try:
            url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json"
            body = urllib.parse.urlencode(
                {
                    "To": phone,
                    "From": TWILIO_FROM_NUMBER,
                    "Body": f"Your VTU Stipend Radar OTP is {otp}. Valid for 5 minutes.",
                }
            ).encode("utf-8")
            creds = base64.b64encode(f"{TWILIO_ACCOUNT_SID}:{TWILIO_AUTH_TOKEN}".encode("utf-8")).decode("ascii")
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Authorization": f"Basic {creds}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if 200 <= resp.status < 300:
                    return True, "OTP sent via Twilio"
            return False, "Twilio delivery failed"
        except Exception as exc:
            return False, f"Twilio error: {exc}"

    # Free Dev/Console Mode
    print(f"\n[DEV OTP] Phone: {phone} -> Code: {otp} (valid 5 mins)\n")
    return True, "OTP generated (check server console in Dev mode)"


def request_otp(raw_phone: str, turnstile_token: str, remote_ip: str = "") -> tuple[bool, str, str | None]:
    phone = normalize_phone(raw_phone)
    if not phone:
        return False, "Enter a valid 10-digit Indian mobile number (or +country code).", None

    ok_cap, cap_msg = verify_turnstile(turnstile_token, remote_ip)
    if not ok_cap:
        return False, cap_msg, None

    if not check_otp_rate_limit(phone, remote_ip):
        return False, "Too many OTP requests. Please wait 10 minutes.", None

    otp = f"{secrets.randbelow(900000) + 100000}"
    code_hash = hash_otp(phone, otp)
    db.store_otp(phone, code_hash, ttl_seconds=OTP_TTL_SECONDS)

    if SMS_PROVIDER in ("onscreen", "console"):
        print(f"\n[OTP] Phone: {phone} -> Code: {otp} (valid 5 mins)\n")
        return True, "Instant verification code generated!", otp

    ok_sms, sms_msg = send_sms_otp(phone, otp)
    if not ok_sms:
        return False, sms_msg, None
    return True, sms_msg, None


def verify_otp_and_login(raw_phone: str, otp: str) -> tuple[bool, str, dict[str, Any] | None]:
    phone = normalize_phone(raw_phone)
    if not phone:
        return False, "Invalid phone number.", None

    clean_otp = re.sub(r"\D", "", otp or "")
    if len(clean_otp) != 6:
        return False, "Enter the 6-digit OTP.", None

    rec = db.get_otp_record(phone)
    if not rec:
        return False, "OTP expired or not requested. Please request a new one.", None

    if int(time.time()) > int(rec["expires_at"]):
        db.delete_otp(phone)
        return False, "OTP has expired. Please request a new one.", None

    if int(rec["attempts"]) >= MAX_OTP_ATTEMPTS:
        db.delete_otp(phone)
        return False, "Too many wrong attempts. Please request a new OTP.", None

    expected_hash = hash_otp(phone, clean_otp)
    if not hmac.compare_digest(expected_hash, rec["code_hash"]):
        db.increment_otp_attempts(phone)
        return False, "Incorrect OTP. Please try again.", None

    db.delete_otp(phone)
    user = db.get_or_create_user_by_phone(phone)
    return True, "Logged in!", user


def create_session_token(user_id: int) -> str:
    exp = int(time.time()) + SESSION_TTL_SECONDS
    payload = f"{user_id}.{exp}".encode("utf-8")
    sig = hmac.new(get_session_secret(), payload, hashlib.sha256).hexdigest()
    raw = f"{user_id}.{exp}.{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def verify_session_token(token: str | None) -> int | None:
    if not token:
        return None
    try:
        decoded = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        uid_s, exp_s, sig = decoded.split(".", 2)
        if int(time.time()) > int(exp_s):
            return None
        expected = hmac.new(get_session_secret(), f"{uid_s}.{exp_s}".encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        return int(uid_s)
    except Exception:
        return None


def parse_cookie_header(cookie_header: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not cookie_header:
        return out
    for part in cookie_header.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out
