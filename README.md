# VTU Stipend Radar (Production PWA)

A Neo-Brutalist Progressive Web App (PWA) for VTU students with:
- **PostgreSQL (Supabase) + SQLite fallback** (idempotent `CREATE TABLE IF NOT EXISTS` schema)
- **Redis support** (optional `REDIS_URL` for OTP TTL & rate limiting, with DB/in-memory fallback)
- **Phone + 6-digit OTP + Cloudflare Turnstile CAPTCHA** authentication & signed `HttpOnly` sessions
- **Student Profile & Synced Saved/Applied** across devices
- **GSAP Swipeable Card Deck**, **Top Stipends Podium**, and **Background Web Push Notifications**

## Quick Start (Local)

1. Install dependencies:
   ```cmd
   cd /d D:\vtu-stipend-tracker
   pip install -r requirements.txt
   ```
2. Run the server:
   ```cmd
   python server.py
   ```
   *(Or double-click `run.bat`.)*
3. Open **`http://localhost:8080`**.
   - In Dev mode (without `SMS_PROVIDER=fast2sms` / `twilio`), clicking **Sign In → Send 6-Digit OTP** prints the OTP code directly in the server terminal!

## Connecting Supabase + Redis + Cloudflare Turnstile (Production)

See [`.env.example`](.env.example) for all environment variables:
- **`DATABASE_URL`**: Paste your Supabase PostgreSQL connection string (`postgresql://...`). Tables (`users`, `otp_codes`, `internships`, `user_internship_actions`, `push_subscriptions`) are created idempotently on startup.
- **`REDIS_URL`**: Paste an Upstash Redis URL (`rediss://...`) for fast OTP expiry & rate limiting.
- **`TURNSTILE_SITE_KEY` & `TURNSTILE_SECRET_KEY`**: Free CAPTCHA keys from Cloudflare Dashboard.
- **`SMS_PROVIDER`**: Set to `fast2sms` or `twilio` with your API key to send real SMS OTPs.
