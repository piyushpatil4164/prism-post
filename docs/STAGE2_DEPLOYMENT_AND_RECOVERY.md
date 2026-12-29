# Prism Post — Stage 2 Deployment & Recovery Runbook

## 1. Scope & Architecture Separation on Railway

On Railway (`prism-post` / `production` / `prism-post-web`), **application code** and **persistent state** live in separate layers:

- **Application Code (Container Image):** Deployed from GitHub `main` (Stage 1 baseline `ff23f87`; Stage 2 release runs `uvicorn app.main:app` via `Dockerfile`). Rolling back a Railway deployment only switches the container code back to `ff23f87`.
- **Database State (`/data/prism_post.db`):** Stored on the persistent Railway volume `prism-data` mounted at `/data` (`PRISM_DB_PATH=/data/prism_post.db`) in SQLite WAL mode. On startup (`app/main.py` `lifespan`), `init_db()` runs **before** Uvicorn serves HTTP traffic or `/api/health` becomes healthy.
- **Uploaded Media (`/data/uploads/`):** Stored on `/data` separately from SQLite (`PRISM_UPLOADS_DIR=/data/uploads`).
- **Pre-Deployment Verified Backup:** `/data/backups/prism_post_20261229T073512Z.db` (plus verified offline external copy).

---

## 2. Migration 005 Behavior & Fail-Closed Guards (`005_stage2_categories_governance`)

Implemented in `app/database.py` (`_validate_migration_005_staging_state` and `_apply_migration_005`):

1. **Pre-DDL incomplete-rebuild detection (before migrations 001 and 002):** `init_db()` inspects `sqlite_master` for `posts`, `posts_v5`, `story_updates`, and `story_updates_v5` **before** running `001_initial_sqlite.sql` or `002_upgrade_sqlite.sql`. Without this pre-check, `CREATE TABLE IF NOT EXISTS` in `001`/`002` could mask a missing original table by creating an empty replacement table. `_apply_migration_005()` runs the same validation with `require_originals=True` so direct invocations cannot bypass it.
2. **Fail-closed staging-table rules:**
   - **Original table missing while staging table exists:** Startup intentionally fails closed with `RuntimeError`, preserving the staging table and its records without creating an empty replacement table or marking Migration 005 complete.
   - **Non-empty or schema-incompatible staging table:** Staging tables (`posts_v5`, `story_updates_v5`) are **never** deleted automatically if they contain rows or have an incomplete/incompatible schema, even when the original table is present. Only **empty** staging tables matching the expected v5 column set alongside intact original tables are cleaned up automatically.
   - **Manual recovery & database preservation rule:** Any interrupted rebuild detected by these guards requires manual operator intervention: **always preserve a backup copy of the existing `/data/prism_post.db` file before attempting any repair**, then inspect or restore from a verified backup (`python -m app.backup restore ...`).
3. **Single atomic upgrade transaction:** Commits any prior transaction, disables `PRAGMA foreign_keys = OFF` outside the transaction, then executes `ALTER TABLE` column checks, empty-staging cleanup, `posts` and `story_updates` rebuilds, indexes (`idx_categories_parent`, `idx_appeals_user_status`), `_ensure_category_hierarchy()`, in-transaction `PRAGMA foreign_key_check`, and `schema_migrations` marker inside **one atomic `BEGIN IMMEDIATE ... COMMIT` transaction**. On any exception, `conn.rollback()` executes (never `conn.commit()`), `PRAGMA foreign_keys = ON` is restored, and Uvicorn does not serve traffic on a broken schema.

---

## 3. Pre-Deployment Checklist

1. Confirm a verified pre-deployment SQLite backup already exists both on `/data/backups/` and externally (`python -m app.backup verify <backup_path>` returns `"integrity": "ok"` and `"foreign_keys": "ok"`).
2. Confirm Railway variables on `prism-post-web`: `PRISM_ENV=production`, `PRISM_DB_PATH=/data/prism_post.db`, `PRISM_UPLOADS_DIR=/data/uploads`, `numReplicas=1`.
3. Trigger deployment from approved `main` and monitor startup logs until deployment reaches `SUCCESS`.
4. Run read-only post-deploy checks:
   - `GET /` (`200`), `/static/vendor/leaflet/leaflet.js` (`200`), `/static/vendor/leaflet/leaflet.css` (`200`)
   - `GET /api/health` (`200`, `status="ok"`, `db="ok"`, `backup="ok"`)
   - `GET /api/categories` (5 `cat-pillar-*` roots + 8 preserved `cat-*` child categories)
   - `GET /api/posts`, `GET /api/map/posts`, `GET /api/stories`, `GET /api/auth/me`

---

## 4. Code Rollback vs. Database Restoration

| Action | What It Changes | When Safe / Unsafe |
|---|---|---|
| **Forward-Fix Hotfix** (patch or `git revert` on `main` and redeploy) | Updates code only; keeps all Stage 2 DB rows and uploads intact | **Preferred** whenever Stage 2 has already accepted new user accounts, posts, comments, or uploads. |
| **Code-Only Rollback** (redeploy `ff23f87` without touching `/data/prism_post.db`) | Switches container back to Stage 1 code while leaving Migration 005 DB state in place | **Unsafe** after Migration 005 (see incompatibilities below). |
| **Full Rollback** (maintenance freeze + pre-restore snapshot + DB restore + redeploy `ff23f87`) | Restores `/data/prism_post.db` to pre-Stage-2 state and rolls container code back to `ff23f87` | Safe only when coordinated with a traffic freeze; discards post-backup DB writes from the live DB. |

### Why Code-Only Rollback to `ff23f87` Is Unsafe After Migration 005

1. **Moderator privilege escalation regression:** `ff23f87` allowed `moderator` access on `GET /api/admin/users` and `POST /api/admin/users/{user_id}/suspend` (restricted to `admin` only in Stage 2).
2. **Category UI & follow breakage:** Migration 005 adds 5 `cat-pillar-*` categories (`is_active = 1`). `ff23f87` renders all 13 categories flat/ungrouped in UI selectors and lacks `expand_followed_category_ids()` / `expand_category_ancestors()`, so parent-pillar follows stop propagating in feeds and notifications.
3. **`false_misleading` incompatibility:** `ff23f87` rejects `false_misleading` in `VALID_VERIFICATION_STATUSES` (`400 Bad Request`) and lacks its verification badges/labels.
4. **Appeals validation regression:** `ff23f87` `appeals_route` lacks target ownership (`403`) and eligibility (`400`) checks.

---

## 5. Safe Recovery & Rollback Procedures

### Case A: Migration 005 or Startup Fails Before Serving Traffic
Because `_apply_migration_005` executes atomically inside `BEGIN IMMEDIATE` and `lifespan()` runs `init_db()` before Uvicorn accepts requests, a startup migration failure rolls back cleanly without partial schema state and keeps `/api/health` failing so Railway does not route traffic to a broken container.

1. Inspect Railway deployment/runtime logs to identify the startup error.
2. If you choose to revert to `ff23f87` without retrying Stage 2:
   - Because Migration 005 rolled back, verify `/data/prism_post.db` (`python -m app.backup verify /data/prism_post.db`) or restore `/data/backups/prism_post_20261229T073512Z.db` if needed, then redeploy `ff23f87`.

### Case B: Production Fails *After* Migration 005 and Accepting New User Activity
1. **Prefer a forward hotfix** on `main` so zero post-deployment users, posts, or uploads are lost.
2. **If full rollback to `ff23f87` is unavoidable:**
   - **Step 1 — Halt public traffic / writes (maintenance window):** Stop the web service or pause incoming traffic before touching `/data/prism_post.db`. Active Uvicorn SQLite connections writing to WAL during file replacement (`os.replace` and `-wal`/`-shm` unlink in `app/backup.py`) can fail or lose in-flight writes.
   - **Step 2 — Capture a fresh pre-restore snapshot:** Run `python -m app.backup create` (and note `restore_backup()` also creates a `.pre_restore_<TIMESTAMP>.db` copy automatically unless `--no-safety-copy` is passed). **Any users, posts, comments, or events written to SQLite after the pre-deployment backup will no longer exist in the restored DB**, so preserving this snapshot offline allows manual reconciliation later.
   - **Step 3 — Restore the pre-Stage-2 SQLite backup:**
     ```bash
     python -m app.backup verify /data/backups/prism_post_20261229T073512Z.db
     python -m app.backup restore /data/backups/prism_post_20261229T073512Z.db
     ```
   - **Step 4 — Understand `/data/uploads` separation:** `app.backup restore` replaces only `PRISM_DB_PATH` (`/data/prism_post.db` and its `-wal`/`-shm` sidecars) and leaves `/data/uploads/` untouched. Media uploaded *before* the backup stays intact and referenced; media uploaded *after* the backup remains on disk as unreferenced files unless cleaned up or re-linked using the pre-restore snapshot.
   - **Step 5 — Roll back Railway deployment to `ff23f87` and restart service.**
   - **Step 6 — Verify recovery health (read-only):**
     ```bash
     python -m app.backup verify /data/prism_post.db
     python -m app.backup status
     ```
     Then confirm:
     - `GET /api/health` returns HTTP `200` (`status: "ok"`, `db: "ok"`)
     - `GET /api/categories` returns the 8 Stage 1 categories (`cat-*`)
     - `GET /api/posts` and `GET /api/auth/me` return HTTP `200` cleanly
