import argparse
import json
import logging
import os
import shutil
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.config import settings
from app.database import reset_wal_cache

logger = logging.getLogger("prism_post.backup")

_REQUIRED_TABLES = ("users", "profiles", "categories", "locations", "posts", "events")
_STATUS_FILENAME = "backup_status.json"
_LOCK_FILENAME = ".backup.lock"


class BackupError(RuntimeError):
    """Base error for backup and recovery failures."""


class BackupLockedError(BackupError):
    """Raised when another backup process already holds the backup lock."""


class InsufficientDiskSpaceError(BackupError):
    """Raised when free volume space is below the safety threshold for creating a backup."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_z(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def get_backups_dir(db_path: Path | None = None, backups_dir: Path | None = None) -> Path:
    if backups_dir is not None:
        return Path(backups_dir)
    base_db = Path(db_path or settings.DB_PATH).resolve()
    return base_db.parent / "backups"


def _status_file(dest_dir: Path) -> Path:
    return dest_dir / _STATUS_FILENAME


def _read_status(dest_dir: Path) -> dict[str, Any]:
    default: dict[str, Any] = {
        "last_attempt_at": None,
        "last_success_at": None,
        "last_status": "never_run",
        "last_error": "",
        "last_backup_filename": "",
        "last_backup_size_bytes": 0,
        "consecutive_failures": 0,
    }
    p = _status_file(dest_dir)
    if not p.is_file():
        return default
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            default.update(raw)
    except Exception as exc:
        logger.warning("Could not parse backup status file %s: %s", p, exc)
    return default


def _write_status(dest_dir: Path, status: dict[str, Any]) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = _status_file(dest_dir)
    tmp = dest_dir / f".{_STATUS_FILENAME}.tmp"
    tmp.write_text(json.dumps(status, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)


@contextmanager
def _acquire_backup_lock(dest_dir: Path, stale_seconds: int = 3600) -> Iterator[None]:
    """Acquire an atomic cross-process lockfile to prevent overlapping backups."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    lock_path = dest_dir / _LOCK_FILENAME
    acquired_fd: int | None = None

    for attempt in range(2):
        try:
            acquired_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(acquired_fd, f"pid={os.getpid()} ts={_iso_z(_utc_now())}\n".encode("ascii"))
            os.close(acquired_fd)
            acquired_fd = None
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > stale_seconds and attempt == 0:
                    logger.warning("Reclaiming stale backup lockfile (%s, age=%.1fs)", lock_path, age)
                    lock_path.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                if attempt == 0:
                    continue
            raise BackupLockedError("Another backup operation is already in progress.")

    try:
        yield
    finally:
        if acquired_fd is not None:
            try:
                os.close(acquired_fd)
            except OSError:
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to remove backup lockfile %s: %s", lock_path, exc)


def verify_sqlite_file(db_file: Path, check_schema: bool = True) -> dict[str, Any]:
    """Run read-only SQLite integrity, foreign-key, and schema checks on a DB or backup file."""
    path = Path(db_file).resolve()
    if not path.is_file() or path.stat().st_size == 0:
        raise BackupError(f"SQLite file missing or empty: {path}")

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15.0)
    try:
        conn.execute("PRAGMA busy_timeout = 15000;")
        integrity_rows = [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()]
        if integrity_rows != ["ok"]:
            raise BackupError(f"Integrity check failed for {path}: {'; '.join(integrity_rows)}")

        fk_rows = conn.execute("PRAGMA foreign_key_check;").fetchall()
        if fk_rows:
            raise BackupError(f"Foreign key integrity violations found ({len(fk_rows)}) in {path}")

        if check_schema:
            existing = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            missing = [t for t in _REQUIRED_TABLES if t not in existing]
            if missing:
                raise BackupError(f"Incomplete schema in {path}; missing tables: {', '.join(missing)}")

        return {
            "path": str(path),
            "size_bytes": path.stat().st_size,
            "integrity": "ok",
            "foreign_keys": "ok",
        }
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"Corrupt or unreadable SQLite file {path}: {exc}") from exc
    finally:
        conn.close()


def _sorted_backup_files(dest_dir: Path) -> list[Path]:
    if not dest_dir.is_dir():
        return []
    return sorted(
        [p for p in dest_dir.glob("prism_post_*.db") if p.is_file()],
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )


def _cleanup_temp_and_prerestore(
    dest_dir: Path,
    db_dir: Path,
    db_stem: str,
    pre_restore_keep: int,
    orphan_age_seconds: int = 3600,
) -> None:
    now_ts = time.time()
    for tmp in dest_dir.glob(".*.tmp"):
        try:
            if tmp.is_file() and (now_ts - tmp.stat().st_mtime) >= orphan_age_seconds:
                tmp.unlink(missing_ok=True)
                logger.info("Removed orphaned temporary backup file: %s", tmp.name)
        except OSError:
            pass

    if pre_restore_keep >= 0 and db_dir.is_dir():
        snapshots = sorted(
            [p for p in db_dir.glob(f"{db_stem}.pre_restore_*.db") if p.is_file()],
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
        for old_snap in snapshots[pre_restore_keep:]:
            old_snap.unlink(missing_ok=True)
            logger.info("Pruned old pre-restore safety snapshot: %s", old_snap.name)


def _enforce_retention_and_quota(
    dest_dir: Path,
    keep: int,
    max_total_bytes: int,
    protected_path: Path | None = None,
) -> None:
    """Enforce backup count retention and storage byte quota without ever deleting the last valid backup."""
    backups = _sorted_backup_files(dest_dir)
    if len(backups) <= 1:
        return

    protected_resolved = protected_path.resolve() if protected_path else None

    # 1. Count-based retention (never drop below 1 valid backup)
    if keep >= 1 and len(backups) > keep:
        survivors: list[Path] = []
        for idx, b in enumerate(backups):
            if idx < keep or (protected_resolved and b.resolve() == protected_resolved):
                survivors.append(b)
            else:
                b.unlink(missing_ok=True)
                logger.info("Pruned backup exceeding retention count (%d): %s", keep, b.name)
        backups = _sorted_backup_files(dest_dir)

    # 2. Byte-quota enforcement from oldest to newest, always keeping >= 1 valid backup
    if max_total_bytes > 0:
        while len(backups) > 1:
            total_bytes = sum(b.stat().st_size for b in backups)
            if total_bytes <= max_total_bytes:
                break
            victim = next(
                (b for b in reversed(backups) if not (protected_resolved and b.resolve() == protected_resolved)),
                None,
            )
            if victim is None:
                break
            victim.unlink(missing_ok=True)
            logger.info("Pruned oldest backup to enforce storage quota (%d bytes): %s", max_total_bytes, victim.name)
            backups = _sorted_backup_files(dest_dir)


def _check_disk_space(src_path: Path, dest_dir: Path, min_free_bytes: int) -> None:
    wal_path = Path(f"{src_path}-wal")
    src_bytes = src_path.stat().st_size + (wal_path.stat().st_size if wal_path.is_file() else 0)
    required_free = max(min_free_bytes, src_bytes * 2)
    usage = shutil.disk_usage(dest_dir)
    if usage.free < required_free:
        raise InsufficientDiskSpaceError(
            f"Insufficient free disk space for backup: {usage.free} bytes free, require at least {required_free} bytes."
        )


def _cooldown_remaining(dest_dir: Path, cooldown_hours: float) -> tuple[bool, dict[str, Any]]:
    status = _read_status(dest_dir)
    if cooldown_hours <= 0:
        return False, status

    last_dt = _parse_iso_z(status.get("last_success_at"))
    if last_dt is None:
        backups = _sorted_backup_files(dest_dir)
        if backups:
            last_dt = datetime.fromtimestamp(backups[0].stat().st_mtime, tz=timezone.utc)

    if last_dt is not None and (_utc_now() - last_dt) < timedelta(hours=cooldown_hours):
        return True, status
    return False, status


def create_backup(
    db_path: Path | None = None,
    backups_dir: Path | None = None,
    keep: int | None = None,
    max_total_mb: int | None = None,
    min_free_mb: int | None = None,
    pre_restore_keep: int | None = None,
    enforce_cooldown: bool = False,
    cooldown_hours: float | None = None,
) -> dict[str, Any]:
    """Create a WAL-consistent online SQLite backup, verify integrity, enforce retention/quota, and track status."""
    src_path = Path(db_path or settings.DB_PATH).resolve()
    dest_dir = get_backups_dir(src_path, backups_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    keep_count = settings.BACKUP_RETENTION_COUNT if keep is None else max(1, int(keep))
    max_bytes = (settings.BACKUP_MAX_TOTAL_MB if max_total_mb is None else max(1, int(max_total_mb))) * 1024 * 1024
    min_free_bytes = (settings.BACKUP_MIN_FREE_MB if min_free_mb is None else max(1, int(min_free_mb))) * 1024 * 1024
    pr_keep = settings.PRE_RESTORE_RETENTION_COUNT if pre_restore_keep is None else max(0, int(pre_restore_keep))
    cd_hours = settings.BACKUP_COOLDOWN_HOURS if cooldown_hours is None else max(0.0, float(cooldown_hours))

    with _acquire_backup_lock(dest_dir):
        if enforce_cooldown:
            in_cooldown, cur_status = _cooldown_remaining(dest_dir, cd_hours)
            if in_cooldown:
                logger.info("Skipping scheduled backup: last verified backup is within %.1fh cooldown window", cd_hours)
                return {"skipped": True, "reason": "cooldown", "status": cur_status}

        status = _read_status(dest_dir)
        attempt_ts = _iso_z(_utc_now())
        status["last_attempt_at"] = attempt_ts

        tmp_path: Path | None = None
        try:
            if not src_path.is_file():
                raise FileNotFoundError(f"Source database does not exist: {src_path}")

            _cleanup_temp_and_prerestore(dest_dir, src_path.parent, src_path.stem, pr_keep)
            _check_disk_space(src_path, dest_dir, min_free_bytes)

            stamp = _utc_now().strftime("%Y%m%dT%H%M%SZ")
            final_name = f"prism_post_{stamp}.db"
            final_path = dest_dir / final_name
            counter = 1
            while final_path.exists():
                final_name = f"prism_post_{stamp}_{counter}.db"
                final_path = dest_dir / final_name
                counter += 1

            tmp_path = dest_dir / f".{final_name}.tmp"
            if tmp_path.exists():
                tmp_path.unlink()

            src_conn = None
            dst_conn = None
            try:
                src_conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=15.0)
                src_conn.execute("PRAGMA busy_timeout = 15000;")
                dst_conn = sqlite3.connect(str(tmp_path), timeout=15.0)
                src_conn.backup(dst_conn, pages=256)
                dst_conn.commit()
            finally:
                if dst_conn is not None:
                    dst_conn.close()
                if src_conn is not None:
                    src_conn.close()

            verification = verify_sqlite_file(tmp_path, check_schema=True)
            os.replace(tmp_path, final_path)
            tmp_path = None

            _enforce_retention_and_quota(dest_dir, keep=keep_count, max_total_bytes=max_bytes, protected_path=final_path)

            completed_ts = _iso_z(_utc_now())
            status.update(
                {
                    "last_attempt_at": attempt_ts,
                    "last_success_at": completed_ts,
                    "last_status": "ok",
                    "last_error": "",
                    "last_backup_filename": final_path.name,
                    "last_backup_size_bytes": verification["size_bytes"],
                    "consecutive_failures": 0,
                }
            )
            _write_status(dest_dir, status)
            logger.info("Verified SQLite backup created: %s (%d bytes)", final_path.name, verification["size_bytes"])
            return {
                "filename": final_path.name,
                "backup_path": str(final_path),
                "size_bytes": verification["size_bytes"],
                "integrity": verification["integrity"],
                "created_at": completed_ts,
                "skipped": False,
            }
        except Exception as exc:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            status.update(
                {
                    "last_attempt_at": attempt_ts,
                    "last_status": "error",
                    "last_error": str(exc)[:500],
                    "consecutive_failures": int(status.get("consecutive_failures") or 0) + 1,
                }
            )
            try:
                _write_status(dest_dir, status)
            except Exception as status_exc:
                logger.warning("Failed to persist backup error status: %s", status_exc)
            logger.error("SQLite backup failed for %s: %s", src_path, exc)
            raise


def run_scheduled_backup_if_due(
    db_path: Path | None = None,
    backups_dir: Path | None = None,
) -> dict[str, Any]:
    """Run an automated daily backup safely, enforcing lock and cooldown deduplication."""
    try:
        return create_backup(db_path=db_path, backups_dir=backups_dir, enforce_cooldown=True)
    except BackupLockedError as exc:
        logger.info("Scheduled backup skipped cleanly: %s", exc)
        return {"skipped": True, "reason": "locked"}
    except Exception as exc:
        return {"skipped": False, "error": str(exc)}


def list_backups(db_path: Path | None = None, backups_dir: Path | None = None) -> list[dict[str, Any]]:
    dest_dir = get_backups_dir(db_path, backups_dir).resolve()
    files = _sorted_backup_files(dest_dir)
    out: list[dict[str, Any]] = []
    for f in files:
        st = f.stat()
        out.append(
            {
                "filename": f.name,
                "size_bytes": st.st_size,
                "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
    return out


def get_backup_health(db_path: Path | None = None, backups_dir: Path | None = None) -> dict[str, Any]:
    """Return safe, non-sensitive backup health and volume disk metrics for admin monitoring."""
    src_path = Path(db_path or settings.DB_PATH).resolve()
    dest_dir = get_backups_dir(src_path, backups_dir).resolve()
    status = _read_status(dest_dir)
    backups = _sorted_backup_files(dest_dir)
    total_bytes = sum(b.stat().st_size for b in backups)

    usage_target = dest_dir if dest_dir.exists() else src_path.parent
    usage_target.mkdir(parents=True, exist_ok=True)
    disk = shutil.disk_usage(usage_target)

    last_success_dt = _parse_iso_z(status.get("last_success_at"))
    health = "never_run"
    if status.get("last_status") == "error":
        health = "error"
    elif last_success_dt is not None:
        stale_after = timedelta(hours=settings.BACKUP_INTERVAL_HOURS + 4.0)
        health = "stale" if (_utc_now() - last_success_dt) > stale_after else "ok"

    return {
        "health": health,
        "last_status": status.get("last_status", "never_run"),
        "last_attempt_at": status.get("last_attempt_at"),
        "last_success_at": status.get("last_success_at"),
        "last_error": status.get("last_error", ""),
        "consecutive_failures": int(status.get("consecutive_failures") or 0),
        "last_backup_filename": status.get("last_backup_filename", ""),
        "backups_count": len(backups),
        "backups_total_bytes": total_bytes,
        "max_total_bytes": settings.BACKUP_MAX_TOTAL_MB * 1024 * 1024,
        "retention_count": settings.BACKUP_RETENTION_COUNT,
        "disk_free_bytes": disk.free,
        "disk_total_bytes": disk.total,
        "auto_backup_enabled": settings.is_auto_backup_enabled(),
        "interval_hours": settings.BACKUP_INTERVAL_HOURS,
        "cooldown_hours": settings.BACKUP_COOLDOWN_HOURS,
    }


def restore_backup(
    backup_path: Path,
    target_db_path: Path | None = None,
    create_safety_copy: bool = True,
) -> dict[str, Any]:
    """Safely verify and restore a SQLite backup without corrupting WAL state."""
    src_backup = Path(backup_path).resolve()
    target = Path(target_db_path or settings.DB_PATH).resolve()

    # 1. Strictly verify source backup before touching target
    verify_sqlite_file(src_backup, check_schema=True)

    target.parent.mkdir(parents=True, exist_ok=True)
    safety_path: Path | None = None
    if target.is_file() and create_safety_copy:
        stamp = _utc_now().strftime("%Y%m%dT%H%M%SZ")
        safety_path = target.parent / f"{target.stem}.pre_restore_{stamp}.db"
        cur_conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=15.0)
        saf_conn = sqlite3.connect(str(safety_path), timeout=15.0)
        try:
            cur_conn.backup(saf_conn, pages=256)
            saf_conn.commit()
        finally:
            saf_conn.close()
            cur_conn.close()

    staging_path = target.parent / f".{target.name}.restore_tmp"
    if staging_path.exists():
        staging_path.unlink()

    b_conn = sqlite3.connect(f"file:{src_backup}?mode=ro", uri=True, timeout=15.0)
    st_conn = sqlite3.connect(str(staging_path), timeout=15.0)
    try:
        b_conn.backup(st_conn, pages=256)
        st_conn.execute("PRAGMA journal_mode = WAL;")
        st_conn.commit()
    except Exception:
        st_conn.close()
        b_conn.close()
        if staging_path.exists():
            staging_path.unlink()
        raise
    st_conn.close()
    b_conn.close()

    verify_sqlite_file(staging_path, check_schema=True)

    # Remove stale WAL/SHM files for previous DB before replacing main file
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{target}{suffix}")
        if sidecar.exists():
            sidecar.unlink()

    os.replace(staging_path, target)
    for suffix in ("-wal", "-shm"):
        st_sidecar = Path(f"{staging_path}{suffix}")
        if st_sidecar.exists():
            st_sidecar.unlink()

    reset_wal_cache()
    logger.info("SQLite database restored safely from %s -> %s", src_backup.name, target)
    return {
        "restored": True,
        "target_db_path": str(target),
        "safety_snapshot": str(safety_path) if safety_path else None,
        "integrity": "ok",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prism Post WAL-safe SQLite backup & recovery utility.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_create = sub.add_parser("create", help="Create and verify an online WAL-safe backup.")
    p_create.add_argument("--keep", type=int, default=settings.BACKUP_RETENTION_COUNT, help="Retention count.")
    p_create.add_argument("--respect-cooldown", action="store_true", help="Skip if recent backup exists.")

    sub.add_parser("list", help="List available backups.")
    sub.add_parser("status", help="Show persistent backup health and volume space metrics.")

    p_verify = sub.add_parser("verify", help="Verify integrity of a SQLite database or backup file.")
    p_verify.add_argument("path", help="Path to SQLite file to verify.")

    p_restore = sub.add_parser("restore", help="Verify and restore from a backup file.")
    p_restore.add_argument("backup_path", help="Path to backup .db file.")
    p_restore.add_argument("--no-safety-copy", action="store_true", help="Skip pre-restore safety snapshot.")

    args = parser.parse_args(argv)
    if args.cmd == "create":
        print(json.dumps(create_backup(keep=args.keep, enforce_cooldown=args.respect_cooldown)))
    elif args.cmd == "list":
        print(json.dumps(list_backups()))
    elif args.cmd == "status":
        print(json.dumps(get_backup_health()))
    elif args.cmd == "verify":
        print(json.dumps(verify_sqlite_file(Path(args.path))))
    elif args.cmd == "restore":
        print(json.dumps(restore_backup(Path(args.backup_path), create_safety_copy=not args.no_safety_copy)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
