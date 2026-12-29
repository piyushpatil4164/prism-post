import hashlib
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

import anyio

from app.config import settings

logger = logging.getLogger("prism_post.db")
T = TypeVar("T")

_wal_lock = threading.Lock()
_wal_initialized_paths: set[str] = set()
_BUSY_TIMEOUT_MS = 15000


def new_id() -> str:
    return str(uuid.uuid4())


def hash_password(password: str, salt: bytes | None = None) -> str:
    if salt is None:
        salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 260_000)
    return f"pbkdf2_sha256$260000${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str | None) -> bool:
    if not stored_hash:
        return False
    try:
        algo, iters_s, salt_hex, hash_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iters = int(iters_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
        return hashlib.sha256(dk).digest() == hashlib.sha256(expected).digest() and dk == expected
    except Exception:
        return False


def reset_wal_cache() -> None:
    """Clear cached WAL initialization state (useful when swapping/restoring DB files)."""
    with _wal_lock:
        _wal_initialized_paths.clear()


def _ensure_wal_mode(conn: sqlite3.Connection, resolved_path: str) -> None:
    with _wal_lock:
        if resolved_path in _wal_initialized_paths:
            return
        conn.execute("PRAGMA journal_mode = WAL;")
        _wal_initialized_paths.add(resolved_path)


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = (db_path or settings.DB_PATH).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=_BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS};")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    _ensure_wal_mode(conn, str(path))
    return conn


@contextmanager
def db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            logger.exception("Failed to rollback SQLite transaction cleanly")
        if isinstance(exc, sqlite3.Error):
            logger.warning("SQLite error during session: %s", exc)
        raise
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            logger.exception("Failed to close SQLite connection cleanly")


def run_db(
    fn: Callable[..., T],
    *args: Any,
    db_path: Path | None = None,
    retries: int = 3,
    **kwargs: Any,
) -> T:
    """Execute a synchronous DB unit-of-work with rollback & transient lock retry."""
    last_exc: sqlite3.OperationalError | None = None
    for attempt in range(max(1, retries + 1)):
        try:
            with db_session(db_path) as conn:
                return fn(conn, *args, **kwargs)
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt < retries:
                last_exc = exc
                delay = 0.04 * (attempt + 1)
                logger.warning("SQLite busy/locked on attempt %d; retrying in %.2fs", attempt + 1, delay)
                time.sleep(delay)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("run_db reached unreachable state")


async def run_db_async(
    fn: Callable[..., T],
    *args: Any,
    db_path: Path | None = None,
    retries: int = 3,
    **kwargs: Any,
) -> T:
    """Offload a synchronous DB session onto AnyIO's worker threadpool."""
    def _runner() -> T:
        return run_db(fn, *args, db_path=db_path, retries=retries, **kwargs)

    return await anyio.to_thread.run_sync(_runner)


def shutdown_db(db_path: Path | None = None) -> None:
    """Optimize query planner stats and passively checkpoint WAL on graceful shutdown."""
    path = (db_path or settings.DB_PATH).resolve()
    if not path.exists():
        return
    conn = None
    try:
        conn = get_connection(path)
        conn.execute("PRAGMA optimize;")
        conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        conn.commit()
    except sqlite3.Error as exc:
        logger.warning("Graceful DB shutdown checkpoint warning: %s", exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        reset_wal_cache()


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def init_db(db_path: Path | None = None, seed_demo: bool = True) -> None:
    settings.UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    migration_file = settings.MIGRATIONS_DIR / "001_initial_sqlite.sql"
    upgrade_file = settings.MIGRATIONS_DIR / "002_upgrade_sqlite.sql"
    sql = migration_file.read_text(encoding="utf-8")
    upgrade_sql = upgrade_file.read_text(encoding="utf-8")

    with db_session(db_path) as conn:
        _validate_migration_005_staging_state(conn, require_originals=False)
        conn.executescript(sql)
        conn.executescript(upgrade_sql)
        _apply_upgrade_migrations(conn)
        _seed_reference_data(conn)
        _ensure_admin_account(conn)
        if seed_demo:
            _seed_initial_community(conn)
            _seed_ecosystem_starters(conn)


def _ensure_category_hierarchy(conn: sqlite3.Connection) -> None:
    """Seed the five top-level parent pillars and link the eight legacy categories non-destructively."""
    pillars = [
        ("cat-pillar-news", "News", "news", "Local sports, economy, business, and public-interest journalism.", "newspaper", "#2563EB", 0, 1),
        ("cat-pillar-incidents", "Incidents", "incidents", "Public safety incidents, weather hazards, storms, and emergency alerts.", "shield-alert", "#DC2626", 0, 2),
        ("cat-pillar-events", "Events", "events", "Festivals, concerts, cultural gatherings, and local celebrations.", "sparkles", "#7C3AED", 0, 3),
        ("cat-pillar-civic-issues", "Civic Issues", "civic-issues", "Traffic, transport disruptions, utilities, roads, and public infrastructure.", "alert-circle", "#EA580C", 0, 4),
        ("cat-pillar-general", "General Updates", "general-updates", "Community happenings, neighborhood notices, and general stories.", "grid", "#6366F1", 0, 5),
    ]
    for cid, name, slug, desc, icon, color, allow_anon, order in pillars:
        conn.execute(
            """
            INSERT OR IGNORE INTO categories (id, name, slug, description, icon, color, allow_anonymous, parent_id, is_active, display_order)
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 1, ?)
            """,
            (cid, name, slug, desc, icon, color, allow_anon, order),
        )
        conn.execute(
            "UPDATE categories SET parent_id = NULL, display_order = ? WHERE id = ?",
            (order, cid),
        )

    child_parent_map = [
        ("cat-sports", "cat-pillar-news", 10),
        ("cat-business", "cat-pillar-news", 15),
        ("cat-safety", "cat-pillar-incidents", 20),
        ("cat-weather", "cat-pillar-incidents", 25),
        ("cat-events", "cat-pillar-events", 30),
        ("cat-traffic", "cat-pillar-civic-issues", 40),
        ("cat-issues", "cat-pillar-civic-issues", 45),
        ("cat-other", "cat-pillar-general", 50),
    ]
    for child_id, parent_id, order in child_parent_map:
        conn.execute(
            "UPDATE categories SET parent_id = ?, display_order = ? WHERE id = ? AND (parent_id IS NULL OR parent_id = '')",
            (parent_id, order, child_id),
        )


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def _apply_upgrade_migrations(conn: sqlite3.Connection) -> None:
    """Safely upgrade existing tables without destroying existing records."""
    already = conn.execute("SELECT 1 FROM schema_migrations WHERE version = '002_upgrade'").fetchone()

    # Add new columns to verification_records if missing
    vr_cols = _table_columns(conn, "verification_records")
    if "record_type" not in vr_cols:
        conn.execute("ALTER TABLE verification_records ADD COLUMN record_type TEXT NOT NULL DEFAULT 'evidence'")
    if "media_url" not in vr_cols:
        conn.execute("ALTER TABLE verification_records ADD COLUMN media_url TEXT NOT NULL DEFAULT ''")
    if "media_type" not in vr_cols:
        conn.execute("ALTER TABLE verification_records ADD COLUMN media_type TEXT NOT NULL DEFAULT ''")

    # Add content_hash to ai_summaries and translations if missing
    existing_tables = {
        r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    if "ai_summaries" in existing_tables:
        ai_cols = _table_columns(conn, "ai_summaries")
        if "content_hash" not in ai_cols:
            conn.execute("ALTER TABLE ai_summaries ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''")
    if "translations" in existing_tables:
        tr_cols = _table_columns(conn, "translations")
        if "content_hash" not in tr_cols:
            conn.execute("ALTER TABLE translations ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''")

    # Add new columns to user_preferences if missing
    pref_cols = _table_columns(conn, "user_preferences")
    for col, ddl in [
        ("preferred_language", "TEXT NOT NULL DEFAULT 'en'"),
        ("notify_story_updates", "INTEGER NOT NULL DEFAULT 1"),
        ("notify_civic_updates", "INTEGER NOT NULL DEFAULT 1"),
        ("notify_group_activity", "INTEGER NOT NULL DEFAULT 1"),
        ("notify_poll_activity", "INTEGER NOT NULL DEFAULT 1"),
        ("notify_events", "INTEGER NOT NULL DEFAULT 1"),
    ]:
        if col not in pref_cols:
            conn.execute(f"ALTER TABLE user_preferences ADD COLUMN {col} {ddl}")

    if not already:
        # Rebuild posts, notifications, reports, moderation_actions with expanded CHECK constraints while preserving all rows
        conn.execute("PRAGMA foreign_keys = OFF;")

        p_cols = _table_columns(conn, "posts")
        lang_expr = "language" if "language" in p_cols else "'en'"
        story_expr = "story_id" if "story_id" in p_cols else "NULL"
        conn.executescript(
            f"""
            CREATE TABLE posts_v2 (
                id TEXT PRIMARY KEY,
                author_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                caption TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                category_id TEXT NOT NULL REFERENCES categories(id),
                location_id TEXT NOT NULL REFERENCES locations(id),
                location_label TEXT NOT NULL DEFAULT '',
                is_approximate_location INTEGER NOT NULL DEFAULT 0,
                latitude REAL,
                longitude REAL,
                visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'followers', 'removed')),
                is_anonymous INTEGER NOT NULL DEFAULT 0,
                verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected')),
                is_breaking INTEGER NOT NULL DEFAULT 0,
                is_sensitive INTEGER NOT NULL DEFAULT 0,
                language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'hi', 'mr')),
                story_id TEXT REFERENCES live_stories(id) ON DELETE SET NULL,
                likes_count INTEGER NOT NULL DEFAULT 0,
                comments_count INTEGER NOT NULL DEFAULT 0,
                shares_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            );
            INSERT INTO posts_v2
            SELECT id, author_id, caption, description, category_id, location_id, location_label,
                   is_approximate_location, latitude, longitude, visibility, is_anonymous,
                   verification_status, is_breaking, is_sensitive, {lang_expr}, {story_expr},
                   likes_count, comments_count, shares_count, created_at, updated_at
            FROM posts;
            DROP TABLE posts;
            ALTER TABLE posts_v2 RENAME TO posts;
            CREATE INDEX IF NOT EXISTS idx_posts_created_at ON posts(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_posts_location ON posts(location_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_posts_category ON posts(category_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_posts_author ON posts(author_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_posts_verification ON posts(verification_status);

            CREATE TABLE notifications_v2 (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                actor_id TEXT REFERENCES users(id) ON DELETE SET NULL,
                type TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                link_url TEXT NOT NULL DEFAULT '',
                post_id TEXT REFERENCES posts(id) ON DELETE CASCADE,
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            );
            INSERT INTO notifications_v2 SELECT * FROM notifications;
            DROP TABLE notifications;
            ALTER TABLE notifications_v2 RENAME TO notifications;
            CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, is_read, created_at DESC);

            CREATE TABLE reports_v2 (
                id TEXT PRIMARY KEY,
                reporter_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                target_type TEXT NOT NULL,
                target_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'reviewing', 'resolved', 'dismissed')),
                reviewed_by TEXT REFERENCES users(id) ON DELETE SET NULL,
                review_notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            );
            INSERT INTO reports_v2 SELECT * FROM reports;
            DROP TABLE reports;
            ALTER TABLE reports_v2 RENAME TO reports;
            CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status, created_at DESC);

            CREATE TABLE moderation_actions_v2 (
                id TEXT PRIMARY KEY,
                moderator_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                target_type TEXT NOT NULL,
                target_id TEXT NOT NULL,
                action TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{{}}',
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            );
            INSERT INTO moderation_actions_v2 SELECT * FROM moderation_actions;
            DROP TABLE moderation_actions;
            ALTER TABLE moderation_actions_v2 RENAME TO moderation_actions;
            CREATE INDEX IF NOT EXISTS idx_mod_actions_created ON moderation_actions(created_at DESC);
            """
        )
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("INSERT OR IGNORE INTO schema_migrations (version) VALUES ('002_upgrade')")

    if not conn.execute("SELECT 1 FROM schema_migrations WHERE version = '003_stage0_search_events'").fetchone():
        cat_cols = _table_columns(conn, "categories")
        if "parent_id" not in cat_cols:
            conn.execute("ALTER TABLE categories ADD COLUMN parent_id TEXT REFERENCES categories(id) ON DELETE SET NULL")

        post_cols = _table_columns(conn, "posts")
        if "subcategory" not in post_cols:
            conn.execute("ALTER TABLE posts ADD COLUMN subcategory TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_subcategory ON posts(subcategory)")

        ev_cols = _table_columns(conn, "events")
        if "moderation_notes" not in ev_cols:
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.executescript(
                """
                CREATE TABLE events_v3 (
                    id TEXT PRIMARY KEY,
                    organizer_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    category_id TEXT NOT NULL REFERENCES categories(id),
                    location_id TEXT NOT NULL REFERENCES locations(id),
                    location_label TEXT NOT NULL DEFAULT '',
                    starts_at TEXT NOT NULL,
                    ends_at TEXT,
                    media_url TEXT NOT NULL DEFAULT '',
                    moderation_status TEXT NOT NULL DEFAULT 'pending' CHECK (moderation_status IN ('pending', 'approved', 'changes_requested', 'rejected', 'removed')),
                    moderation_notes TEXT NOT NULL DEFAULT '',
                    reviewed_by TEXT REFERENCES users(id) ON DELETE SET NULL,
                    reviewed_at TEXT,
                    interested_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                );
                INSERT INTO events_v3 (
                    id, organizer_id, title, description, category_id, location_id,
                    location_label, starts_at, ends_at, media_url, moderation_status,
                    moderation_notes, reviewed_by, reviewed_at, interested_count, created_at, updated_at
                )
                SELECT id, organizer_id, title, description, category_id, location_id,
                       location_label, starts_at, ends_at, media_url, moderation_status,
                       '', NULL, NULL, interested_count, created_at, created_at
                FROM events;
                DROP TABLE events;
                ALTER TABLE events_v3 RENAME TO events;
                CREATE INDEX IF NOT EXISTS idx_events_starts ON events(starts_at ASC);
                CREATE INDEX IF NOT EXISTS idx_events_mod_status ON events(moderation_status, starts_at ASC);
                """
            )
            conn.execute("PRAGMA foreign_keys = ON;")

        conn.execute("INSERT OR IGNORE INTO schema_migrations (version) VALUES ('003_stage0_search_events')")

    if not conn.execute("SELECT 1 FROM schema_migrations WHERE version = '004_stage0_db_indexes'").fetchone():
        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_posts_visibility_created ON posts(visibility, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_messages_conv_unread ON messages(conversation_id, is_read, sender_id);
            CREATE INDEX IF NOT EXISTS idx_location_follows_loc ON location_follows(location_id, user_id);
            CREATE INDEX IF NOT EXISTS idx_category_follows_cat ON category_follows(category_id, user_id);
            CREATE INDEX IF NOT EXISTS idx_reports_target ON reports(target_type, target_id);
            """
        )
        conn.execute("INSERT OR IGNORE INTO schema_migrations (version) VALUES ('004_stage0_db_indexes')")

    _apply_migration_005(conn)

    # Default platform configuration
    defaults = [
        ("ai_enabled", "1"),
        ("ai_auto_suggest_category", "1"),
        ("ai_duplicate_detection", "1"),
        ("supported_languages", "en,hi,mr"),
    ]
    for k, v in defaults:
        conn.execute("INSERT OR IGNORE INTO platform_settings (key, value) VALUES (?, ?)", (k, v))


_POSTS_V5_DDL = """
CREATE TABLE posts_v5 (
    id TEXT PRIMARY KEY,
    author_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    caption TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    category_id TEXT NOT NULL REFERENCES categories(id),
    location_id TEXT NOT NULL REFERENCES locations(id),
    location_label TEXT NOT NULL DEFAULT '',
    is_approximate_location INTEGER NOT NULL DEFAULT 0,
    latitude REAL,
    longitude REAL,
    visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'followers', 'removed')),
    is_anonymous INTEGER NOT NULL DEFAULT 0,
    verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected', 'false_misleading')),
    is_breaking INTEGER NOT NULL DEFAULT 0,
    is_sensitive INTEGER NOT NULL DEFAULT 0,
    language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'hi', 'mr')),
    story_id TEXT REFERENCES live_stories(id) ON DELETE SET NULL,
    likes_count INTEGER NOT NULL DEFAULT 0,
    comments_count INTEGER NOT NULL DEFAULT 0,
    shares_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    subcategory TEXT NOT NULL DEFAULT ''
);
""".strip()

_STORY_UPDATES_V5_DDL = """
CREATE TABLE story_updates_v5 (
    id TEXT PRIMARY KEY,
    story_id TEXT NOT NULL REFERENCES live_stories(id) ON DELETE CASCADE,
    post_id TEXT REFERENCES posts(id) ON DELETE SET NULL,
    contributor_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    update_type TEXT NOT NULL DEFAULT 'report' CHECK (update_type IN ('report', 'photo', 'video', 'traffic', 'observation', 'official')),
    headline TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    media_url TEXT NOT NULL DEFAULT '',
    media_type TEXT NOT NULL DEFAULT '',
    verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected', 'false_misleading')),
    is_removed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
""".strip()


def _strip_sql_comments(sql: str) -> str:
    """Strip SQL -- and /* */ comments while preserving string and quoted-identifier literals."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch in {"'", '"'}:
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                out.append(sql[i])
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 1
                        out.append(sql[i])
                    else:
                        i += 1
                        break
                i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _normalize_sql_expr(expr: str) -> str:
    """Normalize whitespace and non-literal SQL token case for constraint comparison."""
    out: list[str] = []
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch == "'":
            out.append(ch)
            i += 1
            while i < n:
                out.append(expr[i])
                if expr[i] == "'":
                    if i + 1 < n and expr[i + 1] == "'":
                        i += 1
                        out.append(expr[i])
                    else:
                        i += 1
                        break
                i += 1
            continue
        if ch == '"':
            i += 1
            ident: list[str] = []
            while i < n:
                if expr[i] == '"':
                    if i + 1 < n and expr[i + 1] == '"':
                        ident.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                ident.append(expr[i].upper())
                i += 1
            out.append("".join(ident))
            continue
        if ch.isspace():
            if out and out[-1] != " ":
                out.append(" ")
            i += 1
            continue
        out.append(ch.upper())
        i += 1
    collapsed = "".join(out).strip()
    # Strip spaces around punctuation outside single-quoted literals cleanly.
    res: list[str] = []
    i = 0
    m = len(collapsed)
    while i < m:
        if collapsed[i] == "'":
            res.append(collapsed[i])
            i += 1
            while i < m:
                res.append(collapsed[i])
                if collapsed[i] == "'":
                    if i + 1 < m and collapsed[i + 1] == "'":
                        i += 1
                        res.append(collapsed[i])
                    else:
                        i += 1
                        break
                i += 1
            continue
        if collapsed[i] == " " and (
            (res and res[-1] in {"(", ","})
            or (i + 1 < m and collapsed[i + 1] in {"(", ")", ","})
        ):
            i += 1
            continue
        res.append(collapsed[i])
        i += 1
    return "".join(res)


def _extract_checks_and_tail(create_sql: str) -> tuple[tuple[str, ...], str]:
    """Extract normalized CHECK (...) expressions and table-options tail from CREATE TABLE SQL."""
    clean = _strip_sql_comments(create_sql)
    checks: list[str] = []
    n = len(clean)
    i = 0
    top_open_idx = -1
    top_close_idx = -1
    depth = 0

    while i < n:
        ch = clean[i]
        if ch in {"'", '"'}:
            quote = ch
            i += 1
            while i < n:
                if clean[i] == quote:
                    if i + 1 < n and clean[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            if depth == 0 and top_open_idx == -1:
                top_open_idx = i
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth -= 1
            if depth == 0 and top_open_idx != -1 and top_close_idx == -1:
                top_close_idx = i
            i += 1
            continue
        if (
            depth == 1
            and clean[i : i + 5].upper() == "CHECK"
            and (i == 0 or not (clean[i - 1].isalnum() or clean[i - 1] == "_"))
        ):
            j = i + 5
            while j < n and clean[j].isspace():
                j += 1
            if j < n and clean[j] == "(":
                c_depth = 0
                k = j
                while k < n:
                    ck = clean[k]
                    if ck in {"'", '"'}:
                        q = ck
                        k += 1
                        while k < n:
                            if clean[k] == q:
                                if k + 1 < n and clean[k + 1] == q:
                                    k += 2
                                    continue
                                k += 1
                                break
                            k += 1
                        continue
                    if ck == "(":
                        c_depth += 1
                    elif ck == ")":
                        c_depth -= 1
                        if c_depth == 0:
                            checks.append(_normalize_sql_expr(clean[j + 1 : k]))
                            break
                    k += 1
        i += 1

    tail = _normalize_sql_expr(clean[top_close_idx + 1 :]) if top_close_idx != -1 else ""
    return tuple(sorted(checks)), tail.rstrip(";")


def _capture_table_signature(conn: sqlite3.Connection, table_name: str, create_sql: str) -> tuple:
    """Capture ordered column definitions, FKs, indexes/uniqueness, CHECKs, and table tail."""
    cols = tuple(
        (
            int(r["cid"]),
            r["name"].lower(),
            (r["type"] or "").strip().upper(),
            int(r["notnull"]),
            r["dflt_value"],
            int(r["pk"]),
        )
        for r in conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    )
    fks = tuple(
        sorted(
            (
                r["table"].lower(),
                (r["from"] or "").lower(),
                (r["to"] or "").lower(),
                (r["on_update"] or "").upper(),
                (r["on_delete"] or "").upper(),
            )
            for r in conn.execute(f'PRAGMA foreign_key_list("{table_name}")').fetchall()
        )
    )
    indexes = []
    for idx in conn.execute(f'PRAGMA index_list("{table_name}")').fetchall():
        idx_name_escaped = idx["name"].replace('"', '""')
        idx_cols = tuple(
            (ic["name"] or "").lower()
            for ic in conn.execute(f'PRAGMA index_info("{idx_name_escaped}")').fetchall()
        )
        indexes.append((int(idx["unique"]), idx["origin"], int(idx["partial"]), idx_cols))
    indexes.sort()
    checks, tail = _extract_checks_and_tail(create_sql)
    return (cols, fks, tuple(indexes), checks, tail)


def _expected_staging_signature(staging_name: str, ddl: str) -> tuple:
    """Build canonical expected staging signature in an isolated in-memory SQLite connection."""
    ref = sqlite3.connect(":memory:")
    ref.row_factory = sqlite3.Row
    try:
        ref.execute("PRAGMA foreign_keys = OFF;")
        ref.execute(ddl)
        row = ref.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (staging_name,),
        ).fetchone()
        return _capture_table_signature(ref, staging_name, row["sql"] if row else ddl)
    finally:
        ref.close()


def _inspect_staging_table_state(
    conn: sqlite3.Connection,
    orig_name: str,
    staging_name: str,
    expected_ddl: str,
    *,
    require_original: bool,
) -> bool:
    """Validate original vs. Migration 005 staging table state; return True only if safe empty cleanup is allowed."""
    orig_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (orig_name,),
    ).fetchone()
    staging_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (staging_name,),
    ).fetchone()

    if not staging_row:
        if require_original and not orig_row:
            raise RuntimeError(
                f"Incomplete database state: required table '{orig_name}' is missing. "
                "Preserve a copy of the database file and restore from a verified backup manually."
            )
        return False

    staging_sql = staging_row["sql"] or ""
    actual_sig = _capture_table_signature(conn, staging_name, staging_sql)
    expected_sig = _expected_staging_signature(staging_name, expected_ddl)
    schema_compatible = actual_sig == expected_sig
    has_rows = conn.execute(f"SELECT 1 FROM {staging_name} LIMIT 1").fetchone() is not None

    if not orig_row:
        schema_note = " with an incompatible or incomplete schema" if not schema_compatible else ""
        raise RuntimeError(
            f"Incomplete Migration 005 state detected: '{orig_name}' is missing while staging table "
            f"'{staging_name}' exists{schema_note}. Refusing to create an empty replacement table or drop "
            f"'{staging_name}'. Preserve a backup copy of the database and recover manually from a verified backup."
        )

    if not schema_compatible:
        raise RuntimeError(
            f"Incomplete Migration 005 state detected: staging table '{staging_name}' exists alongside "
            f"'{orig_name}' with an incompatible or incomplete schema. Refusing to drop or promote "
            f"'{staging_name}'. Preserve a copy of the database file and inspect or restore from a verified backup manually."
        )

    if has_rows:
        raise RuntimeError(
            f"Incomplete Migration 005 state detected: staging table '{staging_name}' contains records "
            f"alongside '{orig_name}'. Refusing to silently discard '{staging_name}'. "
            "Preserve a copy of the database file and recover manually from a verified backup."
        )

    return True


def _validate_migration_005_staging_state(
    conn: sqlite3.Connection,
    *,
    require_originals: bool = False,
) -> tuple[bool, bool]:
    """Check posts/posts_v5 and story_updates/story_updates_v5 fail-closed before DDL runs."""
    clean_posts = _inspect_staging_table_state(
        conn, "posts", "posts_v5", _POSTS_V5_DDL, require_original=require_originals
    )
    clean_stories = _inspect_staging_table_state(
        conn, "story_updates", "story_updates_v5", _STORY_UPDATES_V5_DDL, require_original=require_originals
    )
    return clean_posts, clean_stories


def _rebuild_posts_v5(conn: sqlite3.Connection) -> None:
    """Rebuild posts with the expanded Stage 2 verification_status CHECK constraint inside an active transaction."""
    conn.execute(_POSTS_V5_DDL)
    conn.execute(
        """
        INSERT INTO posts_v5 (
            id, author_id, caption, description, category_id, location_id, location_label,
            is_approximate_location, latitude, longitude, visibility, is_anonymous,
            verification_status, is_breaking, is_sensitive, language, story_id,
            likes_count, comments_count, shares_count, created_at, updated_at, subcategory
        )
        SELECT id, author_id, caption, description, category_id, location_id, location_label,
               is_approximate_location, latitude, longitude, visibility, is_anonymous,
               verification_status, is_breaking, is_sensitive, COALESCE(language, 'en'), story_id,
               likes_count, comments_count, shares_count, created_at, updated_at, COALESCE(subcategory, '')
        FROM posts;
        """
    )
    conn.execute("DROP TABLE posts;")
    conn.execute("ALTER TABLE posts_v5 RENAME TO posts;")
    for idx_sql in (
        "CREATE INDEX IF NOT EXISTS idx_posts_created_at ON posts(created_at DESC);",
        "CREATE INDEX IF NOT EXISTS idx_posts_location ON posts(location_id, created_at DESC);",
        "CREATE INDEX IF NOT EXISTS idx_posts_category ON posts(category_id, created_at DESC);",
        "CREATE INDEX IF NOT EXISTS idx_posts_author ON posts(author_id, created_at DESC);",
        "CREATE INDEX IF NOT EXISTS idx_posts_verification ON posts(verification_status);",
        "CREATE INDEX IF NOT EXISTS idx_posts_subcategory ON posts(subcategory);",
        "CREATE INDEX IF NOT EXISTS idx_posts_visibility_created ON posts(visibility, created_at DESC);",
    ):
        conn.execute(idx_sql)


def _rebuild_story_updates_v5(conn: sqlite3.Connection) -> None:
    """Rebuild story_updates with the expanded Stage 2 verification_status CHECK constraint inside an active transaction."""
    conn.execute(_STORY_UPDATES_V5_DDL)
    conn.execute(
        """
        INSERT INTO story_updates_v5 (
            id, story_id, post_id, contributor_id, update_type, headline,
            body, media_url, media_type, verification_status, is_removed, created_at
        )
        SELECT id, story_id, post_id, contributor_id, update_type, headline,
               body, media_url, media_type, verification_status, is_removed, created_at
        FROM story_updates;
        """
    )
    conn.execute("DROP TABLE story_updates;")
    conn.execute("ALTER TABLE story_updates_v5 RENAME TO story_updates;")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_story_updates_story ON story_updates(story_id, created_at ASC);")


def _apply_migration_005(conn: sqlite3.Connection) -> None:
    """Atomically apply Migration 005 (table rebuilds, indexes, category hierarchy, and version marker)."""
    clean_posts_v5, clean_story_v5 = _validate_migration_005_staging_state(conn, require_originals=True)

    if conn.execute("SELECT 1 FROM schema_migrations WHERE version = '005_stage2_categories_governance'").fetchone():
        if clean_posts_v5 or clean_story_v5:
            if clean_posts_v5:
                conn.execute("DROP TABLE IF EXISTS posts_v5;")
            if clean_story_v5:
                conn.execute("DROP TABLE IF EXISTS story_updates_v5;")
        return

    posts_ddl_row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'posts'").fetchone()
    posts_sql = (posts_ddl_row["sql"] or "") if posts_ddl_row else ""
    story_ddl_row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'story_updates'").fetchone()
    story_sql = (story_ddl_row["sql"] or "") if story_ddl_row else ""

    need_posts_rebuild = "false_misleading" not in posts_sql
    need_story_rebuild = "false_misleading" not in story_sql
    need_fk_disabled = need_posts_rebuild or need_story_rebuild

    # Commit any pending prior work before toggling PRAGMA foreign_keys (which is a no-op inside transactions).
    if conn.in_transaction:
        conn.commit()

    if need_fk_disabled:
        conn.execute("PRAGMA foreign_keys = OFF;")
        if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
            raise RuntimeError("Cannot safely disable SQLite foreign_keys for schema migration.")

    try:
        conn.execute("BEGIN IMMEDIATE;")
        cat_cols = _table_columns(conn, "categories")
        if "parent_id" not in cat_cols:
            conn.execute("ALTER TABLE categories ADD COLUMN parent_id TEXT REFERENCES categories(id) ON DELETE SET NULL;")
        post_cols = _table_columns(conn, "posts")
        if "subcategory" not in post_cols:
            conn.execute("ALTER TABLE posts ADD COLUMN subcategory TEXT NOT NULL DEFAULT '';")

        if clean_posts_v5:
            conn.execute("DROP TABLE IF EXISTS posts_v5;")
        if clean_story_v5:
            conn.execute("DROP TABLE IF EXISTS story_updates_v5;")

        if need_posts_rebuild:
            _rebuild_posts_v5(conn)
        if need_story_rebuild:
            _rebuild_story_updates_v5(conn)

        conn.execute("CREATE INDEX IF NOT EXISTS idx_categories_parent ON categories(parent_id, is_active, display_order);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_appeals_user_status ON moderation_appeals(user_id, status, created_at DESC);")
        _ensure_category_hierarchy(conn)

        fk_violations = conn.execute("PRAGMA foreign_key_check;").fetchall()
        if fk_violations:
            raise RuntimeError(f"Foreign key integrity errors during 005 migration: {[dict(r) for r in fk_violations]}")

        conn.execute("INSERT OR IGNORE INTO schema_migrations (version) VALUES ('005_stage2_categories_governance');")
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        if need_fk_disabled:
            if conn.in_transaction:
                conn.rollback()
            conn.execute("PRAGMA foreign_keys = ON;")

    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("Failed to re-enable SQLite foreign_keys after 005 migration.")

    fk_violations = conn.execute("PRAGMA foreign_key_check;").fetchall()
    if fk_violations:
        raise RuntimeError(f"Foreign key integrity errors after 005 migration: {[dict(r) for r in fk_violations]}")


def _seed_reference_data(conn: sqlite3.Connection) -> None:
    # Seed 8 official categories (preserving exact IDs, names, and anonymous permissions)
    categories = [
        ("cat-sports", "Sports", "sports", "Local sports, matches, tournaments, and community sporting events.", "trophy", "#16A34A", 0, 10),
        ("cat-business", "Business & Economy", "business-economy", "Local business updates, markets, economic developments, and commercial events.", "briefcase", "#0284C7", 0, 15),
        ("cat-safety", "Public Safety", "public-safety", "Public safety incidents, emergency information, and community safety alerts.", "shield-alert", "#DC2626", 1, 20),
        ("cat-weather", "Weather & Natural Disasters", "weather-natural-disasters", "Heavy rainfall, flooding, storms, earthquakes, and weather alerts.", "cloud-rain", "#0D9488", 0, 25),
        ("cat-events", "Events & Celebrations", "events-celebrations", "Festivals, concerts, public gatherings, cultural events, and local celebrations.", "sparkles", "#7C3AED", 0, 30),
        ("cat-traffic", "Traffic & Transport", "traffic-transport", "Accidents, traffic congestion, road closures, and public transport updates.", "traffic", "#2563EB", 1, 40),
        ("cat-issues", "Public Issues", "public-issues", "Water supply, electricity, roads, sanitation, and civic infrastructure problems.", "alert-circle", "#EA580C", 1, 45),
        ("cat-other", "Other News", "other-news", "Interesting local happenings, community stories, and general updates.", "newspaper", "#6366F1", 0, 50),
    ]
    for cid, name, slug, desc, icon, color, allow_anon, order in categories:
        conn.execute(
            """
            INSERT OR IGNORE INTO categories (id, name, slug, description, icon, color, allow_anonymous, display_order)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cid, name, slug, desc, icon, color, allow_anon, order),
        )
    _ensure_category_hierarchy(conn)

    # Seed expandable locations with Mumbai & complete Palghar district prioritized
    locations = [
        # Primary coverage: Mumbai & Palghar District (all talukas and key urban/rural hubs)
        ("loc-mumbai", "Mumbai", "mumbai", "city", None, "Mumbai", "Maharashtra", "India", 19.0760, 72.8777, 1, 1),
        ("loc-palghar-dist", "Palghar District", "palghar-district", "district", None, "Palghar", "Maharashtra", "India", 19.6967, 72.7699, 1, 2),
        ("loc-vasai", "Vasai", "vasai", "taluka", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.3919, 72.8397, 1, 3),
        ("loc-virar", "Virar", "virar", "city", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.4564, 72.7925, 1, 4),
        ("loc-nalasopara", "Nalasopara", "nalasopara", "city", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.4154, 72.8117, 1, 5),
        ("loc-palghar", "Palghar", "palghar", "taluka", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.6967, 72.7699, 1, 6),
        ("loc-boisar", "Boisar", "boisar", "town", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.8036, 72.7563, 1, 7),
        ("loc-dahanu", "Dahanu", "dahanu", "taluka", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.9903, 72.7438, 1, 8),
        ("loc-jawhar", "Jawhar", "jawhar", "taluka", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.9056, 73.2314, 1, 9),
        ("loc-wada", "Wada", "wada", "taluka", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.6556, 73.1394, 1, 10),
        ("loc-vikramgad", "Vikramgad", "vikramgad", "taluka", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.7939, 73.0956, 1, 11),
        ("loc-mokhada", "Mokhada", "mokhada", "taluka", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.9369, 73.3414, 1, 12),
        ("loc-talasari", "Talasari", "talasari", "taluka", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 20.1235, 72.9163, 1, 13),
        ("loc-safale", "Safale", "safale", "town", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.5752, 72.8178, 1, 14),
        ("loc-manor", "Manor", "manor", "town", "loc-palghar-dist", "Palghar", "Maharashtra", "India", 19.7544, 72.9125, 1, 15),
        # Expandable Mumbai localities & global cities
        ("loc-bandra", "Bandra, Mumbai", "bandra-mumbai", "area", "loc-mumbai", "Mumbai", "Maharashtra", "India", 19.0596, 72.8295, 1, 16),
        ("loc-andheri", "Andheri, Mumbai", "andheri-mumbai", "area", "loc-mumbai", "Mumbai", "Maharashtra", "India", 19.1136, 72.8697, 1, 17),
        ("loc-dadar", "Dadar, Mumbai", "dadar-mumbai", "area", "loc-mumbai", "Mumbai", "Maharashtra", "India", 19.0178, 72.8478, 1, 18),
        ("loc-thane", "Thane", "thane", "city", None, "Thane", "Maharashtra", "India", 19.2183, 72.9781, 0, 25),
        ("loc-pune", "Pune", "pune", "city", None, "Pune", "Maharashtra", "India", 18.5204, 73.8567, 0, 30),
        ("loc-delhi", "New Delhi", "new-delhi", "city", None, "New Delhi", "Delhi", "India", 28.6139, 77.2090, 0, 40),
        ("loc-bengaluru", "Bengaluru", "bengaluru", "city", None, "Bengaluru Urban", "Karnataka", "India", 12.9716, 77.5946, 0, 45),
        ("loc-london", "London", "london", "city", None, "Greater London", "England", "United Kingdom", 51.5072, -0.1276, 0, 60),
        ("loc-nyc", "New York", "new-york", "city", None, "New York", "New York", "United States", 40.7128, -74.0060, 0, 65),
        ("loc-tokyo", "Tokyo", "tokyo", "city", None, "Tokyo", "Tokyo", "Japan", 35.6762, 139.6503, 0, 70),
    ]
    for loc in locations:
        conn.execute(
            """
            INSERT OR IGNORE INTO locations
            (id, name, slug, area_type, parent_id, district, state, country, latitude, longitude, is_primary_coverage, display_order)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            loc,
        )


def _ensure_admin_account(conn: sqlite3.Connection) -> None:
    existing = conn.execute(
        "SELECT id FROM users WHERE email = ? OR username = ?",
        (settings.ADMIN_EMAIL, settings.ADMIN_USERNAME),
    ).fetchone()
    if existing:
        return

    admin_pw = os.getenv("PRISM_ADMIN_PASSWORD", settings.ADMIN_PASSWORD).strip()
    if not admin_pw:
        # Never seed a hardcoded predictable password; generate an ephemeral random password when unset.
        admin_pw = secrets.token_urlsafe(20)

    admin_id = "user-admin-001"
    conn.execute(
        """
        INSERT INTO users (id, username, email, password_hash, email_verified)
        VALUES (?, ?, ?, ?, 1)
        """,
        (admin_id, settings.ADMIN_USERNAME, settings.ADMIN_EMAIL, hash_password(admin_pw)),
    )
    conn.execute(
        """
        INSERT INTO profiles (user_id, display_name, bio, location_id, location_label, show_location, is_verified_badge)
        VALUES (?, 'Prism Post Editorial', 'Official editorial & moderation desk for Mumbai & Palghar District.', 'loc-mumbai', 'Mumbai, Maharashtra', 1, 1)
        """,
        (admin_id,),
    )
    conn.execute(
        "INSERT INTO user_roles (user_id, role, granted_by) VALUES (?, 'admin', ?)",
        (admin_id, admin_id),
    )
    conn.execute(
        "INSERT INTO user_preferences (user_id, selected_location_id) VALUES (?, 'loc-mumbai')",
        (admin_id,),
    )


def _create_generated_media_image(filename: str, title: str, subtitle: str, colors: tuple[str, str]) -> tuple[str, int, int, int]:
    """Generate a crisp local photographic-card PNG in uploads/ so seeded starter reports use real files."""
    from PIL import Image, ImageDraw

    out_path = settings.UPLOADS_DIR / filename
    width, height = 1200, 750
    if not out_path.exists():
        img = Image.new("RGB", (width, height), colors[0])
        draw = ImageDraw.Draw(img)
        # Draw smooth geometric prism band background
        for y in range(height):
            ratio = y / height
            r1, g1, b1 = int(colors[0][1:3], 16), int(colors[0][3:5], 16), int(colors[0][5:7], 16)
            r2, g2, b2 = int(colors[1][1:3], 16), int(colors[1][3:5], 16), int(colors[1][5:7], 16)
            r = int(r1 + (r2 - r1) * ratio)
            g = int(g1 + (g2 - g1) * ratio)
            b = int(b1 + (b2 - b1) * ratio)
            draw.line([(0, y), (width, y)], fill=(r, g, b))
        # Subtle geometric prism overlay shapes
        draw.polygon([(780, 0), (1200, 0), (1200, 420), (960, 260)], fill=(255, 255, 255))
        draw.polygon([(0, 560), (420, 750), (0, 750)], fill=(15, 23, 42))
        # Crisp caption card banner at bottom left
        draw.rounded_rectangle([(56, 510), (760, 690)], radius=24, fill=(15, 23, 42))
        draw.text((88, 545), "PRISM POST FIELD DISPATCH", fill=(45, 212, 191))
        draw.text((88, 585), title[:48], fill=(255, 255, 255))
        draw.text((88, 630), subtitle[:62], fill=(203, 213, 225))
        img.save(out_path, format="PNG", optimize=True)

    size = out_path.stat().st_size
    return f"/uploads/{filename}", size, width, height


def _seed_initial_community(conn: sqlite3.Connection) -> None:
    # Only seed if there are no posts yet
    count = conn.execute("SELECT COUNT(*) AS c FROM posts").fetchone()["c"]
    if count > 0:
        return

    # Create a moderator + two community reporters so the platform shows real multi-user interactions
    reporters = [
        ("user-mod-001", "palghar_desk", "mod@prismpost.org", "PrismAdmin!2026", "moderator", "Palghar News Desk", "Community verification & Palghar district coverage.", "loc-palghar", "Palghar, Maharashtra", 1),
        ("user-rep-001", "rohan_vasai", "rohan@prismpost.org", "Reporter!2026", "user", "Rohan Patil", "Citizen reporter covering Vasai-Virar transit & civic updates.", "loc-vasai", "Vasai, Palghar", 1),
        ("user-rep-002", "meera_mumbai", "meera@prismpost.org", "Reporter!2026", "user", "Meera Deshmukh", "Documenting Mumbai weather, culture, and neighborhood stories.", "loc-bandra", "Bandra, Mumbai", 0),
        ("user-rep-003", "kiran_boisar", "kiran@prismpost.org", "Reporter!2026", "user", "Kiran Sawant", "Boisar MIDC, Dahanu coast & local sports correspondent.", "loc-boisar", "Boisar, Palghar", 0),
    ]
    for uid, uname, email, pwd, role, dname, bio, loc_id, loc_label, badge in reporters:
        conn.execute(
            "INSERT OR IGNORE INTO users (id, username, email, password_hash, email_verified) VALUES (?, ?, ?, ?, 1)",
            (uid, uname, email, hash_password(pwd)),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO profiles (user_id, display_name, bio, location_id, location_label, show_location, is_verified_badge)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (uid, dname, bio, loc_id, loc_label, badge),
        )
        conn.execute(
            "INSERT OR IGNORE INTO user_roles (user_id, role, granted_by) VALUES (?, ?, 'user-admin-001')",
            (uid, role),
        )
        conn.execute(
            "INSERT OR IGNORE INTO user_preferences (user_id, selected_location_id) VALUES (?, ?)",
            (uid, loc_id),
        )

    starter_posts = [
        {
            "id": "post-seed-001",
            "author_id": "user-rep-001",
            "caption": "Slow-moving traffic near Vasai Phata highway junction due to morning road repair",
            "description": "Commuters heading toward NH-48 from Vasai East are experiencing 20-minute delays near Vasai Phata. Traffic wardens are directing vehicles onto the service lane. #Vasai #TrafficUpdate #NH48",
            "category_id": "cat-traffic",
            "location_id": "loc-vasai",
            "location_label": "Vasai Phata, Vasai",
            "verification_status": "verified",
            "is_breaking": 0,
            "is_anonymous": 0,
            "img": ("seed_vasai_traffic.png", "Vasai Phata Highway Update", "Vasai East -> NH-48 Junction", ("#1D4ED8", "#0D9488")),
            "tags": ["vasai", "trafficupdate", "nh48"],
            "created_at": "2026-12-08T05:10:00Z",
        },
        {
            "id": "post-seed-002",
            "author_id": "user-rep-002",
            "caption": "Coastal breeze and early morning tide watch along Bandra Bandstand",
            "description": "High tide advisory posted along the promenade ahead of evening swell. Municipal lifeguards are stationed near the rocky stretch. #Mumbai #Bandra #WeatherWatch",
            "category_id": "cat-weather",
            "location_id": "loc-bandra",
            "location_label": "Bandra Bandstand, Mumbai",
            "verification_status": "verified",
            "is_breaking": 1,
            "is_anonymous": 0,
            "img": ("seed_bandra_coast.png", "Bandra Bandstand High Tide", "Mumbai Coastal Advisory", ("#2563EB", "#7C3AED")),
            "tags": ["mumbai", "bandra", "weatherwatch"],
            "created_at": "2026-12-08T06:00:00Z",
        },
        {
            "id": "post-seed-003",
            "author_id": "user-rep-003",
            "caption": "Streetlight outage reported along Boisar Tarapur Industrial Road stretch",
            "description": "Several poles between the railway crossing and MIDC Gate 2 have been unlit for two nights, creating low visibility for night-shift workers. #Boisar #PublicIssues #Palghar",
            "category_id": "cat-issues",
            "location_id": "loc-boisar",
            "location_label": "Tarapur Road, Boisar",
            "verification_status": "community_submitted",
            "is_breaking": 0,
            "is_anonymous": 1,
            "img": ("seed_boisar_issue.png", "Boisar Streetlight Report", "Tarapur Road Civic Update", ("#4F46E5", "#0F766E")),
            "tags": ["boisar", "publicissues", "palghar"],
            "created_at": "2026-12-08T06:35:00Z",
        },
        {
            "id": "post-seed-004",
            "author_id": "user-mod-001",
            "caption": "Dahanu Chikoo & Tribal Craft Community Fair draws visitors from across Palghar",
            "description": "Local growers, Warli artists, and cooperative stalls are showcasing regional produce and crafts near Dahanu Beach Road this weekend. #Dahanu #Palghar #Events",
            "category_id": "cat-events",
            "location_id": "loc-dahanu",
            "location_label": "Beach Road, Dahanu",
            "verification_status": "verified",
            "is_breaking": 0,
            "is_anonymous": 0,
            "img": ("seed_dahanu_fair.png", "Dahanu Community Fair", "Warli Art & Local Growers", ("#7C3AED", "#0D9488")),
            "tags": ["dahanu", "palghar", "events"],
            "created_at": "2026-12-08T07:15:00Z",
        },
        {
            "id": "post-seed-005",
            "author_id": "user-rep-003",
            "caption": "Inter-taluka football tournament quarterfinals kick off in Palghar ground",
            "description": "Youth teams from Virar, Jawhar, Wada, and Palghar are competing under bright morning skies. #Palghar #Sports #Jawhar #Virar",
            "category_id": "cat-sports",
            "location_id": "loc-palghar",
            "location_label": "Palghar District Ground, Palghar",
            "verification_status": "community_submitted",
            "is_breaking": 0,
            "is_anonymous": 0,
            "img": ("seed_palghar_sports.png", "Palghar Football Quarterfinals", "Virar vs Jawhar Matchday", ("#0284C7", "#16A34A")),
            "tags": ["palghar", "sports", "jawhar", "virar"],
            "created_at": "2026-12-08T07:45:00Z",
        },
    ]

    for p in starter_posts:
        conn.execute(
            """
            INSERT INTO posts (
                id, author_id, caption, description, category_id, location_id,
                location_label, visibility, is_anonymous, verification_status, is_breaking, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'public', ?, ?, ?, ?, ?)
            """,
            (
                p["id"], p["author_id"], p["caption"], p["description"],
                p["category_id"], p["location_id"], p["location_label"],
                p["is_anonymous"], p["verification_status"], p["is_breaking"],
                p["created_at"], p["created_at"],
            ),
        )
        fname, img_title, img_sub, cols = p["img"]
        url, size, w, h = _create_generated_media_image(fname, img_title, img_sub, cols)
        conn.execute(
            """
            INSERT INTO post_media (id, post_id, media_type, file_path, url, thumbnail_url, mime_type, file_size, width, height, sort_order)
            VALUES (?, ?, 'image', ?, ?, ?, 'image/png', ?, ?, ?, 0)
            """,
            (new_id(), p["id"], f"uploads/{fname}", url, url, size, w, h),
        )
        for tag in p["tags"]:
            conn.execute("INSERT OR IGNORE INTO hashtags (id, tag) VALUES (?, ?)", (new_id(), tag.lower()))
            hrow = conn.execute("SELECT id FROM hashtags WHERE tag = ?", (tag.lower(),)).fetchone()
            conn.execute("INSERT OR IGNORE INTO post_hashtags (post_id, hashtag_id) VALUES (?, ?)", (p["id"], hrow["id"]))

    # Real starter likes & comments matching exact table counts
    starter_likes = [
        ("user-mod-001", "post-seed-001"),
        ("user-rep-002", "post-seed-001"),
        ("user-rep-001", "post-seed-002"),
        ("user-rep-003", "post-seed-002"),
        ("user-mod-001", "post-seed-004"),
    ]
    for uid, pid in starter_likes:
        conn.execute("INSERT OR IGNORE INTO likes (user_id, post_id) VALUES (?, ?)", (uid, pid))

    conn.execute(
        """
        INSERT OR IGNORE INTO comments (id, post_id, author_id, body, created_at)
        VALUES ('cmt-seed-001', 'post-seed-001', 'user-rep-002', 'Thanks for the heads up, taking the western bypass route.', '2026-12-08T05:25:00Z')
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO comments (id, post_id, author_id, parent_comment_id, body, created_at)
        VALUES ('cmt-seed-002', 'post-seed-001', 'user-rep-001', 'cmt-seed-001', 'Good call, traffic is clearing slightly near the bridge now.', '2026-12-08T05:32:00Z')
        """
    )

    # Sync exact counts from actual rows
    conn.execute(
        """
        UPDATE posts
        SET likes_count = (SELECT COUNT(*) FROM likes WHERE likes.post_id = posts.id),
            comments_count = (SELECT COUNT(*) FROM comments WHERE comments.post_id = posts.id AND comments.is_deleted = 0)
        """
    )
    # Seed a verification record for post-seed-001
    conn.execute(
        """
        INSERT OR IGNORE INTO verification_records (id, post_id, submitted_by, evidence_text, status, reviewed_by, reviewer_notes)
        VALUES ('verif-seed-001', 'post-seed-001', 'user-rep-001', 'Corroborated by two commuters and local traffic advisory at Vasai Phata.', 'accepted', 'user-mod-001', 'Confirmed with Palghar highway traffic update.')
        """
    )


def _seed_ecosystem_starters(conn: sqlite3.Connection) -> None:
    """Seed initial groups, developing story, civic issue, poll, and event only if empty."""
    # Ensure starter accounts exist if running on an already-populated DB
    admin_row = conn.execute("SELECT id FROM users ORDER BY created_at ASC LIMIT 1").fetchone()
    if not admin_row:
        return
    fallback_uid = admin_row["id"]
    rep1 = conn.execute("SELECT id FROM users WHERE id = 'user-rep-001'").fetchone()
    rep2 = conn.execute("SELECT id FROM users WHERE id = 'user-rep-002'").fetchone()
    mod1 = conn.execute("SELECT id FROM users WHERE id = 'user-mod-001'").fetchone()
    u_rep1 = rep1["id"] if rep1 else fallback_uid
    u_rep2 = rep2["id"] if rep2 else fallback_uid
    u_mod1 = mod1["id"] if mod1 else fallback_uid

    if conn.execute("SELECT COUNT(*) AS c FROM community_groups").fetchone()["c"] == 0:
        groups = [
            ("grp-mumbai", "Mumbai Community", "mumbai-community", "Hyperlocal citizen updates, transit alerts, and neighborhood stories across Mumbai.", "public", "loc-mumbai", None, u_rep2),
            ("grp-palghar", "Palghar Community", "palghar-community", "District-wide community forum covering Palghar, Dahanu, Jawhar, Wada, Vikramgad, Mokhada & Talasari.", "public", "loc-palghar-dist", None, u_mod1),
            ("grp-vasai-virar", "Vasai-Virar Updates", "vasai-virar-updates", "Western railway commuter alerts, civic notices, and local events in Vasai, Virar & Nalasopara.", "public", "loc-vasai", "cat-traffic", u_rep1),
            ("grp-boisar", "Boisar Residents", "boisar-residents", "Neighborhood discussions, industrial corridor updates, and civic tracking for Boisar & Tarapur.", "public", "loc-boisar", "cat-issues", fallback_uid),
            ("grp-sports", "Local Sports Community", "local-sports-community", "Local cricket, football, kabaddi tournaments and athletic meets across Mumbai & Palghar.", "public", "loc-palghar", "cat-sports", fallback_uid),
            ("grp-events", "Events & Celebrations", "events-and-celebrations", "Cultural festivals, fairs, concerts, and community gatherings around you.", "public", "loc-dahanu", "cat-events", u_mod1),
        ]
        for gid, name, slug, desc, priv, loc_id, cat_id, creator in groups:
            conn.execute(
                """
                INSERT OR IGNORE INTO community_groups (id, name, slug, description, privacy, location_id, category_id, created_by, members_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (gid, name, slug, desc, priv, loc_id, cat_id, creator),
            )
            conn.execute(
                "INSERT OR IGNORE INTO group_members (group_id, user_id, role, status) VALUES (?, ?, 'admin', 'active')",
                (gid, creator),
            )

    if conn.execute("SELECT COUNT(*) AS c FROM live_stories").fetchone()["c"] == 0:
        conn.execute(
            """
            INSERT INTO live_stories (id, title, summary, category_id, location_id, created_by, status, is_breaking, updates_count)
            VALUES ('story-seed-001', 'NH-48 & Vasai-Virar Morning Transit Corridor Watch',
                    'Ongoing commuter and roadwork updates along the Vasai Phata to Virar highway stretch.',
                    'cat-traffic', 'loc-vasai', ?, 'developing', 0, 2)
            """,
            (u_rep1,),
        )
        conn.execute(
            """
            INSERT INTO story_updates (id, story_id, post_id, contributor_id, update_type, headline, body, verification_status, created_at)
            VALUES ('su-seed-001', 'story-seed-001', 'post-seed-001', ?, 'report',
                    'Initial lane restriction near Vasai Phata',
                    'Commuters report 20-minute delays moving toward NH-48 due to morning asphalt repair.',
                    'verified', '2026-12-08T05:10:00Z')
            """,
            (u_rep1,),
        )
        conn.execute(
            """
            INSERT INTO story_updates (id, story_id, contributor_id, update_type, headline, body, verification_status, created_at)
            VALUES ('su-seed-002', 'story-seed-001', ?, 'traffic',
                    'Service road diversion active for heavy vehicles',
                    'Traffic wardens opened an extra diversion lane near the flyover approach.',
                    'community_submitted', '2026-12-08T06:20:00Z')
            """,
            (u_mod1,),
        )

    if conn.execute("SELECT COUNT(*) AS c FROM civic_issues").fetchone()["c"] == 0:
        conn.execute(
            """
            INSERT INTO civic_issues (id, reporter_id, title, description, issue_type, location_id, location_label, status, support_count)
            VALUES ('civic-seed-001', ?, 'Streetlight outage along Boisar Tarapur Industrial Road',
                    'Multiple streetlamp poles between the railway crossing and MIDC Gate 2 remain unlit at night.',
                    'streetlights', 'loc-boisar', 'Tarapur Road, Boisar', 'community_supported', 1)
            """,
            (u_rep1,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO civic_issue_support (issue_id, user_id) VALUES ('civic-seed-001', ?)",
            (u_rep2,),
        )

    if conn.execute("SELECT COUNT(*) AS c FROM polls").fetchone()["c"] == 0:
        conn.execute(
            """
            INSERT INTO polls (id, creator_id, question, description, location_id, expires_at, total_votes)
            VALUES ('poll-seed-001', ?, 'How is morning bus & auto connectivity near Vasai-Virar stations this week?',
                    'Community pulse check — poll responses reflect member opinions, not official transit metrics.',
                    'loc-vasai', '2027-01-15T23:59:59Z', 1)
            """,
            (u_rep1,),
        )
        conn.execute("INSERT INTO poll_options (id, poll_id, label, votes_count, sort_order) VALUES ('popt-1', 'poll-seed-001', 'Smooth and on time', 0, 1)")
        conn.execute("INSERT INTO poll_options (id, poll_id, label, votes_count, sort_order) VALUES ('popt-2', 'poll-seed-001', 'Moderate delays (10-20 mins)', 1, 2)")
        conn.execute("INSERT INTO poll_options (id, poll_id, label, votes_count, sort_order) VALUES ('popt-3', 'poll-seed-001', 'Severe congestion / shortage', 0, 3)")
        conn.execute("INSERT OR IGNORE INTO poll_votes (poll_id, user_id, option_id) VALUES ('poll-seed-001', ?, 'popt-2')", (u_rep2,))

    if conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"] == 0:
        conn.execute(
            """
            INSERT INTO events (id, organizer_id, title, description, category_id, location_id, location_label, starts_at, moderation_status, interested_count)
            VALUES ('evt-seed-001', ?, 'Dahanu Coastal Growers & Warli Craft Showcase',
                    'Weekend community gathering featuring local orchard farmers, Warli art demonstrations, and cultural music.',
                    'cat-events', 'loc-dahanu', 'Dahanu Beach Road', '2026-12-22T10:00:00Z', 'approved', 1)
            """,
            (u_mod1,),
        )
        conn.execute("INSERT OR IGNORE INTO event_participants (event_id, user_id, status) VALUES ('evt-seed-001', ?, 'interested')", (u_rep2,))

