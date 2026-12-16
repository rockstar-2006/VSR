"""Send a real test Web Push notification to all subscribed devices in Supabase/SQLite.

Usage:
    python test_push.py
Close the PWA/browser completely on your phone or PC first, then run this script
to verify native notification-bar delivery + system notification sound.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import server
import db


def main() -> None:
    server._load_dotenv()
    db.init_schema()
    server.init_vapid()

    subs = db.get_all_push_subscriptions()
    if not subs:
        print("No push subscriptions found in database.")
        print("Open the PWA -> Settings -> Phone Notifications -> Enable first.")
        return

    print(f"Found {len(subs)} subscription(s). Sending background Web Push...")
    payload = {
        "title": "New VTU Internship: Backend Developer Intern",
        "body": "Test Company - Rs. 15,000/mo - 3 month - Remote",
        "url": "https://vtu.internyet.in/internships?internshipType=Stipend&sortBy=latest",
        "tag": "vtu-cli-test",
        "icon": "/icon-192.png",
        "badge": "/icon-192.png",
    }

    sent = 0
    for idx, sub in enumerate(subs, start=1):
        ok, reason = server.send_push_payload(sub, payload)
        status = "OK" if ok else f"FAILED ({reason})"
        print(f"  [{idx}/{len(subs)}] {status}")
        if ok:
            sent += 1

    print(f"Done! Delivered {sent}/{len(subs)} push notification(s).")


if __name__ == "__main__":
    main()
