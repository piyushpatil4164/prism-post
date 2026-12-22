from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.database import new_id, rows_to_dicts, run_db_async
from app.security import get_current_user, require_user, utc_now_iso
from app.utils import (
    apply_location_filters,
    create_notification,
    enrich_posts,
    parse_int_query,
    recompute_reputation,
    save_avatar_image,
)


async def search_users(request: Request):
    qp = request.query_params
    q = qp.get("q", "").strip()
    location_id = qp.get("location_id", "").strip()
    country = qp.get("country", "").strip()
    state = qp.get("state", "").strip()
    city = qp.get("city", "").strip()
    area = qp.get("area", "").strip()
    limit = parse_int_query(qp.get("limit"), "limit", 20, 1, 50)
    offset = parse_int_query(qp.get("offset"), "offset", 0, 0, 100000)

    def _work(conn):
        viewer = get_current_user(conn, request)
        viewer_id = viewer["id"] if viewer else ""
        where = ["u.is_banned = 0", "u.is_suspended = 0"]
        params: list[Any] = [viewer_id]

        if viewer_id:
            where.append(
                """NOT EXISTS(SELECT 1 FROM user_blocks ub
                    WHERE (ub.blocker_id = ? AND ub.blocked_id = u.id)
                       OR (ub.blocker_id = u.id AND ub.blocked_id = ?))"""
            )
            params.extend([viewer_id, viewer_id])

        if q:
            q_handle = q.lstrip("@")
            like_q = f"%{q}%"
            like_handle = f"%{q_handle}%" if q_handle else like_q
            where.append("(u.username LIKE ? OR p.display_name LIKE ? OR p.bio LIKE ?)")
            params.extend([like_handle, like_q, like_q])

        has_loc_filter = any([location_id, country, state, city, area])
        if has_loc_filter:
            where.append("p.show_location = 1")
            apply_location_filters(
                conn,
                where,
                params,
                loc_col="p.location_id",
                label_col="p.location_label",
                loc_alias="l",
                location_id=location_id,
                country=country,
                state=state,
                city=city,
                area=area,
            )

        sql = f"""
            SELECT u.id, u.username, p.display_name, p.bio, p.avatar_url, p.location_id, p.location_label,
                   p.show_location, p.is_verified_badge,
                   l.country AS location_country, l.state AS location_state, l.district AS location_district,
                   (SELECT COUNT(*) FROM followers f WHERE f.following_id = u.id) AS followers_count,
                   (SELECT COUNT(*) FROM posts ps WHERE ps.author_id = u.id AND ps.visibility = 'public' AND ps.is_anonymous = 0) AS posts_count,
                   EXISTS(SELECT 1 FROM followers f2 WHERE f2.follower_id = ? AND f2.following_id = u.id) AS is_following
            FROM users u
            JOIN profiles p ON p.user_id = u.id
            LEFT JOIN locations l ON l.id = p.location_id
            WHERE {' AND '.join(where)}
            ORDER BY p.is_verified_badge DESC, followers_count DESC, u.username ASC
            LIMIT ? OFFSET ?
        """
        params.extend([limit + 1, offset])
        rows = conn.execute(sql, params).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]

        users = []
        for r in rows:
            d = dict(r)
            if not d["show_location"]:
                d["location_id"] = None
                d["location_label"] = ""
                d["location_country"] = ""
                d["location_state"] = ""
                d["location_district"] = ""
            d["is_following"] = bool(d["is_following"])
            d["is_verified_badge"] = bool(d["is_verified_badge"])
            users.append(d)
        return {"users": users, "has_more": has_more}

    return JSONResponse(await run_db_async(_work))


async def get_user_profile(request: Request):
    username = request.path_params["username"].strip().lower()

    def _work(conn):
        viewer = get_current_user(conn, request)
        row = conn.execute(
            """
            SELECT u.id, u.username, u.email_verified, u.is_banned, u.is_suspended, u.created_at,
                   p.display_name, p.bio, p.avatar_url, p.location_id, p.location_label, p.show_location, p.is_verified_badge,
                   COALESCE(r.role, 'user') AS role
            FROM users u
            JOIN profiles p ON p.user_id = u.id
            LEFT JOIN user_roles r ON r.user_id = u.id
            WHERE u.username = ?
            """,
            (username,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found.")
        profile = dict(row)
        is_self = viewer is not None and viewer["id"] == profile["id"]

        if not is_self and not profile["show_location"]:
            profile["location_id"] = None
            profile["location_label"] = ""

        followers_count = conn.execute(
            "SELECT COUNT(*) AS c FROM followers WHERE following_id = ?", (profile["id"],)
        ).fetchone()["c"]
        following_count = conn.execute(
            "SELECT COUNT(*) AS c FROM followers WHERE follower_id = ?", (profile["id"],)
        ).fetchone()["c"]
        # Public post count excludes anonymous posts so identity cannot be inferred
        posts_count = conn.execute(
            "SELECT COUNT(*) AS c FROM posts WHERE author_id = ? AND visibility = 'public' AND is_anonymous = 0",
            (profile["id"],),
        ).fetchone()["c"]

        is_following = False
        is_blocked = False
        if viewer and not is_self:
            is_following = bool(
                conn.execute(
                    "SELECT 1 FROM followers WHERE follower_id = ? AND following_id = ?",
                    (viewer["id"], profile["id"]),
                ).fetchone()
            )
            is_blocked = bool(
                conn.execute(
                    "SELECT 1 FROM user_blocks WHERE blocker_id = ? AND blocked_id = ?",
                    (viewer["id"], profile["id"]),
                ).fetchone()
            )

        # Fetch public non-anonymous posts for this profile
        post_rows = conn.execute(
            """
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
            WHERE ps.author_id = ? AND ps.visibility = 'public' AND ps.is_anonymous = 0
            ORDER BY ps.created_at DESC
            LIMIT 30
            """,
            (profile["id"],),
        ).fetchall()

        posts = enrich_posts(conn, post_rows, viewer)
        badges = rows_to_dicts(
            conn.execute(
                "SELECT badge_code, badge_label, reason, granted_at FROM user_badges WHERE user_id = ? AND is_active = 1 ORDER BY granted_at DESC",
                (profile["id"],),
            ).fetchall()
        )
        rep = recompute_reputation(conn, profile["id"], persist=False)
        profile["followers_count"] = followers_count
        profile["following_count"] = following_count
        profile["posts_count"] = posts_count
        profile["is_self"] = is_self
        profile["is_following"] = is_following
        profile["is_blocked"] = is_blocked
        profile["is_verified_badge"] = bool(profile["is_verified_badge"])
        profile["badges"] = badges
        profile["reputation"] = rep
        return {"profile": profile, "posts": posts}

    return JSONResponse(await run_db_async(_work))


async def update_profile(request: Request):
    body = await request.json()

    def _work(conn):
        user = require_user(conn, request)
        display_name = str(body.get("display_name", user["display_name"])).strip()
        if not display_name or len(display_name) > 60:
            raise HTTPException(status_code=400, detail="Display name must be 1-60 characters.")
        bio = str(body.get("bio", user.get("bio", ""))).strip()[:280]
        show_location = 1 if body.get("show_location", True) else 0
        location_id = body.get("location_id")
        location_label = str(body.get("location_label", "")).strip()[:80]

        if location_id:
            loc = conn.execute("SELECT id, name FROM locations WHERE id = ?", (location_id,)).fetchone()
            if not loc:
                raise HTTPException(status_code=400, detail="Selected location not found.")
            if not location_label:
                location_label = loc["name"]

        conn.execute(
            """
            UPDATE profiles
            SET display_name = ?, bio = ?, location_id = ?, location_label = ?, show_location = ?, updated_at = ?
            WHERE user_id = ?
            """,
            (display_name, bio, location_id, location_label, show_location, utc_now_iso(), user["id"]),
        )
        updated = conn.execute("SELECT * FROM profiles WHERE user_id = ?", (user["id"],)).fetchone()
        return {"profile": dict(updated)}

    return JSONResponse(await run_db_async(_work))


async def upload_avatar(request: Request):
    form = await request.form()
    avatar_file = form.get("avatar")
    if avatar_file is None:
        raise HTTPException(status_code=400, detail="No avatar file provided.")
    await run_db_async(lambda conn: require_user(conn, request))
    url = await save_avatar_image(avatar_file)

    def _work(conn):
        user = require_user(conn, request)
        conn.execute(
            "UPDATE profiles SET avatar_url = ?, updated_at = ? WHERE user_id = ?",
            (url, utc_now_iso(), user["id"]),
        )
        return {"avatar_url": url}

    return JSONResponse(await run_db_async(_work))


async def update_preferences(request: Request):
    body = await request.json()

    def _work(conn):
        user = require_user(conn, request)
        allowed_themes = {"light", "dark", "system"}
        allowed_msgs = {"everyone", "following", "nobody"}

        current = dict(
            conn.execute("SELECT * FROM user_preferences WHERE user_id = ?", (user["id"],)).fetchone()
        )
        theme = body.get("theme", current["theme"])
        if theme not in allowed_themes:
            raise HTTPException(status_code=400, detail="Invalid theme preference.")
        allow_msgs = body.get("allow_messages_from", current["allow_messages_from"])
        if allow_msgs not in allowed_msgs:
            raise HTTPException(status_code=400, detail="Invalid messaging privacy setting.")

        selected_location_id = body.get("selected_location_id", current["selected_location_id"])
        if selected_location_id:
            if not conn.execute("SELECT 1 FROM locations WHERE id = ?", (selected_location_id,)).fetchone():
                raise HTTPException(status_code=400, detail="Invalid location selected.")

        preferred_language = body.get("preferred_language", current.get("preferred_language", "en"))
        if preferred_language not in {"en", "hi", "mr"}:
            raise HTTPException(status_code=400, detail="Supported languages are en, hi, mr.")

        conn.execute(
            """
            UPDATE user_preferences
            SET theme = ?, selected_location_id = ?, approximate_location_only = ?,
                show_sensitive_content = ?, notify_likes = ?, notify_comments = ?,
                notify_replies = ?, notify_follows = ?, notify_location_updates = ?,
                notify_category_updates = ?, notify_breaking_news = ?, allow_messages_from = ?,
                preferred_language = ?, notify_story_updates = ?, notify_civic_updates = ?,
                notify_group_activity = ?, notify_poll_activity = ?, notify_events = ?,
                updated_at = ?
            WHERE user_id = ?
            """,
            (
                theme,
                selected_location_id,
                int(bool(body.get("approximate_location_only", current["approximate_location_only"]))),
                int(bool(body.get("show_sensitive_content", current["show_sensitive_content"]))),
                int(bool(body.get("notify_likes", current["notify_likes"]))),
                int(bool(body.get("notify_comments", current["notify_comments"]))),
                int(bool(body.get("notify_replies", current["notify_replies"]))),
                int(bool(body.get("notify_follows", current["notify_follows"]))),
                int(bool(body.get("notify_location_updates", current["notify_location_updates"]))),
                int(bool(body.get("notify_category_updates", current["notify_category_updates"]))),
                int(bool(body.get("notify_breaking_news", current["notify_breaking_news"]))),
                allow_msgs,
                preferred_language,
                int(bool(body.get("notify_story_updates", current.get("notify_story_updates", 1)))),
                int(bool(body.get("notify_civic_updates", current.get("notify_civic_updates", 1)))),
                int(bool(body.get("notify_group_activity", current.get("notify_group_activity", 1)))),
                int(bool(body.get("notify_poll_activity", current.get("notify_poll_activity", 1)))),
                int(bool(body.get("notify_events", current.get("notify_events", 1)))),
                utc_now_iso(),
                user["id"],
            ),
        )
        conn.execute(
            """
            INSERT INTO user_languages (user_id, preferred_language) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET preferred_language = excluded.preferred_language, updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
            """,
            (user["id"], preferred_language),
        )
        updated = conn.execute("SELECT * FROM user_preferences WHERE user_id = ?", (user["id"],)).fetchone()
        return {"preferences": dict(updated)}

    return JSONResponse(await run_db_async(_work))


async def follow_user(request: Request):
    target_id = request.path_params["user_id"]

    def _work(conn):
        user = require_user(conn, request)
        if target_id == user["id"]:
            raise HTTPException(status_code=400, detail="You cannot follow yourself.")
        target = conn.execute("SELECT id FROM users WHERE id = ? AND is_banned = 0", (target_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found.")
        blocked = conn.execute(
            "SELECT 1 FROM user_blocks WHERE (blocker_id = ? AND blocked_id = ?) OR (blocker_id = ? AND blocked_id = ?)",
            (user["id"], target_id, target_id, user["id"]),
        ).fetchone()
        if blocked:
            raise HTTPException(status_code=403, detail="Cannot follow due to a block between accounts.")

        if request.method == "POST":
            conn.execute(
                "INSERT OR IGNORE INTO followers (follower_id, following_id) VALUES (?, ?)",
                (user["id"], target_id),
            )
            create_notification(
                conn,
                target_id,
                "follow",
                "New follower",
                f"@{user['username']} started following your updates.",
                actor_id=user["id"],
                link_url=f"#profile/{user['username']}",
            )
            following = True
        else:
            conn.execute(
                "DELETE FROM followers WHERE follower_id = ? AND following_id = ?",
                (user["id"], target_id),
            )
            following = False

        followers_count = conn.execute(
            "SELECT COUNT(*) AS c FROM followers WHERE following_id = ?", (target_id,)
        ).fetchone()["c"]
        return {"following": following, "followers_count": followers_count}

    return JSONResponse(await run_db_async(_work))


async def list_followers(request: Request):
    target_id = request.path_params["user_id"]

    def _work(conn):
        rows = conn.execute(
            """
            SELECT u.id, u.username, p.display_name, p.avatar_url, p.is_verified_badge
            FROM followers f
            JOIN users u ON u.id = f.follower_id
            JOIN profiles p ON p.user_id = u.id
            WHERE f.following_id = ? AND u.is_banned = 0
            ORDER BY f.created_at DESC
            """,
            (target_id,),
        ).fetchall()
        return {"users": rows_to_dicts(rows)}

    return JSONResponse(await run_db_async(_work))


async def list_following(request: Request):
    target_id = request.path_params["user_id"]

    def _work(conn):
        rows = conn.execute(
            """
            SELECT u.id, u.username, p.display_name, p.avatar_url, p.is_verified_badge
            FROM followers f
            JOIN users u ON u.id = f.following_id
            JOIN profiles p ON p.user_id = u.id
            WHERE f.follower_id = ? AND u.is_banned = 0
            ORDER BY f.created_at DESC
            """,
            (target_id,),
        ).fetchall()
        return {"users": rows_to_dicts(rows)}

    return JSONResponse(await run_db_async(_work))


async def block_user(request: Request):
    target_id = request.path_params["user_id"]

    def _work(conn):
        user = require_user(conn, request)
        if target_id == user["id"]:
            raise HTTPException(status_code=400, detail="You cannot block yourself.")
        if request.method == "POST":
            conn.execute(
                "INSERT OR IGNORE INTO user_blocks (blocker_id, blocked_id) VALUES (?, ?)",
                (user["id"], target_id),
            )
            conn.execute(
                "DELETE FROM followers WHERE (follower_id = ? AND following_id = ?) OR (follower_id = ? AND following_id = ?)",
                (user["id"], target_id, target_id, user["id"]),
            )
            return {"blocked": True}
        conn.execute(
            "DELETE FROM user_blocks WHERE blocker_id = ? AND blocked_id = ?",
            (user["id"], target_id),
        )
        return {"blocked": False}

    return JSONResponse(await run_db_async(_work))


async def my_saved_posts(request: Request):
    def _work(conn):
        user = require_user(conn, request)
        rows = conn.execute(
            """
            SELECT ps.*, u.username AS author_username, pr.display_name AS author_display_name,
                   pr.avatar_url AS author_avatar_url, pr.is_verified_badge AS author_verified_badge,
                   c.name AS category_name, c.slug AS category_slug, c.color AS category_color,
                   l.name AS location_name, l.slug AS location_slug, l.district AS location_district,
                   l.state AS location_state, l.country AS location_country
            FROM saved_posts sp
            JOIN posts ps ON ps.id = sp.post_id
            JOIN users u ON u.id = ps.author_id
            JOIN profiles pr ON pr.user_id = u.id
            JOIN categories c ON c.id = ps.category_id
            JOIN locations l ON l.id = ps.location_id
            WHERE sp.user_id = ? AND ps.visibility <> 'removed'
            ORDER BY sp.created_at DESC
            """,
            (user["id"],),
        ).fetchall()
        return {"posts": enrich_posts(conn, rows, user)}

    return JSONResponse(await run_db_async(_work))


user_routes = [
    Route("/api/users/search", search_users, methods=["GET"]),
    Route("/api/users/me/saved", my_saved_posts, methods=["GET"]),
    Route("/api/users/{username}", get_user_profile, methods=["GET"]),
    Route("/api/profile", update_profile, methods=["PUT"]),
    Route("/api/profile/avatar", upload_avatar, methods=["POST"]),
    Route("/api/preferences", update_preferences, methods=["PUT"]),
    Route("/api/users/{user_id}/follow", follow_user, methods=["POST", "DELETE"]),
    Route("/api/users/{user_id}/followers", list_followers, methods=["GET"]),
    Route("/api/users/{user_id}/following", list_following, methods=["GET"]),
    Route("/api/users/{user_id}/block", block_user, methods=["POST", "DELETE"]),
]
