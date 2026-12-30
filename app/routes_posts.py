from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.config import settings
from app.database import new_id, rows_to_dicts, run_db_async
from app.security import get_current_user, require_user, utc_now_iso
from app.utils import (
    VALID_VERIFICATION_STATUSES,
    apply_location_filters,
    create_notification,
    enrich_posts,
    expand_category_ancestors,
    expand_category_ids,
    expand_followed_category_ids,
    expand_location_ids,
    extract_hashtags,
    haversine_km,
    is_media_file_referenced,
    normalize_post_type,
    parse_int_query,
    safe_delete_upload_file,
    save_uploaded_media,
    validate_date_range,
)


def _expand_location_ids(conn: Any, location_id: str) -> list[str]:
    """Return location_id plus all active descendant areas/towns/talukas."""
    return expand_location_ids(conn, location_id)


async def list_locations(request: Request):
    q = request.query_params.get("q", "").strip()
    primary_only = request.query_params.get("primary_only") == "1"

    def _work(conn):
        viewer = get_current_user(conn, request)
        viewer_id = viewer["id"] if viewer else ""
        sql = """
            SELECT l.*,
                   (SELECT COUNT(*) FROM posts p WHERE p.location_id = l.id AND p.visibility = 'public') AS posts_count,
                   EXISTS(SELECT 1 FROM location_follows lf WHERE lf.user_id = ? AND lf.location_id = l.id) AS is_following
            FROM locations l
            WHERE l.is_active = 1
        """
        params: list[Any] = [viewer_id]
        if primary_only:
            sql += " AND l.is_primary_coverage = 1"
        if q:
            like_q = f"%{q}%"
            sql += " AND (l.name LIKE ? OR l.district LIKE ? OR l.state LIKE ? OR l.country LIKE ?)"
            params.extend([like_q, like_q, like_q, like_q])
        sql += " ORDER BY l.is_primary_coverage DESC, l.display_order ASC, l.name ASC"
        rows = conn.execute(sql, params).fetchall()
        locs = []
        for r in rows:
            d = dict(r)
            d["is_primary_coverage"] = bool(d["is_primary_coverage"])
            d["is_following"] = bool(d["is_following"])
            locs.append(d)
        return {"locations": locs}

    return JSONResponse(await run_db_async(_work))


async def nearest_location(request: Request):
    try:
        lat = float(request.query_params.get("lat", ""))
        lng = float(request.query_params.get("lng", ""))
    except ValueError:
        raise HTTPException(status_code=400, detail="Valid lat and lng query parameters are required.")

    def _work(conn):
        rows = conn.execute(
            "SELECT * FROM locations WHERE is_active = 1 AND latitude IS NOT NULL AND longitude IS NOT NULL"
        ).fetchall()
        ranked = []
        for r in rows:
            d = dict(r)
            d["distance_km"] = round(haversine_km(lat, lng, d["latitude"], d["longitude"]), 2)
            ranked.append(d)
        ranked.sort(key=lambda x: x["distance_km"])
        return {"nearest": ranked[0] if ranked else None, "nearby_locations": ranked[:6]}

    return JSONResponse(await run_db_async(_work))


async def follow_location(request: Request):
    loc_id = request.path_params["location_id"]

    def _work(conn):
        user = require_user(conn, request)
        if not conn.execute("SELECT 1 FROM locations WHERE id = ?", (loc_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Location not found.")
        if request.method == "POST":
            conn.execute(
                "INSERT OR IGNORE INTO location_follows (user_id, location_id) VALUES (?, ?)",
                (user["id"], loc_id),
            )
            following = True
        else:
            conn.execute(
                "DELETE FROM location_follows WHERE user_id = ? AND location_id = ?",
                (user["id"], loc_id),
            )
            following = False
        return {"following": following, "location_id": loc_id}

    return JSONResponse(await run_db_async(_work))


async def list_categories(request: Request):
    def _work(conn):
        viewer = get_current_user(conn, request)
        viewer_id = viewer["id"] if viewer else ""
        rows = conn.execute(
            """
            SELECT c.*,
                   cp.name AS parent_name,
                   (SELECT COUNT(*) FROM posts p WHERE p.category_id = c.id AND p.visibility = 'public') AS posts_count,
                   EXISTS(SELECT 1 FROM category_follows cf WHERE cf.user_id = ? AND cf.category_id = c.id) AS is_following
            FROM categories c
            LEFT JOIN categories cp ON cp.id = c.parent_id
            WHERE c.is_active = 1
            ORDER BY c.display_order ASC, c.name ASC
            """,
            (viewer_id,),
        ).fetchall()
        cats = []
        for r in rows:
            d = dict(r)
            d["allow_anonymous"] = bool(d["allow_anonymous"])
            d["is_following"] = bool(d["is_following"])
            cats.append(d)
        return {"categories": cats}

    return JSONResponse(await run_db_async(_work))


async def follow_category(request: Request):
    cat_id = request.path_params["category_id"]

    def _work(conn):
        user = require_user(conn, request)
        if not conn.execute("SELECT 1 FROM categories WHERE id = ?", (cat_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Category not found.")
        if request.method == "POST":
            conn.execute(
                "INSERT OR IGNORE INTO category_follows (user_id, category_id) VALUES (?, ?)",
                (user["id"], cat_id),
            )
            following = True
        else:
            conn.execute(
                "DELETE FROM category_follows WHERE user_id = ? AND category_id = ?",
                (user["id"], cat_id),
            )
            following = False
        return {"following": following, "category_id": cat_id}

    return JSONResponse(await run_db_async(_work))


_BASE_POST_SELECT = """
    SELECT ps.*,
           u.username AS author_username,
           pr.display_name AS author_display_name,
           pr.avatar_url AS author_avatar_url,
           pr.is_verified_badge AS author_verified_badge,
           c.name AS category_name, c.slug AS category_slug, c.color AS category_color,
           l.name AS location_name, l.slug AS location_slug, l.district AS location_district,
           l.state AS location_state, l.country AS location_country, l.is_primary_coverage AS location_primary,
           l.latitude AS location_latitude, l.longitude AS location_longitude
    FROM posts ps
    JOIN users u ON u.id = ps.author_id
    JOIN profiles pr ON pr.user_id = u.id
    JOIN categories c ON c.id = ps.category_id
    JOIN locations l ON l.id = ps.location_id
"""


async def list_posts(request: Request):
    qp = request.query_params
    feed = qp.get("feed", "for_you").strip()
    sort = qp.get("sort", "").strip().lower()
    if feed and feed not in {"for_you", "following", "my_locations", "nearby", "trending", "latest"}:
        raise HTTPException(status_code=400, detail="Invalid feed value.")
    if sort and sort not in {"latest", "trending", "popular"}:
        raise HTTPException(status_code=400, detail="Invalid sort value.")

    location_id = qp.get("location_id", "").strip()
    country = qp.get("country", "").strip()
    state = qp.get("state", "").strip()
    city = qp.get("city", "").strip()
    area = qp.get("area", "").strip()
    category_id = qp.get("category_id", "").strip()
    subcategory = qp.get("subcategory", "").strip()
    contributor = (qp.get("contributor") or qp.get("author") or qp.get("username") or "").strip().lstrip("@")
    hashtag = qp.get("hashtag", "").strip().lstrip("#").lower()
    q = qp.get("q", "").strip()
    verification_status = qp.get("verification_status", "").strip()
    if verification_status and verification_status not in VALID_VERIFICATION_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid verification_status filter.")
    norm_media_type = normalize_post_type(qp.get("post_type", ""), qp.get("media_type", ""))
    date_from, date_to = validate_date_range(qp.get("date_from"), qp.get("date_to"))
    limit = parse_int_query(qp.get("limit"), "limit", 20, 1, 50)
    offset = parse_int_query(qp.get("offset"), "offset", 0, 0, 100000)

    def _work(conn):
        viewer = get_current_user(conn, request)
        viewer_id = viewer["id"] if viewer else ""

        where = ["u.is_banned = 0", "u.is_suspended = 0", "ps.visibility <> 'removed'"]
        params: list[Any] = []

        # Respect visibility & user blocks
        if viewer_id:
            where.append(
                """(ps.visibility = 'public' OR ps.author_id = ? OR
                    EXISTS(SELECT 1 FROM followers fl WHERE fl.follower_id = ? AND fl.following_id = ps.author_id))"""
            )
            params.extend([viewer_id, viewer_id])
            where.append(
                """NOT EXISTS(SELECT 1 FROM user_blocks ub
                    WHERE (ub.blocker_id = ? AND ub.blocked_id = ps.author_id)
                       OR (ub.blocker_id = ps.author_id AND ub.blocked_id = ?))"""
            )
            params.extend([viewer_id, viewer_id])
        else:
            where.append("ps.visibility = 'public'")

        apply_location_filters(
            conn,
            where,
            params,
            loc_col="ps.location_id",
            label_col="ps.location_label",
            loc_alias="l",
            location_id=location_id,
            country=country,
            state=state,
            city=city,
            area=area,
        )

        if category_id:
            cat_ids = expand_category_ids(conn, category_id)
            c_ph = ",".join("?" for _ in cat_ids)
            where.append(f"ps.category_id IN ({c_ph})")
            params.extend(cat_ids)

        if subcategory:
            where.append(
                """(LOWER(ps.subcategory) = LOWER(?)
                    OR ps.category_id IN (SELECT id FROM categories WHERE LOWER(id) = LOWER(?) OR LOWER(slug) = LOWER(?) OR LOWER(name) = LOWER(?)))"""
            )
            params.extend([subcategory, subcategory, subcategory, subcategory])

        if contributor:
            like_c = f"%{contributor}%"
            where.append("ps.is_anonymous = 0 AND (LOWER(u.username) = LOWER(?) OR u.username LIKE ? OR pr.display_name LIKE ?)")
            params.extend([contributor, like_c, like_c])

        if verification_status:
            where.append("ps.verification_status = ?")
            params.append(verification_status)

        if norm_media_type == "text":
            where.append("NOT EXISTS(SELECT 1 FROM post_media pm WHERE pm.post_id = ps.id)")
        elif norm_media_type in {"image", "video"}:
            where.append("EXISTS(SELECT 1 FROM post_media pm WHERE pm.post_id = ps.id AND pm.media_type = ?)")
            params.append(norm_media_type)

        if hashtag:
            where.append(
                """EXISTS(SELECT 1 FROM post_hashtags ph JOIN hashtags h ON h.id = ph.hashtag_id
                   WHERE ph.post_id = ps.id AND h.tag = ?)"""
            )
            params.append(hashtag)

        if date_from:
            where.append("ps.created_at >= ?")
            params.append(f"{date_from}T00:00:00Z" if len(date_from) == 10 else date_from)
        if date_to:
            where.append("ps.created_at <= ?")
            params.append(f"{date_to}T23:59:59Z" if len(date_to) == 10 else date_to)

        if q:
            like_q = f"%{q}%"
            like_tag = f"%{q.lstrip('#')}%"
            where.append(
                """(ps.caption LIKE ? OR ps.description LIKE ? OR ps.location_label LIKE ?
                    OR ps.subcategory LIKE ?
                    OR l.name LIKE ? OR l.district LIKE ? OR l.state LIKE ? OR l.country LIKE ?
                    OR c.name LIKE ?
                    OR (ps.is_anonymous = 0 AND (u.username LIKE ? OR pr.display_name LIKE ?))
                    OR EXISTS(SELECT 1 FROM post_hashtags ph JOIN hashtags h ON h.id = ph.hashtag_id
                              WHERE ph.post_id = ps.id AND h.tag LIKE ?))"""
            )
            params.extend([like_q, like_q, like_q, like_q, like_q, like_q, like_q, like_q, like_q, like_q, like_q, like_tag])

        order_params: list[Any] = []
        order_clause = "ps.is_breaking DESC, ps.created_at DESC"
        if feed == "following":
            if not viewer_id:
                return {"posts": [], "has_more": False, "total": 0}
            where.append(
                """(ps.is_anonymous = 0 AND EXISTS(SELECT 1 FROM followers f WHERE f.follower_id = ? AND f.following_id = ps.author_id))"""
            )
            params.append(viewer_id)
            order_clause = "ps.created_at DESC"
        elif feed == "my_locations":
            if not viewer_id:
                return {"posts": [], "has_more": False, "total": 0}
            where.append(
                """EXISTS(SELECT 1 FROM location_follows lf WHERE lf.user_id = ? AND (lf.location_id = ps.location_id OR lf.location_id = l.parent_id))"""
            )
            params.append(viewer_id)
            order_clause = "ps.is_breaking DESC, ps.created_at DESC"
        elif feed == "nearby":
            target_loc = location_id
            if not target_loc and viewer_id:
                pref = conn.execute(
                    "SELECT selected_location_id FROM user_preferences WHERE user_id = ?", (viewer_id,)
                ).fetchone()
                target_loc = pref["selected_location_id"] if pref and pref["selected_location_id"] else "loc-mumbai"
            if not target_loc:
                target_loc = "loc-mumbai"
            loc_ids = _expand_location_ids(conn, target_loc)
            # Include nearby district/primary coverage if small area
            loc_row = conn.execute("SELECT district, parent_id FROM locations WHERE id = ?", (target_loc,)).fetchone()
            if loc_row and loc_row["district"]:
                sibs = conn.execute(
                    "SELECT id FROM locations WHERE district = ? AND is_active = 1", (loc_row["district"],)
                ).fetchall()
                loc_ids = list({*loc_ids, *[s["id"] for s in sibs]})
            placeholders = ",".join("?" for _ in loc_ids)
            where.append(f"ps.location_id IN ({placeholders})")
            params.extend(loc_ids)
            order_clause = "ps.is_breaking DESC, ps.created_at DESC"
        elif feed == "trending":
            order_clause = "(ps.likes_count * 2 + ps.comments_count * 3 + ps.shares_count * 4) DESC, ps.created_at DESC"
        elif feed == "latest":
            order_clause = "ps.created_at DESC"
        elif feed == "for_you":
            if viewer_id:
                # Boost followed users, followed categories (including parent pillars), followed locations, and primary coverage
                followed_cat_ids = expand_followed_category_ids(conn, viewer_id)
                if followed_cat_ids:
                    fcat_ph = ",".join("?" for _ in followed_cat_ids)
                    cat_boost_sql = f"(CASE WHEN ps.category_id IN ({fcat_ph}) THEN 5 ELSE 0 END)"
                else:
                    cat_boost_sql = "0"
                order_clause = f"""(
                    (CASE WHEN ps.is_breaking = 1 THEN 8 ELSE 0 END) +
                    (CASE WHEN ps.is_anonymous = 0 AND EXISTS(SELECT 1 FROM followers f WHERE f.follower_id = ? AND f.following_id = ps.author_id) THEN 6 ELSE 0 END) +
                    {cat_boost_sql} +
                    (CASE WHEN EXISTS(SELECT 1 FROM location_follows lf WHERE lf.user_id = ? AND lf.location_id = ps.location_id) THEN 5 ELSE 0 END) +
                    (CASE WHEN l.is_primary_coverage = 1 THEN 3 ELSE 0 END) +
                    (ps.likes_count * 0.5 + ps.comments_count * 0.8)
                ) DESC, ps.created_at DESC"""
                order_params.extend([viewer_id, *followed_cat_ids, viewer_id])
            else:
                order_clause = "ps.is_breaking DESC, l.is_primary_coverage DESC, (ps.likes_count + ps.comments_count * 2) DESC, ps.created_at DESC"

        if sort == "latest":
            order_clause = "ps.created_at DESC"
            order_params = []
        elif sort in {"popular", "trending"}:
            order_clause = "(ps.likes_count * 2 + ps.comments_count * 3 + ps.shares_count * 4) DESC, ps.created_at DESC"
            order_params = []

        where_sql = " AND ".join(where)
        total = conn.execute(
            f"""
            SELECT COUNT(*) AS c
            FROM posts ps
            JOIN users u ON u.id = ps.author_id
            JOIN profiles pr ON pr.user_id = u.id
            JOIN categories c ON c.id = ps.category_id
            JOIN locations l ON l.id = ps.location_id
            WHERE {where_sql}
            """,
            params,
        ).fetchone()["c"]

        sql = f"{_BASE_POST_SELECT} WHERE {where_sql} ORDER BY {order_clause} LIMIT ? OFFSET ?"
        rows = conn.execute(sql, [*params, *order_params, limit + 1, offset]).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        return {"posts": enrich_posts(conn, rows, viewer), "has_more": has_more, "total": total}

    return JSONResponse(await run_db_async(_work))


async def explore_overview(request: Request):
    selected_loc = request.query_params.get("location_id", "loc-mumbai")

    def _work(conn):
        viewer = get_current_user(conn, request)

        def fetch_posts(extra_where: str, order_by: str, params: tuple = (), lim: int = 8):
            rows = conn.execute(
                f"{_BASE_POST_SELECT} WHERE u.is_banned = 0 AND ps.visibility = 'public' {extra_where} ORDER BY {order_by} LIMIT ?",
                (*params, lim),
            ).fetchall()
            return enrich_posts(conn, rows, viewer)

        trending_posts = fetch_posts(
            "",
            "(ps.likes_count * 2 + ps.comments_count * 3 + ps.shares_count * 4) DESC, ps.created_at DESC",
            (),
            8,
        )
        popular_videos = fetch_posts(
            "AND EXISTS(SELECT 1 FROM post_media pm WHERE pm.post_id = ps.id AND pm.media_type = 'video')",
            "(ps.likes_count + ps.comments_count * 2) DESC, ps.created_at DESC",
            (),
            6,
        )
        popular_photos = fetch_posts(
            "AND EXISTS(SELECT 1 FROM post_media pm WHERE pm.post_id = ps.id AND pm.media_type = 'image')",
            "(ps.likes_count + ps.comments_count * 2) DESC, ps.created_at DESC",
            (),
            6,
        )
        recent_posts = fetch_posts("", "ps.created_at DESC", (), 8)

        # Trending hashtags calculated strictly from genuine post_hashtags + post activity
        trending_hashtags = rows_to_dicts(
            conn.execute(
                """
                SELECT h.tag, COUNT(ph.post_id) AS posts_count,
                       COALESCE(SUM(p.likes_count + p.comments_count), 0) AS engagement
                FROM hashtags h
                JOIN post_hashtags ph ON ph.hashtag_id = h.id
                JOIN posts p ON p.id = ph.post_id
                WHERE p.visibility = 'public'
                GROUP BY h.id
                ORDER BY posts_count DESC, engagement DESC
                LIMIT 12
                """
            ).fetchall()
        )

        trending_categories = rows_to_dicts(
            conn.execute(
                """
                SELECT c.id, c.name, c.slug, c.color, COUNT(p.id) AS posts_count,
                       COALESCE(SUM(p.likes_count + p.comments_count), 0) AS engagement
                FROM categories c
                LEFT JOIN posts p ON p.category_id = c.id AND p.visibility = 'public'
                WHERE c.is_active = 1
                GROUP BY c.id
                ORDER BY engagement DESC, posts_count DESC
                LIMIT 8
                """
            ).fetchall()
        )

        trending_locations = rows_to_dicts(
            conn.execute(
                """
                SELECT l.id, l.name, l.slug, l.district, l.state, l.is_primary_coverage,
                       COUNT(p.id) AS posts_count,
                       COALESCE(SUM(p.likes_count + p.comments_count), 0) AS engagement
                FROM locations l
                LEFT JOIN posts p ON p.location_id = l.id AND p.visibility = 'public'
                WHERE l.is_active = 1
                GROUP BY l.id
                ORDER BY posts_count DESC, engagement DESC, l.is_primary_coverage DESC
                LIMIT 10
                """
            ).fetchall()
        )

        mumbai_ids = _expand_location_ids(conn, "loc-mumbai")
        m_ph = ",".join("?" for _ in mumbai_ids)
        mumbai_posts = fetch_posts(
            f"AND ps.location_id IN ({m_ph})",
            "(ps.likes_count + ps.comments_count * 2) DESC, ps.created_at DESC",
            tuple(mumbai_ids),
            4,
        )
        palghar_posts = fetch_posts(
            "AND l.district = 'Palghar'",
            "(ps.likes_count + ps.comments_count * 2) DESC, ps.created_at DESC",
            (),
            4,
        )
        vasai_virar_posts = fetch_posts(
            "AND ps.location_id IN ('loc-vasai', 'loc-virar', 'loc-nalasopara')",
            "(ps.likes_count + ps.comments_count * 2) DESC, ps.created_at DESC",
            (),
            4,
        )
        near_ids = _expand_location_ids(conn, selected_loc)
        n_ph = ",".join("?" for _ in near_ids)
        nearby_posts = fetch_posts(
            f"AND ps.location_id IN ({n_ph})",
            "(ps.likes_count + ps.comments_count * 2) DESC, ps.created_at DESC",
            tuple(near_ids),
            4,
        )

        return {
            "trending_posts": trending_posts,
            "popular_videos": popular_videos,
            "popular_photos": popular_photos,
            "recent_posts": recent_posts,
            "trending_hashtags": trending_hashtags,
            "trending_categories": trending_categories,
            "trending_locations": trending_locations,
            "spotlights": {
                "mumbai": mumbai_posts,
                "palghar": palghar_posts,
                "vasai_virar": vasai_virar_posts,
                "nearby": nearby_posts,
            },
        }

    return JSONResponse(await run_db_async(_work))


async def create_post(request: Request):
    user = await run_db_async(lambda conn: require_user(conn, request))
    form = await request.form()
    caption = str(form.get("caption", "")).strip()
    description = str(form.get("description", "")).strip()
    category_id = str(form.get("category_id", "")).strip()
    subcategory = str(form.get("subcategory", "")).strip()[:80]
    location_id = str(form.get("location_id", "")).strip()
    location_label = str(form.get("location_label", "")).strip()[:120]
    is_approx = str(form.get("is_approximate_location", "0")).lower() in {"1", "true", "on"}
    is_anonymous = str(form.get("is_anonymous", "0")).lower() in {"1", "true", "on"}
    is_sensitive = str(form.get("is_sensitive", "0")).lower() in {"1", "true", "on"}
    language = str(form.get("language", "en")).strip().lower()
    if language not in {"en", "hi", "mr"}:
        language = "en"
    visibility = str(form.get("visibility", "public")).strip()
    if visibility not in {"public", "followers"}:
        visibility = "public"

    lat_raw = str(form.get("latitude", "")).strip()
    lng_raw = str(form.get("longitude", "")).strip()
    lat = float(lat_raw) if lat_raw else None
    lng = float(lng_raw) if lng_raw else None
    if is_approx and lat is not None and lng is not None:
        lat = round(lat, 2)
        lng = round(lng, 2)

    if not caption or len(caption) > 280:
        raise HTTPException(status_code=400, detail="Caption is required and must be at most 280 characters.")
    if len(description) > 4000:
        raise HTTPException(status_code=400, detail="Description must be at most 4000 characters.")

    files = [f for f in form.getlist("media") if hasattr(f, "filename") and f.filename]
    if len(files) > settings.MAX_MEDIA_PER_POST:
        raise HTTPException(status_code=400, detail=f"Maximum {settings.MAX_MEDIA_PER_POST} media files per post.")

    def _validate(conn):
        cat = conn.execute("SELECT * FROM categories WHERE id = ? AND is_active = 1", (category_id,)).fetchone()
        if not cat:
            raise HTTPException(status_code=400, detail="Please select a valid category.")
        if is_anonymous and not cat["allow_anonymous"]:
            raise HTTPException(
                status_code=400,
                detail=f"Anonymous reporting is not permitted for the '{cat['name']}' category.",
            )
        loc = conn.execute("SELECT * FROM locations WHERE id = ? AND is_active = 1", (location_id,)).fetchone()
        if not loc:
            raise HTTPException(status_code=400, detail="Please select a valid event location.")
        return dict(cat), dict(loc)

    cat, loc = await run_db_async(_validate)

    uploaded_items = []
    for f in files:
        uploaded_items.append(await save_uploaded_media(f))

    extra_tags = str(form.get("hashtags", ""))
    tags = extract_hashtags(f"{caption} {description} {extra_tags}")

    def _insert(conn):
        post_id = new_id()
        now = utc_now_iso()
        final_label = location_label or loc["name"]
        conn.execute(
            """
            INSERT INTO posts (
                id, author_id, caption, description, category_id, subcategory, location_id, location_label,
                is_approximate_location, latitude, longitude, visibility, is_anonymous,
                verification_status, is_sensitive, language, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'community_submitted', ?, ?, ?, ?)
            """,
            (
                post_id, user["id"], caption, description, category_id, subcategory, location_id, final_label,
                int(is_approx), lat, lng, visibility, int(is_anonymous), int(is_sensitive), language, now, now,
            ),
        )

        for idx, item in enumerate(uploaded_items):
            conn.execute(
                """
                INSERT INTO post_media (id, post_id, media_type, file_path, url, thumbnail_url, mime_type, file_size, width, height, sort_order)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id(), post_id, item["media_type"], item["file_path"], item["url"],
                    item["thumbnail_url"], item["mime_type"], item["file_size"], item["width"], item["height"], idx,
                ),
            )

        for tag in tags:
            conn.execute("INSERT OR IGNORE INTO hashtags (id, tag) VALUES (?, ?)", (new_id(), tag))
            hrow = conn.execute("SELECT id FROM hashtags WHERE tag = ?", (tag,)).fetchone()
            conn.execute("INSERT OR IGNORE INTO post_hashtags (post_id, hashtag_id) VALUES (?, ?)", (post_id, hrow["id"]))

        # Notify location & category followers (excluding author, filtering preferences in batch JOIN)
        if visibility == "public":
            loc_followers = conn.execute(
                """
                SELECT lf.user_id
                FROM location_follows lf
                LEFT JOIN user_preferences up ON up.user_id = lf.user_id
                WHERE lf.location_id = ? AND lf.user_id <> ?
                  AND COALESCE(up.notify_location_updates, 1) = 1
                LIMIT 100
                """,
                (location_id, user["id"]),
            ).fetchall()
            for lf in loc_followers:
                create_notification(
                    conn,
                    lf["user_id"],
                    "location_update",
                    f"New update in {loc['name']}",
                    caption[:120],
                    actor_id=None if is_anonymous else user["id"],
                    post_id=post_id,
                    link_url=f"#post/{post_id}",
                    skip_pref_check=True,
                )

            notify_cat_ids = expand_category_ancestors(conn, category_id)
            cat_ph = ",".join("?" for _ in notify_cat_ids)
            cat_followers = conn.execute(
                f"""
                SELECT DISTINCT cf.user_id
                FROM category_follows cf
                LEFT JOIN user_preferences up ON up.user_id = cf.user_id
                WHERE cf.category_id IN ({cat_ph}) AND cf.user_id <> ?
                  AND COALESCE(up.notify_category_updates, 1) = 1
                LIMIT 100
                """,
                (*notify_cat_ids, user["id"]),
            ).fetchall()
            for cf in cat_followers:
                create_notification(
                    conn,
                    cf["user_id"],
                    "category_update",
                    f"New {cat['name']} update",
                    caption[:120],
                    actor_id=None if is_anonymous else user["id"],
                    post_id=post_id,
                    link_url=f"#post/{post_id}",
                    skip_pref_check=True,
                )

        row = conn.execute(f"{_BASE_POST_SELECT} WHERE ps.id = ?", (post_id,)).fetchone()
        return {"post": enrich_posts(conn, [row], user)[0]}

    return JSONResponse(await run_db_async(_insert), status_code=201)


async def get_post(request: Request):
    post_id = request.path_params["post_id"]

    def _work(conn):
        viewer = get_current_user(conn, request)
        row = conn.execute(f"{_BASE_POST_SELECT} WHERE ps.id = ? AND ps.visibility <> 'removed'", (post_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Post not found.")
        if row["visibility"] == "followers":
            if not viewer:
                raise HTTPException(status_code=403, detail="Sign in to view follower-only updates.")
            if viewer["id"] != row["author_id"]:
                is_fol = conn.execute(
                    "SELECT 1 FROM followers WHERE follower_id = ? AND following_id = ?",
                    (viewer["id"], row["author_id"]),
                ).fetchone()
                if not is_fol:
                    raise HTTPException(status_code=403, detail="Only followers can view this post.")
        return {"post": enrich_posts(conn, [row], viewer)[0]}

    return JSONResponse(await run_db_async(_work))


async def update_post(request: Request):
    post_id = request.path_params["post_id"]
    body = await request.json()

    def _work(conn):
        user = require_user(conn, request)
        existing = conn.execute("SELECT * FROM posts WHERE id = ? AND visibility <> 'removed'", (post_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Post not found.")
        if existing["author_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="You can only edit your own posts.")

        caption = str(body.get("caption", existing["caption"])).strip()
        description = str(body.get("description", existing["description"])).strip()
        if not caption or len(caption) > 280:
            raise HTTPException(status_code=400, detail="Caption must be 1-280 characters.")
        category_id = str(body.get("category_id", existing["category_id"])).strip()
        subcategory = str(body.get("subcategory", existing["subcategory"] or "")).strip()[:80]
        location_id = str(body.get("location_id", existing["location_id"])).strip()
        location_label = str(body.get("location_label", existing["location_label"])).strip()[:120]

        cat = conn.execute("SELECT * FROM categories WHERE id = ? AND is_active = 1", (category_id,)).fetchone()
        if not cat:
            raise HTTPException(status_code=400, detail="Invalid category.")
        if existing["is_anonymous"] and not cat["allow_anonymous"]:
            raise HTTPException(
                status_code=400,
                detail=f"Anonymous reporting is not permitted for the '{cat['name']}' category.",
            )
        if not conn.execute("SELECT 1 FROM locations WHERE id = ? AND is_active = 1", (location_id,)).fetchone():
            raise HTTPException(status_code=400, detail="Invalid location.")

        conn.execute(
            """
            UPDATE posts
            SET caption = ?, description = ?, category_id = ?, subcategory = ?, location_id = ?, location_label = ?, updated_at = ?
            WHERE id = ?
            """,
            (caption, description, category_id, subcategory, location_id, location_label, utc_now_iso(), post_id),
        )
        conn.execute("DELETE FROM translations WHERE source_type = 'post' AND source_id = ?", (post_id,))

        # Re-sync hashtags
        conn.execute("DELETE FROM post_hashtags WHERE post_id = ?", (post_id,))
        for tag in extract_hashtags(f"{caption} {description}"):
            conn.execute("INSERT OR IGNORE INTO hashtags (id, tag) VALUES (?, ?)", (new_id(), tag))
            hrow = conn.execute("SELECT id FROM hashtags WHERE tag = ?", (tag,)).fetchone()
            conn.execute("INSERT OR IGNORE INTO post_hashtags (post_id, hashtag_id) VALUES (?, ?)", (post_id, hrow["id"]))

        row = conn.execute(f"{_BASE_POST_SELECT} WHERE ps.id = ?", (post_id,)).fetchone()
        return {"post": enrich_posts(conn, [row], user)[0]}

    return JSONResponse(await run_db_async(_work))


async def delete_post(request: Request):
    post_id = request.path_params["post_id"]

    def _work(conn):
        user = require_user(conn, request)
        existing = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Post not found.")
        if existing["author_id"] != user["id"] and user["role"] not in {"moderator", "admin"}:
            raise HTTPException(status_code=403, detail="You do not have permission to delete this post.")
        media_rows = conn.execute(
            "SELECT file_path, url FROM post_media WHERE post_id = ?",
            (post_id,),
        ).fetchall()
        conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
        files_to_unlink = [
            row["file_path"]
            for row in media_rows
            if not is_media_file_referenced(conn, row["file_path"], row["url"])
        ]
        return files_to_unlink

    files_to_unlink = await run_db_async(_work)
    for file_path in files_to_unlink:
        safe_delete_upload_file(file_path)
    return JSONResponse({"deleted": True, "post_id": post_id})


async def toggle_like(request: Request):
    post_id = request.path_params["post_id"]

    def _work(conn):
        user = require_user(conn, request)
        post = conn.execute("SELECT id, author_id, caption FROM posts WHERE id = ? AND visibility <> 'removed'", (post_id,)).fetchone()
        if not post:
            raise HTTPException(status_code=404, detail="Post not found.")
        if request.method == "POST":
            cur = conn.execute("INSERT OR IGNORE INTO likes (user_id, post_id) VALUES (?, ?)", (user["id"], post_id))
            if cur.rowcount > 0:
                create_notification(
                    conn,
                    post["author_id"],
                    "like",
                    "New like on your post",
                    f"@{user['username']} liked: {post['caption'][:80]}",
                    actor_id=user["id"],
                    post_id=post_id,
                    link_url=f"#post/{post_id}",
                )
            liked = True
        else:
            conn.execute("DELETE FROM likes WHERE user_id = ? AND post_id = ?", (user["id"], post_id))
            liked = False

        cnt = conn.execute("SELECT COUNT(*) AS c FROM likes WHERE post_id = ?", (post_id,)).fetchone()["c"]
        conn.execute("UPDATE posts SET likes_count = ? WHERE id = ?", (cnt, post_id))
        return {"liked": liked, "likes_count": cnt}

    return JSONResponse(await run_db_async(_work))


async def toggle_save(request: Request):
    post_id = request.path_params["post_id"]

    def _work(conn):
        user = require_user(conn, request)
        if not conn.execute("SELECT 1 FROM posts WHERE id = ? AND visibility <> 'removed'", (post_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Post not found.")
        if request.method == "POST":
            conn.execute("INSERT OR IGNORE INTO saved_posts (user_id, post_id) VALUES (?, ?)", (user["id"], post_id))
            saved = True
        else:
            conn.execute("DELETE FROM saved_posts WHERE user_id = ? AND post_id = ?", (user["id"], post_id))
            saved = False
        return {"saved": saved}

    return JSONResponse(await run_db_async(_work))


async def share_post(request: Request):
    post_id = request.path_params["post_id"]

    def _work(conn):
        post = conn.execute("SELECT id, shares_count FROM posts WHERE id = ? AND visibility <> 'removed'", (post_id,)).fetchone()
        if not post:
            raise HTTPException(status_code=404, detail="Post not found.")
        conn.execute("UPDATE posts SET shares_count = shares_count + 1 WHERE id = ?", (post_id,))
        new_cnt = conn.execute("SELECT shares_count FROM posts WHERE id = ?", (post_id,)).fetchone()["shares_count"]
        return {"shares_count": new_cnt, "share_url": f"{settings.BASE_URL}/#post/{post_id}"}

    return JSONResponse(await run_db_async(_work))


async def list_comments(request: Request):
    post_id = request.path_params["post_id"]

    def _work(conn):
        rows = conn.execute(
            """
            SELECT cm.*, u.username AS author_username, pr.display_name AS author_display_name,
                   pr.avatar_url AS author_avatar_url, pr.is_verified_badge AS author_verified_badge
            FROM comments cm
            JOIN users u ON u.id = cm.author_id
            JOIN profiles pr ON pr.user_id = u.id
            WHERE cm.post_id = ? AND cm.is_deleted = 0
            ORDER BY cm.created_at ASC
            """,
            (post_id,),
        ).fetchall()
        comments = []
        by_id: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            d["author_verified_badge"] = bool(d["author_verified_badge"])
            d["replies"] = []
            by_id[d["id"]] = d
        for d in by_id.values():
            pid = d.get("parent_comment_id")
            if pid and pid in by_id:
                by_id[pid]["replies"].append(d)
            else:
                comments.append(d)
        return {"comments": comments}

    return JSONResponse(await run_db_async(_work))


async def create_comment(request: Request):
    post_id = request.path_params["post_id"]
    body_json = await request.json()
    text = str(body_json.get("body", "")).strip()
    parent_id = body_json.get("parent_comment_id")
    if not text or len(text) > 1000:
        raise HTTPException(status_code=400, detail="Comment must be 1-1000 characters.")

    def _work(conn):
        user = require_user(conn, request)
        post = conn.execute("SELECT id, author_id, caption FROM posts WHERE id = ? AND visibility <> 'removed'", (post_id,)).fetchone()
        if not post:
            raise HTTPException(status_code=404, detail="Post not found.")

        parent_author = None
        if parent_id:
            prow = conn.execute(
                "SELECT id, author_id FROM comments WHERE id = ? AND post_id = ? AND is_deleted = 0",
                (parent_id, post_id),
            ).fetchone()
            if not prow:
                raise HTTPException(status_code=404, detail="Parent comment not found.")
            parent_author = prow["author_id"]

        cid = new_id()
        now = utc_now_iso()
        conn.execute(
            "INSERT INTO comments (id, post_id, author_id, parent_comment_id, body, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (cid, post_id, user["id"], parent_id, text, now, now),
        )
        cnt = conn.execute("SELECT COUNT(*) AS c FROM comments WHERE post_id = ? AND is_deleted = 0", (post_id,)).fetchone()["c"]
        conn.execute("UPDATE posts SET comments_count = ? WHERE id = ?", (cnt, post_id))

        if parent_author:
            create_notification(
                conn,
                parent_author,
                "reply",
                "New reply to your comment",
                f"@{user['username']}: {text[:90]}",
                actor_id=user["id"],
                post_id=post_id,
                link_url=f"#post/{post_id}",
            )
        create_notification(
            conn,
            post["author_id"],
            "comment",
            "New comment on your post",
            f"@{user['username']}: {text[:90]}",
            actor_id=user["id"],
            post_id=post_id,
            link_url=f"#post/{post_id}",
        )

        row = conn.execute(
            """
            SELECT cm.*, u.username AS author_username, pr.display_name AS author_display_name,
                   pr.avatar_url AS author_avatar_url, pr.is_verified_badge AS author_verified_badge
            FROM comments cm
            JOIN users u ON u.id = cm.author_id
            JOIN profiles pr ON pr.user_id = u.id
            WHERE cm.id = ?
            """,
            (cid,),
        ).fetchone()
        out = dict(row)
        out["replies"] = []
        return {"comment": out, "comments_count": cnt}

    return JSONResponse(await run_db_async(_work), status_code=201)


async def delete_comment(request: Request):
    comment_id = request.path_params["comment_id"]

    def _work(conn):
        user = require_user(conn, request)
        cm = conn.execute("SELECT * FROM comments WHERE id = ? AND is_deleted = 0", (comment_id,)).fetchone()
        if not cm:
            raise HTTPException(status_code=404, detail="Comment not found.")
        if cm["author_id"] != user["id"] and user["role"] not in {"moderator", "admin"}:
            raise HTTPException(status_code=403, detail="Cannot delete someone else's comment.")
        conn.execute("UPDATE comments SET is_deleted = 1 WHERE id = ? OR parent_comment_id = ?", (comment_id, comment_id))
        cnt = conn.execute("SELECT COUNT(*) AS c FROM comments WHERE post_id = ? AND is_deleted = 0", (cm["post_id"],)).fetchone()["c"]
        conn.execute("UPDATE posts SET comments_count = ? WHERE id = ?", (cnt, cm["post_id"]))
        return {"deleted": True, "comments_count": cnt}

    return JSONResponse(await run_db_async(_work))


async def post_evidence(request: Request):
    post_id = request.path_params["post_id"]
    if request.method == "GET":
        def _get_work(conn):
            rows = conn.execute(
                """
                SELECT vr.*, u.username AS submitter_username, pr.display_name AS submitter_display_name
                FROM verification_records vr
                JOIN users u ON u.id = vr.submitted_by
                JOIN profiles pr ON pr.user_id = u.id
                WHERE vr.post_id = ?
                ORDER BY vr.created_at DESC
                """,
                (post_id,),
            ).fetchall()
            return {"evidence": rows_to_dicts(rows)}

        return JSONResponse(await run_db_async(_get_work))

    await run_db_async(lambda conn: require_user(conn, request))
    ct = (request.headers.get("content-type") or "").lower()
    media_file = None
    if "multipart/form-data" in ct:
        form = await request.form()
        evidence_text = str(form.get("evidence_text", "")).strip()
        evidence_url = str(form.get("evidence_url", "")).strip()
        record_type = str(form.get("record_type", "evidence")).strip()
        media_file = form.get("media")
    elif "application/json" in ct:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON request body.")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object.")
        evidence_text = str(body.get("evidence_text", "")).strip()
        evidence_url = str(body.get("evidence_url", "")).strip()
        record_type = str(body.get("record_type", "evidence")).strip()
    else:
        raise HTTPException(
            status_code=415,
            detail="Unsupported Content-Type. Use application/json or multipart/form-data.",
        )

    if record_type not in {"evidence", "correction"}:
        record_type = "evidence"
    if not evidence_text or len(evidence_text) > 1500:
        raise HTTPException(status_code=400, detail="Supporting evidence or correction description (1-1500 chars) is required.")
    if evidence_url and not (evidence_url.startswith("https://") or evidence_url.startswith("http://")):
        raise HTTPException(status_code=400, detail="Evidence URL must start with http:// or https://.")

    await run_db_async(
        lambda conn: None if conn.execute("SELECT 1 FROM posts WHERE id = ?", (post_id,)).fetchone() else (_ for _ in ()).throw(HTTPException(status_code=404, detail="Post not found."))
    )

    media_url = ""
    media_type = ""
    if media_file and hasattr(media_file, "filename") and media_file.filename:
        saved = await save_uploaded_media(media_file)
        media_url = saved["url"]
        media_type = saved["media_type"]

    def _insert_ev(conn):
        user = require_user(conn, request)
        if not conn.execute("SELECT 1 FROM posts WHERE id = ?", (post_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Post not found.")
        eid = new_id()
        conn.execute(
            """
            INSERT INTO verification_records (id, post_id, submitted_by, evidence_text, evidence_url, record_type, media_url, media_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (eid, post_id, user["id"], evidence_text, evidence_url, record_type, media_url, media_type),
        )
        if record_type == "correction":
            conn.execute(
                "UPDATE posts SET verification_status = 'under_review', updated_at = ? WHERE id = ? AND verification_status = 'community_submitted'",
                (utc_now_iso(), post_id),
            )
        return {"id": eid, "submitted": True, "record_type": record_type, "media_url": media_url}

    return JSONResponse(await run_db_async(_insert_ev), status_code=201)


async def my_followed_locations(request: Request):
    def _work(conn):
        user = require_user(conn, request)
        rows = conn.execute(
            """
            SELECT l.*,
                   (SELECT COUNT(*) FROM posts p WHERE p.location_id = l.id AND p.visibility = 'public') AS posts_count,
                   (SELECT COUNT(*) FROM civic_issues ci WHERE ci.location_id = l.id AND ci.is_removed = 0) AS issues_count
            FROM location_follows lf
            JOIN locations l ON l.id = lf.location_id
            WHERE lf.user_id = ? AND l.is_active = 1
            ORDER BY l.is_primary_coverage DESC, l.display_order ASC
            """,
            (user["id"],),
        ).fetchall()
        return {"locations": rows_to_dicts(rows)}

    return JSONResponse(await run_db_async(_work))


async def map_posts(request: Request):
    qp = request.query_params
    category_id = qp.get("category_id", "").strip()
    location_id = qp.get("location_id", "").strip()
    country = qp.get("country", "").strip()
    state = qp.get("state", "").strip()
    city = qp.get("city", "").strip()
    area = qp.get("area", "").strip()
    q = qp.get("q", "").strip()
    hours = qp.get("hours", "").strip()
    verification_status = qp.get("verification_status", "").strip()
    if hours and hours not in {"6", "24", "72", "168"}:
        raise HTTPException(status_code=400, detail="Invalid hours filter. Use 6, 24, 72, or 168.")
    if verification_status and verification_status not in VALID_VERIFICATION_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid verification_status filter.")
    norm_media_type = normalize_post_type(qp.get("post_type", ""), qp.get("media_type", ""))

    def _work(conn):
        viewer = get_current_user(conn, request)
        where = ["u.is_banned = 0", "u.is_suspended = 0", "ps.visibility = 'public'"]
        params: list[Any] = []
        if category_id:
            cat_ids = expand_category_ids(conn, category_id)
            where.append(f"ps.category_id IN ({','.join('?' for _ in cat_ids)})")
            params.extend(cat_ids)
        apply_location_filters(
            conn,
            where,
            params,
            loc_col="ps.location_id",
            label_col="ps.location_label",
            loc_alias="l",
            location_id=location_id,
            country=country,
            state=state,
            city=city,
            area=area,
        )
        if q:
            like_q = f"%{q}%"
            where.append("(ps.caption LIKE ? OR ps.location_label LIKE ? OR l.name LIKE ? OR l.district LIKE ?)")
            params.extend([like_q, like_q, like_q, like_q])
        if hours in {"6", "24", "72", "168"}:
            where.append(f"ps.created_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-{int(hours)} hours')")
        if verification_status:
            where.append("ps.verification_status = ?")
            params.append(verification_status)
        if norm_media_type == "text":
            where.append("NOT EXISTS(SELECT 1 FROM post_media pm WHERE pm.post_id = ps.id)")
        elif norm_media_type in {"image", "video"}:
            where.append("EXISTS(SELECT 1 FROM post_media pm WHERE pm.post_id = ps.id AND pm.media_type = ?)")
            params.append(norm_media_type)

        rows = conn.execute(
            f"{_BASE_POST_SELECT} WHERE {' AND '.join(where)} ORDER BY ps.is_breaking DESC, ps.created_at DESC LIMIT 80",
            params,
        ).fetchall()
        return {"posts": enrich_posts(conn, rows, viewer)}

    return JSONResponse(await run_db_async(_work))


post_routes = [
    Route("/api/locations", list_locations, methods=["GET"]),
    Route("/api/locations/following", my_followed_locations, methods=["GET"]),
    Route("/api/locations/nearest", nearest_location, methods=["GET"]),
    Route("/api/locations/{location_id}/follow", follow_location, methods=["POST", "DELETE"]),
    Route("/api/categories", list_categories, methods=["GET"]),
    Route("/api/categories/{category_id}/follow", follow_category, methods=["POST", "DELETE"]),
    Route("/api/map/posts", map_posts, methods=["GET"]),
    Route("/api/posts", list_posts, methods=["GET"]),
    Route("/api/posts", create_post, methods=["POST"]),
    Route("/api/explore", explore_overview, methods=["GET"]),
    Route("/api/posts/{post_id}", get_post, methods=["GET"]),
    Route("/api/posts/{post_id}", update_post, methods=["PUT"]),
    Route("/api/posts/{post_id}", delete_post, methods=["DELETE"]),
    Route("/api/posts/{post_id}/like", toggle_like, methods=["POST", "DELETE"]),
    Route("/api/posts/{post_id}/save", toggle_save, methods=["POST", "DELETE"]),
    Route("/api/posts/{post_id}/share", share_post, methods=["POST"]),
    Route("/api/posts/{post_id}/comments", list_comments, methods=["GET"]),
    Route("/api/posts/{post_id}/comments", create_comment, methods=["POST"]),
    Route("/api/comments/{comment_id}", delete_comment, methods=["DELETE"]),
    Route("/api/posts/{post_id}/evidence", post_evidence, methods=["GET", "POST"]),
]
