import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import settings
from app.database import reset_wal_cache

_REQUIRED_TABLES = ("users", "profiles", "categories", "locations", "posts", "events")


def get_backups_dir(db_path: Path | None = None, backups_dir: Path | None = None) -> Path:
    if backups_dir is not None:
        return Path(backups_dir)
    base_db = Path(db_path or settings.DB_PATH).resolve()
    return base_db.parent / "backups"


def verify_sqlite_file(db_file: Path, check_schema: bool = True) -> dict[str, Any]:
    """Run read-only SQLite integrity, foreign-key, and schema checks on a DB or backup file."""
    path = Path(db_file).resolve()
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"SQLite file missing or empty: {path}")

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15.0)
    try:
        conn.execute("PRAGMA busy_timeout = 15000;")
        integrity_rows = [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()]
        if integrity_rows != ["ok"]:
            raise RuntimeError(f"Integrity check failed for {path}: {'; '.join(integrity_rows)}")

        fk_rows = conn.execute("PRAGMA foreign_key_check;").fetchall()
        if fk_rows:
            raise RuntimeError(f"Foreign key integrity violations found ({len(fk_rows)}) in {path}")

        if check_schema:
            existing = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            missing = [t for t in _REQUIRED_TABLES if t not in existing]
            if missing:
                raise RuntimeError(f"Incomplete schema in {path}; missing tables: {', '.join(missing)}")

        return {
            "path": str(path),
            "size_bytes": path.stat().st_size,
            "integrity": "ok",
            "foreign_keys": "ok",
        }
    finally:
        conn.close()


def create_backup(
    db_path: Path | None = None,
    backups_dir: Path | None = None,
    keep: int = 7,
) -> dict[str, Any]:
    """Create a WAL-consistent online SQLite backup, verify its integrity, and prune old backups."""
    src_path = Path(db_path or settings.DB_PATH).resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"Source database does not exist: {src_path}")

    dest_dir = get_backups_dir(src_path, backups_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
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
    except Exception:
        if dst_conn is not None:
            dst_conn.close()
            dst_conn = None
        if tmp_path.exists():
            tmp_path.unlink()
        raise
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    try:
        verification = verify_sqlite_file(tmp_path, check_schema=True)
        os.replace(tmp_path, final_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    if keep > 0:
        all_backups = sorted(
            [p for p in dest_dir.glob("prism_post_*.db") if p.is_file()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old_file in all_backups[keep:]:
            if old_file.resolve() != final_path.resolve():
                old_file.unlink(missing_ok=True)

    return {
        "filename": final_path.name,
        "backup_path": str(final_path),
        "size_bytes": verification["size_bytes"],
        "integrity": verification["integrity"],
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def list_backups(db_path: Path | None = None, backups_dir: Path | None = None) -> list[dict[str, Any]]:
    dest_dir = get_backups_dir(db_path, backups_dir).resolve()
    if not dest_dir.is_dir():
        return []
    files = sorted(
        [p for p in dest_dir.glob("prism_post_*.db") if p.is_file()],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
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
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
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
    p_create.add_argument("--keep", type=int, default=7, help="Retention count for prism_post_*.db backups.")

    sub.add_parser("list", help="List available backups.")

    p_verify = sub.add_parser("verify", help="Verify integrity of a SQLite database or backup file.")
    p_verify.add_argument("path", help="Path to SQLite file to verify.")

    p_restore = sub.add_parser("restore", help="Verify and restore from a backup file.")
    p_restore.add_argument("backup_path", help="Path to backup .db file.")
    p_restore.add_argument("--no-safety-copy", action="store_true", help="Skip pre-restore safety snapshot.")

    args = parser.parse_args(argv)
    if args.cmd == "create":
        print(create_backup(keep=args.keep))
    elif args.cmd == "list":
        print(list_backups())
    elif args.cmd == "verify":
        print(verify_sqlite_file(Path(args.path)))
    elif args.cmd == "restore":
        print(restore_backup(Path(args.backup_path), create_safety_copy=not args.no_safety_copy))
    return 0


if __name__ == "__main__":
    sys.exit(main())
