# Prism Post — SQLite WAL Backup & Recovery Procedure

## 1. Storage Layout on Railway
Production runs SQLite in **WAL mode** (`PRAGMA journal_mode = WAL`, `PRAGMA synchronous = NORMAL`) on the Railway persistent volume mounted at `/data`:
- Database file: `/data/prism_post.db` (configured via `PRISM_DB_PATH`)
- WAL sidecar files: `/data/prism_post.db-wal`, `/data/prism_post.db-shm`
- Uploaded media: `/data/uploads/` (configured via `PRISM_UPLOADS_DIR`)
- Verified backups: `/data/backups/prism_post_YYYYMMDDTHHMMSSZ.db`

> [!WARNING]
> **Never back up a live WAL-mode database by running plain `cp /data/prism_post.db`.** Copying the main file alone can omit uncommitted/uncheckpointed WAL frames or produce a torn snapshot during writes. Always use `app.backup` (which uses SQLite's Online Backup API).

---

## 2. Creating a Verified Online Backup

### Option A — Admin API (authenticated Administrator session)
- `POST /api/admin/backup` creates a timestamped backup under `<DB_DIR>/backups/`, runs `PRAGMA integrity_check` and `PRAGMA foreign_key_check` on the temporary snapshot, atomically promotes it only after passing, and retains the newest 7 backups.
- `GET /api/admin/backups` lists available backups with sizes and UTC timestamps.

### Option B — CLI (via Railway shell or local environment)
```bash
python -m app.backup create --keep 7
python -m app.backup list
```

### Verification Guarantees
1. Backup reads from the live DB via `?mode=ro` URI connection and copies pages via `sqlite3.Connection.backup(..., pages=256)`.
2. Snapshot is written to a hidden `.tmp` file first; if anything fails, `.tmp` is deleted cleanly.
3. Before promoting `.tmp`, `verify_sqlite_file` checks:
   - `PRAGMA integrity_check` equals `["ok"]`
   - `PRAGMA foreign_key_check` returns `0` violations
   - Core tables (`users`, `profiles`, `categories`, `locations`, `posts`, `events`) exist
4. Only after verification passes is `.tmp` atomically renamed (`os.replace`) into `prism_post_<timestamp>.db`.

---

## 3. Verifying an Existing Backup
```bash
python -m app.backup verify /data/backups/prism_post_20261222T060000Z.db
```

---

## 4. Recovery Procedure
1. **Pause incoming traffic / stop the single web worker** if restoring production so no open connections hold stale WAL file handles while replacing `/data/prism_post.db` (e.g., scale down or run during maintenance).
2. **Verify the target backup file first:**
   ```bash
   python -m app.backup verify /data/backups/prism_post_<TIMESTAMP>.db
   ```
3. **Run the safe restore command:**
   ```bash
   python -m app.backup restore /data/backups/prism_post_<TIMESTAMP>.db
   ```
   This automatically:
   - Re-verifies the backup file integrity and schema before touching production data.
   - Takes a `.pre_restore_<TIMESTAMP>.db` safety snapshot of the current database.
   - Restores into a staging file, verifies it, removes stale `-wal`/`-shm` sidecars, and atomically replaces `PRISM_DB_PATH`.
4. **Restart the web service** and confirm `GET /api/health` returns `{"status": "ok", "app": "Prism Post", "db": "ok"}`.
