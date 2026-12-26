# Prism Post — *The World Through Your Lens.*

**See It. Share It. Shape It.**

Prism Post is a full-stack, community-driven social news and citizen journalism platform combining Instagram-style visual storytelling with newsroom verification standards, privacy-first location discovery, and role-based moderation.

Initial primary coverage prioritizes **Mumbai and the entire Palghar District, Maharashtra, India** (Mumbai, Vasai, Virar, Nalasopara, Palghar, Boisar, Dahanu, Jawhar, Wada, Vikramgad, Mokhada, Talasari, Safale, Manor), while remaining architected for global expansion.

---

## Tech Stack

- **Backend:** Python, Starlette (ASGI), Uvicorn, `itsdangerous` signed session cookies + server-side token revocation, PBKDF2-SHA256 password hashing, Pillow image validation & EXIF privacy stripping, HTTP Range video streaming.
- **Database:** SQLite (WAL mode + strict foreign keys) for instant zero-config local execution, plus full PostgreSQL / Supabase production migration with Row-Level Security policies (`migrations/001_initial_postgres.sql`).
- **Frontend:** Responsive SPA (`static/index.html`, `static/css/styles.css`, modular ES modules under `static/js/`) with Light & Dark themes, geometric **PP** Prism SVG branding, desktop sidebar + right rail, and mobile bottom navigation.

---

## Quick Start (Local Development)

1. **Install dependencies** (if not already installed):
   ```bash
   pip install -r requirements.txt
   ```

2. **Configure environment** (optional for local dev):
   Copy `.env.example` to `.env` and customize `PRISM_SECRET_KEY`, admin credentials, Google OAuth, or SMTP settings.

3. **Run the server**:
   ```bash
   python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```
   Open `http://127.0.0.1:8000` in your browser.

4. **Default Bootstrap Accounts** (local dev):
   - **Administrator:** `admin@prismpost.org` / `PrismAdmin!2026` (override via `PRISM_ADMIN_EMAIL` & `PRISM_ADMIN_PASSWORD`)
   - **Moderator:** `mod@prismpost.org` / `PrismAdmin!2026`

---

## Running Automated Tests

```bash
python -m unittest discover -s tests -v
```

---

## Third-Party Setup (Google OAuth, SMTP, AI & Translation)

- **Google OAuth 2.0:** Create an OAuth Web Client in Google Cloud Console, set authorized redirect URI to `<PRISM_BASE_URL>/api/auth/google/callback`, and populate `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env`.
- **Transactional Email (Google Apps Script `MailApp` or SMTP):** For ₹0 hosting without outbound SMTP ports, deploy [`docs/google_apps_script/Code.gs`](docs/google_apps_script/Code.gs) as a Google Apps Script Web App (`Execute as: Me`, `Who has access: Anyone`) with Script Property `PRISM_EMAIL_SECRET`, then set `EMAIL_PROVIDER=apps_script`, `APPS_SCRIPT_EMAIL_URL`, and `APPS_SCRIPT_EMAIL_SECRET`. Alternatively, populate `EMAIL_PROVIDER=smtp` with `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, and `SMTP_FROM`. When unconfigured, email verification and password reset flows expose local preview tokens only when `PRISM_ALLOW_DEV_TOKENS=1` on localhost.
- **AI Summaries, Context Q&A & Multilingual Translation (EN / HI / MR):** Configure `PRISM_AI_PROVIDER` (`auto` | `groq` | `openai` | `local`), `PRISM_AI_MODEL` (`llama-3.1-8b-instant`), `PRISM_OPENAI_MODEL` (`gpt-4o-mini`), `GROQ_API_KEY`, and `OPENAI_API_KEY`, plus translation settings `TRANSLATE_PROVIDER` (`auto` | `translate_api` | `groq` | `openai` | `llm` | `local`), `TRANSLATE_API_URL`, and optional `TRANSLATE_API_KEY`. In production, set `PRISM_ENV=production`. When credentials are unset or Admin `ai_enabled` is turned off, Prism Post runs deterministic local extractive summaries, duplicate-keyword detection, and phrase-preview translation without external requests.

---

## Database Migrations

- **SQLite (automatic on startup):** `app/database.py` runs `migrations/001_initial_sqlite.sql` and `migrations/002_upgrade_sqlite.sql` idempotently while preserving all existing tables and rows.
- **PostgreSQL / Supabase:** Apply `migrations/001_initial_postgres.sql` followed by `migrations/002_upgrade_postgres.sql`.

---

## Production Deployment

- **Docker:** `docker build -t prism-post . && docker run -p 8000:8000 --env-file .env prism-post`
- **PostgreSQL / Supabase:** Apply `migrations/001_initial_postgres.sql` to provision all tables, indexes, and RLS policies.
