# Prism Post — SQLite WAL Backup & Recovery Procedure

## 1. Storage Layout on Railway
Production runs SQLite in **WAL mode** (`PRAGMA journal_mode = WAL`, `PRAGMA synchronous = NORMAL`) on the Railway persistent volume mounted at `/data` (`prism-data`, `500 MB`):
- Database file: `/data/prism_post.db` (configured via `PRISM_DB_PATH`)
- WAL sidecar files: `/data/prism_post.db-wal`, `/data/prism_post.db-shm`
- Uploaded media: `/data/uploads/` (configured via `PRISM_UPLOADS_DIR`)
- Verified backups: `/data/backups/prism_post_YYYYMMDDTHHMMSSZ.db`
- Persistent backup status: `/data/backups/backup_status.json`

> [!WARNING]
> **Never back up a live WAL-mode database by running plain `cp /data/prism_post.db`.** Copying the main file alone can omit uncheckpointed WAL frames or produce a torn snapshot during writes. Always use `app.backup` (which uses SQLite's Online Backup API).

> [!CAUTION]
> **Railway Volume Snapshots Are Not Independent Off-Site Backups.**
> Railway scheduled volume backups (Daily / Weekly) are bound to the `prism-data` volume. If the volume itself is deleted or wiped, its associated Railway volume backups are also removed. Maintain periodic offline/external exports before major infrastructure changes.

---

## 2. Automated Daily Backups & Storage Protection

### In-App Automated Daily WAL-Safe Backup (`app/main.py` + `app/backup.py`)
- Controlled via environment variables (all with conservative defaults for the `500 MB` volume):
  - `PRISM_AUTO_BACKUP_ENABLED=1` (enable daily automated backup loop)
  - `PRISM_BACKUP_INTERVAL_HOURS=24`
  - `PRISM_BACKUP_COOLDOWN_HOURS=20` (prevents duplicate backups across redeployments/restarts)
  - `PRISM_BACKUP_RETENTION_COUNT=7` (keeps up to 7 newest verified `.db` backups)
  - `PRISM_BACKUP_MAX_TOTAL_MB=100` (enforces total backup storage cap while always preserving at least 1 valid backup)
  - `PRISM_BACKUP_MIN_FREE_MB=32` (preflight check also requires `>= 2 * (DB + WAL)` free bytes)
  - `PRISM_PRE_RESTORE_RETENTION_COUNT=2` (caps `.pre_restore_*.db` snapshots)
- Uses an atomic cross-process lockfile (`.backup.lock`) so concurrent requests or multiple workers cannot write overlapping backups.
- Cleans up orphaned `.*.tmp` files older than 1 hour and old `.pre_restore_*.db` snapshots.
- Never deletes the active database, uploaded media, or the final remaining valid backup to satisfy quota limits.

### Railway Native Volume Backup Schedules
- Configure Railway **Daily** and **Weekly** volume backup schedules on `prism-post-web` (`prism-data`) as a complementary storage-layer snapshot alongside the WAL-safe `.db` snapshots in `/data/backups/`.

---

## 3. Monitoring & Manual Backups

### Admin Monitoring & Manual Trigger
- `GET /api/admin/backups` (authenticated Administrator) returns the backup file list plus persistent health metrics (`health`, `last_status`, `last_attempt_at`, `last_success_at`, `last_error`, `consecutive_failures`, `backups_count`, `backups_total_bytes`, `max_total_bytes`, `disk_free_bytes`, `disk_total_bytes`).
- `POST /api/admin/backup` (authenticated Administrator) runs an immediate WAL-safe backup (`409` if locked, `507` if disk space is insufficient).
- `GET /api/health` remains backward-compatible (`200 OK` whenever web + SQLite DB are healthy) and includes a non-blocking `"backup"` field (`"ok"`, `"stale"`, `"error"`, or `"never_run"`).

### CLI Operations
```bash
python -m app.backup create --keep 7
python -m app.backup list
python -m app.backup status
python -m app.backup verify /data/backups/prism_post_20261222T060000Z.db
```

---

## 4. Recovery Procedure
1. **Pause incoming traffic / stop the web process** before replacing `/data/prism_post.db` so open connections do not hold stale WAL file handles.
2. **Verify the candidate backup file first:**
   ```bash
   python -m app.backup verify /data/backups/prism_post_<TIMESTAMP>.db
   ```
3. **Run the safe restore command:**
   ```bash
   python -m app.backup restore /data/backups/prism_post_<TIMESTAMP>.db
   ```
   This automatically verifies integrity/FKs/schema, saves a `.pre_restore_<TIMESTAMP>.db` snapshot, restores via SQLite `.backup()` into a staging file, verifies staging, clears stale `-wal`/`-shm` sidecars, and atomically replaces `PRISM_DB_PATH`.
4. **Restart the web service** and confirm `GET /api/health` returns `{"status": "ok", "app": "Prism Post", "db": "ok", ...}`.

> [!NOTE]
> **Fail-Closed Interrupted-Migration Guard (`app/database.py`):** Before executing `001`/`002` `CREATE TABLE IF NOT EXISTS` statements or Migration `005_stage2_categories_governance`, startup inspects `posts`/`posts_v5` and `story_updates`/`story_updates_v5`. If an original table is missing while a staging table exists, or if a staging table contains data or has an incompatible schema, startup intentionally **fails closed** (`RuntimeError`) without deleting staging data or marking Migration 005 complete. Preserve a copy of `/data/prism_post.db` before any manual repair, then inspect or restore from a verified backup using Section 4 above. See [STAGE2_DEPLOYMENT_AND_RECOVERY.md](STAGE2_DEPLOYMENT_AND_RECOVERY.md) for full Stage 2 code-rollback vs. DB-restore rules and `/data/uploads` handling.
