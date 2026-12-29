import json
import re

import anyio
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.backup import BackupLockedError, InsufficientDiskSpaceError, create_backup, get_backup_health, list_backups
from app.database import db_session, new_id, rows_to_dicts, run_db_async
from app.security import require_role, utc_now_iso
from app.utils import VALID_VERIFICATION_STATUSES, create_notification, enrich_posts, recompute_reputation


def _verification_label(status: str) -> str:
    if status == "community_submitted":
        return "Pending Verification"
    if status == "false_misleading":
        return "False / Misleading"
    return status.replace("_", " ").title()


def _log_mod_action(conn, moderator_id: str, target_type: str, target_id: str, action: str, reason: str = "", meta: dict | None = None):
    conn.execute(
        """
        INSERT INTO moderation_actions (id, moderator_id, target_type, target_id, action, reason, metadata_json)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (new_id(), moderator_id, target_type, target_id, action, reason, json.dumps(meta or {})),
    )


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return s or new_id()[:8]


async def admin_overview(request: Request):
    with db_session() as conn:
        require_role(conn, request, {"moderator", "admin"})
        stats = {
            "total_users": conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"],
            "total_posts": conn.execute("SELECT COUNT(*) AS c FROM posts WHERE visibility <> 'removed'").fetchone()["c"],
            "total_media": conn.execute("SELECT COUNT(*) AS c FROM post_media").fetchone()["c"],
            "total_comments": conn.execute("SELECT COUNT(*) AS c FROM comments WHERE is_deleted = 0").fetchone()["c"],
            "pending_reports": conn.execute("SELECT COUNT(*) AS c FROM reports WHERE status IN ('pending','reviewing')").fetchone()["c"],
            "under_review_posts": conn.execute("SELECT COUNT(*) AS c FROM posts WHERE verification_status = 'under_review' AND visibility <> 'removed'").fetchone()["c"],
            "verified_posts": conn.execute("SELECT COUNT(*) AS c FROM posts WHERE verification_status = 'verified' AND visibility <> 'removed'").fetchone()["c"],
            "anonymous_posts": conn.execute("SELECT COUNT(*) AS c FROM posts WHERE is_anonymous = 1 AND visibility <> 'removed'").fetchone()["c"],
            "developing_stories": conn.execute("SELECT COUNT(*) AS c FROM live_stories WHERE is_removed = 0 AND status = 'developing'").fetchone()["c"],
            "open_civic_issues": conn.execute("SELECT COUNT(*) AS c FROM civic_issues WHERE is_removed = 0 AND status <> 'resolved'").fetchone()["c"],
            "total_groups": conn.execute("SELECT COUNT(*) AS c FROM community_groups WHERE is_removed = 0").fetchone()["c"],
            "total_polls": conn.execute("SELECT COUNT(*) AS c FROM polls WHERE is_removed = 0").fetchone()["c"],
            "total_events": conn.execute("SELECT COUNT(*) AS c FROM events WHERE moderation_status <> 'removed'").fetchone()["c"],
            "pending_events": conn.execute("SELECT COUNT(*) AS c FROM events WHERE moderation_status IN ('pending', 'changes_requested')").fetchone()["c"],
            "pending_evidence": conn.execute("SELECT COUNT(*) AS c FROM verification_records WHERE status = 'pending'").fetchone()["c"],
            "pending_appeals": conn.execute("SELECT COUNT(*) AS c FROM moderation_appeals WHERE status = 'pending'").fetchone()["c"],
        }
        bk = get_backup_health()
        stats["backups_count"] = bk["backups_count"]
        stats["backup_health"] = bk["health"]
        top_locations = rows_to_dicts(
            conn.execute(
                """
                SELECT l.name, l.district, COUNT(p.id) AS posts_count
                FROM locations l
                LEFT JOIN posts p ON p.location_id = l.id AND p.visibility <> 'removed'
                GROUP BY l.id
                ORDER BY posts_count DESC
                LIMIT 6
                """
            ).fetchall()
        )
        top_categories = rows_to_dicts(
            conn.execute(
                """
                SELECT c.name, COUNT(p.id) AS posts_count
                FROM categories c
                LEFT JOIN posts p ON p.category_id = c.id AND p.visibility <> 'removed'
                GROUP BY c.id
                ORDER BY posts_count DESC
                LIMIT 6
                """
            ).fetchall()
        )
        recent_actions = rows_to_dicts(
            conn.execute(
                """
                SELECT ma.*, u.username AS moderator_username
                FROM moderation_actions ma
                JOIN users u ON u.id = ma.moderator_id
                ORDER BY ma.created_at DESC
                LIMIT 25
                """
            ).fetchall()
        )
        return JSONResponse({
            "stats": stats,
            "analytics": {"top_locations": top_locations, "top_categories": top_categories},
            "recent_actions": recent_actions,
        })


async def admin_list_users(request: Request):
    with db_session() as conn:
        require_role(conn, request, {"moderator", "admin"})
        rows = conn.execute(
            """
            SELECT u.id, u.username, u.email, u.email_verified, u.is_suspended, u.is_banned, u.created_at,
                   p.display_name, p.location_label, p.is_verified_badge,
                   COALESCE(r.role, 'user') AS role,
                   (SELECT COUNT(*) FROM posts ps WHERE ps.author_id = u.id) AS posts_count,
                   (SELECT COUNT(*) FROM reports rp WHERE rp.target_type = 'user' AND rp.target_id = u.id) AS reports_count
            FROM users u
            JOIN profiles p ON p.user_id = u.id
            LEFT JOIN user_roles r ON r.user_id = u.id
            ORDER BY u.created_at DESC
            """
        ).fetchall()
        return JSONResponse({"users": rows_to_dicts(rows)})


async def admin_user_suspend(request: Request):
    target_id = request.path_params["user_id"]
    body = await request.json()
    suspend = bool(body.get("suspended", True))
    reason = str(body.get("reason", "")).strip()
    with db_session() as conn:
        actor = require_role(conn, request, {"admin", "moderator"})
        if target_id == actor["id"]:
            raise HTTPException(status_code=400, detail="Cannot suspend yourself.")
        conn.execute("UPDATE users SET is_suspended = ?, updated_at = ? WHERE id = ?", (int(suspend), utc_now_iso(), target_id))
        _log_mod_action(conn, actor["id"], "user", target_id, "suspend" if suspend else "unsuspend", reason)
        return JSONResponse({"user_id": target_id, "is_suspended": suspend})


async def admin_user_ban(request: Request):
    target_id = request.path_params["user_id"]
    body = await request.json()
    ban = bool(body.get("banned", True))
    reason = str(body.get("reason", "")).strip()
    with db_session() as conn:
        actor = require_role(conn, request, {"admin"})
        if target_id == actor["id"]:
            raise HTTPException(status_code=400, detail="Cannot ban yourself.")
        conn.execute("UPDATE users SET is_banned = ?, updated_at = ? WHERE id = ?", (int(ban), utc_now_iso(), target_id))
        _log_mod_action(conn, actor["id"], "user", target_id, "ban" if ban else "unban", reason)
        return JSONResponse({"user_id": target_id, "is_banned": ban})


async def admin_user_badge(request: Request):
    target_id = request.path_params["user_id"]
    body = await request.json()
    badge = bool(body.get("verified_badge", True))
    with db_session() as conn:
        actor = require_role(conn, request, {"admin"})
        conn.execute("UPDATE profiles SET is_verified_badge = ?, updated_at = ? WHERE user_id = ?", (int(badge), utc_now_iso(), target_id))
        _log_mod_action(conn, actor["id"], "user", target_id, "grant_badge" if badge else "revoke_badge")
        return JSONResponse({"user_id": target_id, "is_verified_badge": badge})


async def admin_user_role(request: Request):
    target_id = request.path_params["user_id"]
    body = await request.json()
    role = str(body.get("role", "user"))
    if role not in {"user", "moderator", "admin"}:
        raise HTTPException(status_code=400, detail="Role must be user, moderator, or admin.")
    with db_session() as conn:
        actor = require_role(conn, request, {"admin"})
        if target_id == actor["id"] and role != "admin":
            raise HTTPException(status_code=400, detail="Cannot demote yourself.")
        conn.execute(
            """
            INSERT INTO user_roles (user_id, role, granted_by, granted_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET role = excluded.role, granted_by = excluded.granted_by, granted_at = excluded.granted_at
            """,
            (target_id, role, actor["id"], utc_now_iso()),
        )
        _log_mod_action(conn, actor["id"], "user", target_id, "change_role", meta={"role": role})
        return JSONResponse({"user_id": target_id, "role": role})


async def admin_list_posts(request: Request):
    status_filter = request.query_params.get("status", "").strip()
    anon_only = request.query_params.get("anonymous") == "1"
    with db_session() as conn:
        actor = require_role(conn, request, {"moderator", "admin"})
        where = ["1=1"]
        params = []
        if status_filter in VALID_VERIFICATION_STATUSES:
            where.append("ps.verification_status = ?")
            params.append(status_filter)
        if anon_only:
            where.append("ps.is_anonymous = 1")
        rows = conn.execute(
            f"""
            SELECT ps.*, u.username AS author_username, pr.display_name AS author_display_name,
                   pr.avatar_url AS author_avatar_url, pr.is_verified_badge AS author_verified_badge,
                   c.name AS category_name, c.slug AS category_slug, c.color AS category_color,
                   l.name AS location_name, l.slug AS location_slug, l.district AS location_district,
                   l.state AS location_state, l.country AS location_country
            FROM posts ps
            JOIN users u ON u.id = ps.author_id
            JOIN profiles pr ON pr.user_id = u.id
            JOIN categories c ON c.id = ps.category_id
            JOIN locations l ON l.id = ps.location_id
            WHERE {' AND '.join(where)}
            ORDER BY ps.created_at DESC
            LIMIT 80
            """,
            params,
        ).fetchall()
        # Authorized mods/admins see real attribution on anonymous submissions for abuse investigation
        posts = enrich_posts(conn, rows, actor, include_real_author_for_mod=True)
        return JSONResponse({"posts": posts})


async def admin_verify_post(request: Request):
    post_id = request.path_params["post_id"]
    body = await request.json()
    status = str(body.get("verification_status", "")).strip()
    notes = str(body.get("notes", "")).strip()[:1000]
    if status not in VALID_VERIFICATION_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid verification status.")

    with db_session() as conn:
        actor = require_role(conn, request, {"moderator", "admin"})
        post = conn.execute("SELECT id, author_id, caption FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not post:
            raise HTTPException(status_code=404, detail="Post not found.")

        conn.execute(
            "UPDATE posts SET verification_status = ?, updated_at = ? WHERE id = ?",
            (status, utc_now_iso(), post_id),
        )
        conn.execute(
            """
            UPDATE verification_records
            SET status = ?, reviewed_by = ?, reviewer_notes = ?, updated_at = ?
            WHERE post_id = ? AND status = 'pending'
            """,
            ("accepted" if status in {"verified", "corrected"} else "rejected", actor["id"], notes, utc_now_iso(), post_id),
        )
        recompute_reputation(conn, post["author_id"])
        _log_mod_action(conn, actor["id"], "post", post_id, f"verification:{status}", notes)
        create_notification(
            conn,
            post["author_id"],
            "verification",
            f"Post status updated: {_verification_label(status)}",
            notes or post["caption"][:90],
            post_id=post_id,
            link_url=f"#post/{post_id}",
        )
        return JSONResponse({"post_id": post_id, "verification_status": status, "notes": notes})


async def admin_toggle_breaking(request: Request):
    post_id = request.path_params["post_id"]
    body = await request.json()
    is_breaking = bool(body.get("is_breaking", True))
    with db_session() as conn:
        actor = require_role(conn, request, {"moderator", "admin"})
        post = conn.execute("SELECT id, caption, location_id FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not post:
            raise HTTPException(status_code=404, detail="Post not found.")
        conn.execute("UPDATE posts SET is_breaking = ?, updated_at = ? WHERE id = ?", (int(is_breaking), utc_now_iso(), post_id))
        _log_mod_action(conn, actor["id"], "post", post_id, "set_breaking" if is_breaking else "unset_breaking")

        if is_breaking:
            followers = conn.execute(
                "SELECT user_id FROM location_follows WHERE location_id = ? LIMIT 200",
                (post["location_id"],),
            ).fetchall()
            for f in followers:
                create_notification(
                    conn,
                    f["user_id"],
                    "breaking_news",
                    "Breaking Community Update",
                    post["caption"][:120],
                    post_id=post_id,
                    link_url=f"#post/{post_id}",
                )
        return JSONResponse({"post_id": post_id, "is_breaking": is_breaking})


async def admin_toggle_sensitive(request: Request):
    post_id = request.path_params["post_id"]
    body = await request.json()
    is_sensitive = bool(body.get("is_sensitive", True))
    with db_session() as conn:
        actor = require_role(conn, request, {"moderator", "admin"})
        conn.execute("UPDATE posts SET is_sensitive = ?, updated_at = ? WHERE id = ?", (int(is_sensitive), utc_now_iso(), post_id))
        _log_mod_action(conn, actor["id"], "post", post_id, "mark_sensitive" if is_sensitive else "unmark_sensitive")
        return JSONResponse({"post_id": post_id, "is_sensitive": is_sensitive})


async def admin_remove_post(request: Request):
    post_id = request.path_params["post_id"]
    body = await request.json()
    remove = bool(body.get("removed", True))
    reason = str(body.get("reason", "")).strip()
    with db_session() as conn:
        actor = require_role(conn, request, {"moderator", "admin"})
        post = conn.execute("SELECT id, author_id, caption FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not post:
            raise HTTPException(status_code=404, detail="Post not found.")
        vis = "removed" if remove else "public"
        conn.execute("UPDATE posts SET visibility = ?, updated_at = ? WHERE id = ?", (vis, utc_now_iso(), post_id))
        _log_mod_action(conn, actor["id"], "post", post_id, "remove_post" if remove else "restore_post", reason)
        if remove:
            create_notification(
                conn,
                post["author_id"],
                "moderation",
                "Post removed by moderation",
                reason or "Your post violated community guidelines.",
                post_id=post_id,
            )
        return JSONResponse({"post_id": post_id, "visibility": vis})


async def admin_list_reports(request: Request):
    with db_session() as conn:
        require_role(conn, request, {"moderator", "admin"})
        rows = conn.execute(
            """
            SELECT r.*, u.username AS reporter_username,
                   rev.username AS reviewer_username
            FROM reports r
            JOIN users u ON u.id = r.reporter_id
            LEFT JOIN users rev ON rev.id = r.reviewed_by
            ORDER BY CASE r.status WHEN 'pending' THEN 0 WHEN 'reviewing' THEN 1 ELSE 2 END, r.created_at DESC
            LIMIT 100
            """
        ).fetchall()
        return JSONResponse({"reports": rows_to_dicts(rows)})


async def admin_review_report(request: Request):
    report_id = request.path_params["report_id"]
    body = await request.json()
    status = str(body.get("status", "resolved")).strip()
    notes = str(body.get("review_notes", "")).strip()
    if status not in {"pending", "reviewing", "resolved", "dismissed"}:
        raise HTTPException(status_code=400, detail="Invalid report status.")
    with db_session() as conn:
        actor = require_role(conn, request, {"moderator", "admin"})
        if not conn.execute("SELECT 1 FROM reports WHERE id = ?", (report_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Report not found.")
        conn.execute(
            "UPDATE reports SET status = ?, reviewed_by = ?, review_notes = ?, updated_at = ? WHERE id = ?",
            (status, actor["id"], notes, utc_now_iso(), report_id),
        )
        _log_mod_action(conn, actor["id"], "report", report_id, f"report:{status}", notes)
        return JSONResponse({"report_id": report_id, "status": status})


async def admin_manage_locations(request: Request):
    body = await request.json()
    with db_session() as conn:
        actor = require_role(conn, request, {"admin"})
        if request.method == "POST":
            name = str(body.get("name", "")).strip()
            if not name:
                raise HTTPException(status_code=400, detail="Location name is required.")
            lid = f"loc-{_slugify(name)}"
            if conn.execute("SELECT 1 FROM locations WHERE id = ?", (lid,)).fetchone():
                lid = f"loc-{_slugify(name)}-{new_id()[:4]}"
            conn.execute(
                """
                INSERT INTO locations (id, name, slug, area_type, district, state, country, latitude, longitude, is_primary_coverage, is_active, display_order)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    lid,
                    name,
                    _slugify(name),
                    body.get("area_type", "city"),
                    str(body.get("district", "")).strip(),
                    str(body.get("state", "")).strip(),
                    str(body.get("country", "India")).strip(),
                    body.get("latitude"),
                    body.get("longitude"),
                    int(bool(body.get("is_primary_coverage", False))),
                    int(body.get("display_order", 100)),
                ),
            )
            _log_mod_action(conn, actor["id"], "location", lid, "create_location", name)
            row = conn.execute("SELECT * FROM locations WHERE id = ?", (lid,)).fetchone()
            return JSONResponse({"location": dict(row)}, status_code=201)

        lid = request.path_params["location_id"]
        existing = conn.execute("SELECT * FROM locations WHERE id = ?", (lid,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Location not found.")
        conn.execute(
            """
            UPDATE locations
            SET name = ?, district = ?, state = ?, country = ?, is_primary_coverage = ?, is_active = ?
            WHERE id = ?
            """,
            (
                str(body.get("name", existing["name"])).strip(),
                str(body.get("district", existing["district"])).strip(),
                str(body.get("state", existing["state"])).strip(),
                str(body.get("country", existing["country"])).strip(),
                int(bool(body.get("is_primary_coverage", existing["is_primary_coverage"]))),
                int(bool(body.get("is_active", existing["is_active"]))),
                lid,
            ),
        )
        _log_mod_action(conn, actor["id"], "location", lid, "update_location")
        row = conn.execute("SELECT * FROM locations WHERE id = ?", (lid,)).fetchone()
        return JSONResponse({"location": dict(row)})


async def admin_manage_categories(request: Request):
    body = await request.json()
    with db_session() as conn:
        actor = require_role(conn, request, {"admin"})
        if request.method == "POST":
            name = str(body.get("name", "")).strip()[:80]
            if not name:
                raise HTTPException(status_code=400, detail="Category name is required.")
            slug_base = _slugify(str(body.get("slug") or name))
            cid = f"cat-{slug_base}"
            dup = conn.execute(
                "SELECT id FROM categories WHERE id = ? OR LOWER(name) = LOWER(?) OR LOWER(slug) = LOWER(?)",
                (cid, name, slug_base),
            ).fetchone()
            if dup:
                raise HTTPException(status_code=409, detail="A category with this name or slug already exists.")

            parent_id = str(body.get("parent_id", "")).strip() or None
            if parent_id and not conn.execute("SELECT 1 FROM categories WHERE id = ?", (parent_id,)).fetchone():
                raise HTTPException(status_code=400, detail="Parent category does not exist.")

            conn.execute(
                """
                INSERT INTO categories (id, name, slug, description, color, allow_anonymous, parent_id, is_active, display_order)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    cid,
                    name,
                    slug_base,
                    str(body.get("description", "")).strip()[:400],
                    str(body.get("color", "#2563EB")).strip()[:24],
                    int(bool(body.get("allow_anonymous", False))),
                    parent_id,
                    int(body.get("display_order", 50)),
                ),
            )
            _log_mod_action(conn, actor["id"], "category", cid, "create_category", name)
            row = conn.execute("SELECT * FROM categories WHERE id = ?", (cid,)).fetchone()
            return JSONResponse({"category": dict(row)}, status_code=201)

        cid = request.path_params["category_id"]
        existing = conn.execute("SELECT * FROM categories WHERE id = ?", (cid,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Category not found.")

        next_name = str(body.get("name", existing["name"])).strip()[:80]
        if not next_name:
            raise HTTPException(status_code=400, detail="Category name cannot be empty.")
        dup = conn.execute(
            "SELECT id FROM categories WHERE id <> ? AND LOWER(name) = LOWER(?)",
            (cid, next_name),
        ).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail="Another category already uses that name.")

        parent_id = body.get("parent_id", existing["parent_id"])
        parent_id = (str(parent_id).strip() or None) if parent_id is not None else None
        if parent_id == cid:
            raise HTTPException(status_code=400, detail="A category cannot be its own parent.")
        if parent_id:
            if not conn.execute("SELECT 1 FROM categories WHERE id = ?", (parent_id,)).fetchone():
                raise HTTPException(status_code=400, detail="Parent category does not exist.")
            # Guard against circular ancestry (e.g., setting parent to a descendant)
            curr = parent_id
            visited: set[str] = set()
            while curr and curr not in visited:
                if curr == cid:
                    raise HTTPException(status_code=400, detail="Circular category hierarchy is not permitted.")
                visited.add(curr)
                prow = conn.execute("SELECT parent_id FROM categories WHERE id = ?", (curr,)).fetchone()
                curr = prow["parent_id"] if prow else None

        conn.execute(
            """
            UPDATE categories
            SET name = ?, description = ?, color = ?, allow_anonymous = ?, parent_id = ?, is_active = ?
            WHERE id = ?
            """,
            (
                next_name,
                str(body.get("description", existing["description"])).strip()[:400],
                str(body.get("color", existing["color"])).strip()[:24],
                int(bool(body.get("allow_anonymous", existing["allow_anonymous"]))),
                parent_id,
                int(bool(body.get("is_active", existing["is_active"]))),
                cid,
            ),
        )
        _log_mod_action(conn, actor["id"], "category", cid, "update_category", next_name)
        row = conn.execute("SELECT * FROM categories WHERE id = ?", (cid,)).fetchone()
        return JSONResponse({"category": dict(row)})


async def admin_list_evidence(request: Request):
    with db_session() as conn:
        require_role(conn, request, {"moderator", "admin"})
        rows = conn.execute(
            """
            SELECT vr.*, u.username AS submitter_username, p.caption AS post_caption
            FROM verification_records vr
            JOIN users u ON u.id = vr.submitted_by
            JOIN posts p ON p.id = vr.post_id
            ORDER BY CASE vr.status WHEN 'pending' THEN 0 ELSE 1 END, vr.created_at DESC
            LIMIT 80
            """
        ).fetchall()
        return JSONResponse({"evidence": rows_to_dicts(rows)})


async def admin_review_evidence(request: Request):
    eid = request.path_params["evidence_id"]
    body = await request.json()
    status = str(body.get("status", "accepted")).strip()
    notes = str(body.get("reviewer_notes", "")).strip()
    if status not in {"accepted", "rejected"}:
        raise HTTPException(status_code=400, detail="Status must be accepted or rejected.")
    with db_session() as conn:
        actor = require_role(conn, request, {"moderator", "admin"})
        rec = conn.execute("SELECT * FROM verification_records WHERE id = ?", (eid,)).fetchone()
        if not rec:
            raise HTTPException(status_code=404, detail="Record not found.")
        conn.execute(
            "UPDATE verification_records SET status = ?, reviewed_by = ?, reviewer_notes = ?, updated_at = ? WHERE id = ?",
            (status, actor["id"], notes, utc_now_iso(), eid),
        )
        if status == "accepted" and rec["record_type"] == "correction":
            conn.execute("UPDATE posts SET verification_status = 'corrected', updated_at = ? WHERE id = ?", (utc_now_iso(), rec["post_id"]))
        recompute_reputation(conn, rec["submitted_by"])
        _log_mod_action(conn, actor["id"], "post", rec["post_id"], f"evidence_{status}", notes)
        return JSONResponse({"id": eid, "status": status})


async def admin_manage_reporter_badges(request: Request):
    target_id = request.path_params["user_id"]
    body = await request.json()
    badge_code = str(body.get("badge_code", "")).strip()
    grant = bool(body.get("grant", True))
    reason = str(body.get("reason", "")).strip()
    labels = {
        "community_reporter": "Community Reporter",
        "local_contributor": "Local Contributor",
        "trusted_contributor": "Trusted Contributor",
        "verified_journalist": "Verified Journalist",
    }
    if badge_code not in labels:
        raise HTTPException(status_code=400, detail="Invalid reporter badge code.")
    with db_session() as conn:
        actor = require_role(conn, request, {"admin"})
        if grant:
            conn.execute(
                """
                INSERT INTO user_badges (id, user_id, badge_code, badge_label, reason, granted_by, is_active)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(user_id, badge_code) DO UPDATE SET is_active = 1, reason = excluded.reason, granted_by = excluded.granted_by, granted_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                """,
                (new_id(), target_id, badge_code, labels[badge_code], reason, actor["id"]),
            )
            if badge_code == "verified_journalist":
                conn.execute("UPDATE profiles SET is_verified_badge = 1 WHERE user_id = ?", (target_id,))
        else:
            conn.execute("UPDATE user_badges SET is_active = 0 WHERE user_id = ? AND badge_code = ?", (target_id, badge_code))
        _log_mod_action(conn, actor["id"], "user", target_id, f"{'grant' if grant else 'revoke'}_badge:{badge_code}", reason)
        return JSONResponse({"user_id": target_id, "badge_code": badge_code, "active": grant})


async def admin_stories_and_ecosystem(request: Request):
    with db_session() as conn:
        require_role(conn, request, {"moderator", "admin"})
        stories = rows_to_dicts(conn.execute("SELECT ls.*, l.name AS location_name FROM live_stories ls JOIN locations l ON l.id = ls.location_id ORDER BY ls.updated_at DESC LIMIT 40").fetchall())
        groups = rows_to_dicts(conn.execute("SELECT * FROM community_groups ORDER BY created_at DESC LIMIT 40").fetchall())
        civic = rows_to_dicts(conn.execute("SELECT ci.*, l.name AS location_name FROM civic_issues ci JOIN locations l ON l.id = ci.location_id ORDER BY ci.created_at DESC LIMIT 40").fetchall())
        polls = rows_to_dicts(conn.execute("SELECT * FROM polls ORDER BY created_at DESC LIMIT 40").fetchall())
        events = rows_to_dicts(
            conn.execute(
                """
                SELECT e.*, l.name AS location_name, c.name AS category_name,
                       u.username AS organizer_username, p.display_name AS organizer_display_name
                FROM events e
                JOIN locations l ON l.id = e.location_id
                JOIN categories c ON c.id = e.category_id
                JOIN users u ON u.id = e.organizer_id
                JOIN profiles p ON p.user_id = u.id
                ORDER BY CASE e.moderation_status
                    WHEN 'pending' THEN 0
                    WHEN 'changes_requested' THEN 1
                    WHEN 'approved' THEN 2
                    WHEN 'rejected' THEN 3
                    ELSE 4
                END, e.created_at DESC
                LIMIT 60
                """
            ).fetchall()
        )
        appeals = rows_to_dicts(
            conn.execute(
                """
                SELECT a.*, u.username
                FROM moderation_appeals a
                JOIN users u ON u.id = a.user_id
                ORDER BY CASE a.status WHEN 'pending' THEN 0 ELSE 1 END, a.created_at DESC
                LIMIT 60
                """
            ).fetchall()
        )
        return JSONResponse({"stories": stories, "groups": groups, "civic_issues": civic, "polls": polls, "events": events, "appeals": appeals})


def _apply_event_moderation(conn, actor: dict, event_id: str, body: dict) -> dict:
    st = str(body.get("moderation_status", "")).strip()
    if st not in {"pending", "approved", "changes_requested", "rejected", "removed"}:
        raise HTTPException(
            status_code=400,
            detail="Invalid event moderation status. Use pending, approved, changes_requested, rejected, or removed.",
        )
    notes = str(body.get("moderation_notes") or body.get("reason") or body.get("notes") or "").strip()[:1000]
    ev = conn.execute("SELECT id, organizer_id, title FROM events WHERE id = ?", (event_id,)).fetchone()
    if not ev:
        raise HTTPException(status_code=404, detail="Event not found.")
    now = utc_now_iso()
    conn.execute(
        """
        UPDATE events
        SET moderation_status = ?, moderation_notes = ?, reviewed_by = ?, reviewed_at = ?, updated_at = ?
        WHERE id = ?
        """,
        (st, notes, actor["id"], now, now, event_id),
    )
    _log_mod_action(conn, actor["id"], "event", event_id, f"event:{st}", notes)
    if st in {"approved", "changes_requested", "rejected", "removed"}:
        label_map = {
            "approved": "Event Approved",
            "changes_requested": "Changes Requested for Event",
            "rejected": "Event Submission Rejected",
            "removed": "Event Removed by Moderation",
        }
        create_notification(
            conn,
            ev["organizer_id"],
            "moderation",
            label_map[st],
            notes or ev["title"][:120],
            link_url="#events",
        )
    return {"ok": True, "event_id": event_id, "moderation_status": st, "moderation_notes": notes}


async def admin_moderate_event(request: Request):
    event_id = request.path_params["event_id"]
    body = await request.json()
    with db_session() as conn:
        actor = require_role(conn, request, {"moderator", "admin"})
        return JSONResponse(_apply_event_moderation(conn, actor, event_id, body))


async def admin_moderate_ecosystem_item(request: Request):
    kind = request.path_params["kind"]
    item_id = request.path_params["item_id"]
    body = await request.json()
    with db_session() as conn:
        actor = require_role(conn, request, {"moderator", "admin"})
        if kind == "story":
            status = body.get("status")
            is_breaking = body.get("is_breaking")
            removed = body.get("is_removed")
            if status in {"developing", "monitoring", "resolved", "archived"}:
                conn.execute("UPDATE live_stories SET status = ?, updated_at = ? WHERE id = ?", (status, utc_now_iso(), item_id))
            if is_breaking is not None:
                conn.execute("UPDATE live_stories SET is_breaking = ?, updated_at = ? WHERE id = ?", (int(bool(is_breaking)), utc_now_iso(), item_id))
            if removed is not None:
                conn.execute("UPDATE live_stories SET is_removed = ?, updated_at = ? WHERE id = ?", (int(bool(removed)), utc_now_iso(), item_id))
        elif kind == "story-update":
            v = body.get("verification_status")
            if v not in VALID_VERIFICATION_STATUSES:
                raise HTTPException(status_code=400, detail="Invalid verification status.")
            now_ts = utc_now_iso()
            conn.execute("UPDATE story_updates SET verification_status = ? WHERE id = ?", (v, item_id))
            conn.execute(
                "UPDATE live_stories SET updated_at = ? WHERE id = (SELECT story_id FROM story_updates WHERE id = ?)",
                (now_ts, item_id),
            )
        elif kind == "group":
            conn.execute("UPDATE community_groups SET is_removed = ? WHERE id = ?", (int(bool(body.get("is_removed", True))), item_id))
        elif kind == "civic":
            conn.execute("UPDATE civic_issues SET is_removed = ? WHERE id = ?", (int(bool(body.get("is_removed", True))), item_id))
        elif kind == "poll":
            conn.execute("UPDATE polls SET is_removed = ? WHERE id = ?", (int(bool(body.get("is_removed", True))), item_id))
        elif kind == "event":
            return JSONResponse(_apply_event_moderation(conn, actor, item_id, body))
        elif kind == "appeal":
            st = str(body.get("status", "")).strip()
            if st not in {"pending", "approved", "rejected"}:
                raise HTTPException(status_code=400, detail="Appeal status must be pending, approved, or rejected.")
            notes = str(body.get("reviewer_notes") or body.get("notes") or "").strip()[:1000]
            appeal = conn.execute("SELECT * FROM moderation_appeals WHERE id = ?", (item_id,)).fetchone()
            if not appeal:
                raise HTTPException(status_code=404, detail="Appeal not found.")
            conn.execute(
                "UPDATE moderation_appeals SET status = ?, reviewed_by = ?, reviewer_notes = ?, updated_at = ? WHERE id = ?",
                (st, actor["id"], notes, utc_now_iso(), item_id),
            )
            _log_mod_action(
                conn,
                actor["id"],
                "appeal",
                item_id,
                f"appeal:{st}",
                notes,
                {"target_type": appeal["target_type"], "target_id": appeal["target_id"]},
            )
            if st in {"approved", "rejected"}:
                create_notification(
                    conn,
                    appeal["user_id"],
                    "moderation",
                    f"Appeal {st.title()}",
                    notes or f"Your appeal for {appeal['target_type'].replace('_', ' ')} was {st}.",
                    actor_id=actor["id"],
                    post_id=appeal["target_id"] if appeal["target_type"] == "post" else None,
                    link_url="#profile",
                )
            return JSONResponse({"ok": True, "appeal_id": item_id, "status": st, "reviewer_notes": notes})
        else:
            raise HTTPException(status_code=400, detail="Unsupported moderation item kind.")
        _log_mod_action(conn, actor["id"], kind, item_id, f"moderate_{kind}")
        return JSONResponse({"ok": True})


async def admin_platform_settings(request: Request):
    with db_session() as conn:
        if request.method == "GET":
            require_role(conn, request, {"moderator", "admin"})
            rows = conn.execute("SELECT key, value FROM platform_settings").fetchall()
            return JSONResponse({"settings": {r["key"]: r["value"] for r in rows}})
        actor = require_role(conn, request, {"admin"})
        body = await request.json()
        for k, v in (body.get("settings") or {}).items():
            conn.execute(
                "INSERT INTO platform_settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (str(k)[:64], str(v)[:200], utc_now_iso()),
            )
        _log_mod_action(conn, actor["id"], "platform", "settings", "update_platform_settings")
        rows = conn.execute("SELECT key, value FROM platform_settings").fetchall()
        return JSONResponse({"settings": {r["key"]: r["value"] for r in rows}})


async def admin_list_backups(request: Request):
    await run_db_async(lambda conn: require_role(conn, request, {"admin"}))
    backups = await anyio.to_thread.run_sync(list_backups)
    health = await anyio.to_thread.run_sync(get_backup_health)
    return JSONResponse({"backups": backups, "health": health})


async def admin_create_backup(request: Request):
    actor = await run_db_async(lambda conn: require_role(conn, request, {"admin"}))
    try:
        info = await anyio.to_thread.run_sync(create_backup)
    except BackupLockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except InsufficientDiskSpaceError as exc:
        raise HTTPException(status_code=507, detail=str(exc))
    await run_db_async(
        lambda conn: _log_mod_action(conn, actor["id"], "system", "database", "create_backup", info["filename"])
    )
    return JSONResponse(info, status_code=201)


admin_routes = [
    Route("/api/admin/overview", admin_overview, methods=["GET"]),
    Route("/api/admin/users", admin_list_users, methods=["GET"]),
    Route("/api/admin/users/{user_id}/suspend", admin_user_suspend, methods=["POST"]),
    Route("/api/admin/users/{user_id}/ban", admin_user_ban, methods=["POST"]),
    Route("/api/admin/users/{user_id}/badge", admin_user_badge, methods=["POST"]),
    Route("/api/admin/users/{user_id}/badges", admin_manage_reporter_badges, methods=["POST"]),
    Route("/api/admin/users/{user_id}/role", admin_user_role, methods=["POST"]),
    Route("/api/admin/posts", admin_list_posts, methods=["GET"]),
    Route("/api/admin/posts/{post_id}/verify", admin_verify_post, methods=["POST"]),
    Route("/api/admin/posts/{post_id}/breaking", admin_toggle_breaking, methods=["POST"]),
    Route("/api/admin/posts/{post_id}/sensitive", admin_toggle_sensitive, methods=["POST"]),
    Route("/api/admin/posts/{post_id}/remove", admin_remove_post, methods=["POST"]),
    Route("/api/admin/evidence", admin_list_evidence, methods=["GET"]),
    Route("/api/admin/evidence/{evidence_id}/review", admin_review_evidence, methods=["POST"]),
    Route("/api/admin/reports", admin_list_reports, methods=["GET"]),
    Route("/api/admin/reports/{report_id}/review", admin_review_report, methods=["POST"]),
    Route("/api/admin/ecosystem", admin_stories_and_ecosystem, methods=["GET"]),
    Route("/api/admin/events/{event_id}/moderate", admin_moderate_event, methods=["POST"]),
    Route("/api/admin/ecosystem/{kind}/{item_id}", admin_moderate_ecosystem_item, methods=["POST"]),
    Route("/api/admin/settings", admin_platform_settings, methods=["GET", "PUT"]),
    Route("/api/admin/backups", admin_list_backups, methods=["GET"]),
    Route("/api/admin/backup", admin_create_backup, methods=["POST"]),
    Route("/api/admin/locations", admin_manage_locations, methods=["POST"]),
    Route("/api/admin/locations/{location_id}", admin_manage_locations, methods=["PUT"]),
    Route("/api/admin/categories", admin_manage_categories, methods=["POST"]),
    Route("/api/admin/categories/{category_id}", admin_manage_categories, methods=["PUT"]),
]
