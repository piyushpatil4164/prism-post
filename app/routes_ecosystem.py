import asyncio
import json
import re
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.database import db_session, new_id, rows_to_dicts, run_db_async
from app.security import get_client_ip, get_current_user, is_rate_limit_enabled, rate_limiter, require_role, require_user, utc_now_iso
from app.services_ai import (
    AI_SUMMARY_DISCLAIMER,
    MAX_STORY_QUESTION_CHARS,
    SUPPORTED_SOURCE_LANGUAGES,
    SUPPORTED_TARGET_LANGUAGES,
    compute_story_content_hash,
    compute_translation_content_hash,
    detect_duplicate_reports,
    generate_story_answer_payload,
    generate_story_summary_payload,
    generate_translation,
    is_ai_enabled,
    parse_cached_source_links,
    suggest_category,
)
from app.utils import (
    VALID_VERIFICATION_STATUSES,
    apply_location_filters,
    create_notification,
    enrich_posts,
    expand_category_ids,
    normalize_post_type,
    parse_int_query,
    save_uploaded_media,
    validate_date_range,
)


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return s or new_id()[:8]


# ---------------- LIVE STORIES (DEVELOPING NEWS) ---------------- #

async def list_or_create_stories(request: Request):
    if request.method == "GET":
        qp = request.query_params
        loc_id = qp.get("location_id", "").strip()
        cat_id = qp.get("category_id", "").strip()
        status = qp.get("status", "").strip()
        q = qp.get("q", "").strip()
        saved_only = qp.get("saved") == "1"
        def _get_stories(conn):
            viewer = get_current_user(conn, request)
            viewer_id = viewer["id"] if viewer else ""
            where = ["ls.is_removed = 0"]
            params: list[Any] = [viewer_id, viewer_id]
            if loc_id:
                where.append("(ls.location_id = ? OR l.parent_id = ?)")
                params.extend([loc_id, loc_id])
            if cat_id:
                cat_ids = expand_category_ids(conn, cat_id)
                where.append(f"ls.category_id IN ({','.join('?' for _ in cat_ids)})")
                params.extend(cat_ids)
            if status in {"developing", "monitoring", "resolved", "archived"}:
                where.append("ls.status = ?")
                params.append(status)
            if q:
                like_q = f"%{q}%"
                where.append("(ls.title LIKE ? OR ls.summary LIKE ? OR l.name LIKE ?)")
                params.extend([like_q, like_q, like_q])
            if saved_only:
                if not viewer_id:
                    return {"stories": []}
                where.append("EXISTS(SELECT 1 FROM saved_stories ss2 WHERE ss2.story_id = ls.id AND ss2.user_id = ?)")
                params.append(viewer_id)

            rows = conn.execute(
                f"""
                SELECT ls.*, c.name AS category_name, c.color AS category_color,
                       l.name AS location_name, l.district AS location_district,
                       u.username AS creator_username, p.display_name AS creator_display_name,
                       EXISTS(SELECT 1 FROM story_follows sf WHERE sf.story_id = ls.id AND sf.user_id = ?) AS is_following,
                       EXISTS(SELECT 1 FROM saved_stories ss WHERE ss.story_id = ls.id AND ss.user_id = ?) AS is_saved
                FROM live_stories ls
                JOIN categories c ON c.id = ls.category_id
                JOIN locations l ON l.id = ls.location_id
                JOIN users u ON u.id = ls.created_by
                JOIN profiles p ON p.user_id = u.id
                WHERE {' AND '.join(where)}
                ORDER BY ls.is_breaking DESC, ls.updated_at DESC
                LIMIT 40
                """,
                params,
            ).fetchall()
            stories = []
            for r in rows:
                d = dict(r)
                d["is_following"] = bool(d["is_following"])
                d["is_saved"] = bool(d["is_saved"])
                d["is_breaking"] = bool(d["is_breaking"])
                stories.append(d)
            return {"stories": stories}

        return JSONResponse(await run_db_async(_get_stories))

    # POST create live story (optionally from existing post_id)
    body = await request.json()
    title = str(body.get("title", "")).strip()
    summary = str(body.get("summary", "")).strip()
    category_id = str(body.get("category_id", "")).strip()
    location_id = str(body.get("location_id", "")).strip()
    post_id = body.get("post_id")

    with db_session() as conn:
        user = require_user(conn, request)
        seed_post = None
        if post_id:
            seed_post = conn.execute("SELECT * FROM posts WHERE id = ? AND visibility <> 'removed'", (post_id,)).fetchone()
            if not seed_post:
                raise HTTPException(status_code=404, detail="Source post not found.")
            title = title or seed_post["caption"]
            summary = summary or seed_post["description"] or seed_post["caption"]
            category_id = category_id or seed_post["category_id"]
            location_id = location_id or seed_post["location_id"]

        if not title or len(title) > 200:
            raise HTTPException(status_code=400, detail="Story title (1-200 chars) is required.")
        if not conn.execute("SELECT 1 FROM categories WHERE id = ?", (category_id,)).fetchone():
            raise HTTPException(status_code=400, detail="Invalid category.")
        if not conn.execute("SELECT 1 FROM locations WHERE id = ?", (location_id,)).fetchone():
            raise HTTPException(status_code=400, detail="Invalid location.")

        # Duplicate check unless force_create=True
        if not body.get("force_create"):
            dup_check = detect_duplicate_reports(conn, title, summary, location_id, category_id)
            if dup_check["matching_stories"]:
                return JSONResponse(
                    {
                        "duplicate_warning": True,
                        "message": "A similar developing story already exists in this area. Consider adding an update to it instead.",
                        "matching_stories": dup_check["matching_stories"],
                    },
                    status_code=409,
                )

        sid = new_id()
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO live_stories (id, title, summary, category_id, location_id, created_by, status, updates_count, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'developing', ?, ?, ?)
            """,
            (sid, title, summary[:1500], category_id, location_id, user["id"], 1 if seed_post else 0, now, now),
        )
        conn.execute("INSERT OR IGNORE INTO story_follows (user_id, story_id) VALUES (?, ?)", (user["id"], sid))
        conn.execute("UPDATE live_stories SET followers_count = 1 WHERE id = ?", (sid,))

        if seed_post:
            media_row = conn.execute("SELECT url, media_type FROM post_media WHERE post_id = ? ORDER BY sort_order ASC LIMIT 1", (seed_post["id"],)).fetchone()
            conn.execute(
                """
                INSERT INTO story_updates (id, story_id, post_id, contributor_id, update_type, headline, body, media_url, media_type, verification_status, created_at)
                VALUES (?, ?, ?, ?, 'report', ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id(), sid, seed_post["id"], seed_post["author_id"], seed_post["caption"],
                    seed_post["description"], media_row["url"] if media_row else "",
                    media_row["media_type"] if media_row else "", seed_post["verification_status"], now,
                ),
            )
            conn.execute("UPDATE posts SET story_id = ? WHERE id = ?", (sid, seed_post["id"]))

        return JSONResponse({"story_id": sid}, status_code=201)


async def get_story_detail(request: Request):
    sid = request.path_params["story_id"]

    def _work(conn):
        viewer = get_current_user(conn, request)
        viewer_id = viewer["id"] if viewer else ""
        row = conn.execute(
            """
            SELECT ls.*, c.name AS category_name, c.color AS category_color,
                   l.name AS location_name, l.district AS location_district,
                   u.username AS creator_username, p.display_name AS creator_display_name,
                   EXISTS(SELECT 1 FROM story_follows sf WHERE sf.story_id = ls.id AND sf.user_id = ?) AS is_following,
                   EXISTS(SELECT 1 FROM saved_stories ss WHERE ss.story_id = ls.id AND ss.user_id = ?) AS is_saved
            FROM live_stories ls
            JOIN categories c ON c.id = ls.category_id
            JOIN locations l ON l.id = ls.location_id
            JOIN users u ON u.id = ls.created_by
            JOIN profiles p ON p.user_id = u.id
            WHERE ls.id = ? AND ls.is_removed = 0
            """,
            (viewer_id, viewer_id, sid),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Live story not found.")

        updates = rows_to_dicts(
            conn.execute(
                """
                SELECT su.*, u.username AS contributor_username, p.display_name AS contributor_display_name,
                       p.is_verified_badge AS contributor_verified_badge
                FROM story_updates su
                JOIN users u ON u.id = su.contributor_id
                JOIN profiles p ON p.user_id = u.id
                WHERE su.story_id = ? AND su.is_removed = 0
                ORDER BY su.created_at ASC
                """,
                (sid,),
            ).fetchall()
        )
        story = dict(row)
        story["is_following"] = bool(story["is_following"])
        story["is_saved"] = bool(story["is_saved"])
        story["is_breaking"] = bool(story["is_breaking"])
        return {"story": story, "updates": updates}

    return JSONResponse(await run_db_async(_work))


async def add_story_update(request: Request):
    sid = request.path_params["story_id"]
    ct = (request.headers.get("content-type") or "").lower()
    media_url = ""
    media_type = ""
    if "multipart/form-data" in ct:
        form = await request.form()
        headline = str(form.get("headline", "")).strip()
        body_text = str(form.get("body", "")).strip()
        update_type = str(form.get("update_type", "observation")).strip()
        post_id = str(form.get("post_id", "")).strip() or None
        media_file = form.get("media")
        if media_file and hasattr(media_file, "filename") and media_file.filename:
            saved = await save_uploaded_media(media_file)
            media_url = saved["url"]
            media_type = saved["media_type"]
    else:
        body = await request.json()
        headline = str(body.get("headline", "")).strip()
        body_text = str(body.get("body", "")).strip()
        update_type = str(body.get("update_type", "observation")).strip()
        post_id = body.get("post_id")

    if update_type not in {"report", "photo", "video", "traffic", "observation", "official"}:
        update_type = "observation"
    if not headline or len(headline) > 240:
        raise HTTPException(status_code=400, detail="Update headline (1-240 chars) is required.")

    with db_session() as conn:
        user = require_user(conn, request)
        story = conn.execute("SELECT * FROM live_stories WHERE id = ? AND is_removed = 0", (sid,)).fetchone()
        if not story:
            raise HTTPException(status_code=404, detail="Live story not found.")

        if update_type == "official" and user["role"] not in {"moderator", "admin"}:
            raise HTTPException(status_code=403, detail="Only moderators or administrators can mark an update as an official announcement.")

        uid = new_id()
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO story_updates (id, story_id, post_id, contributor_id, update_type, headline, body, media_url, media_type, verification_status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'community_submitted', ?)
            """,
            (uid, sid, post_id, user["id"], update_type, headline, body_text[:2500], media_url, media_type, now),
        )
        cnt = conn.execute("SELECT COUNT(*) AS c FROM story_updates WHERE story_id = ? AND is_removed = 0", (sid,)).fetchone()["c"]
        conn.execute("UPDATE live_stories SET updates_count = ?, updated_at = ? WHERE id = ?", (cnt, now, sid))

        followers = conn.execute("SELECT user_id FROM story_follows WHERE story_id = ? AND user_id <> ?", (sid, user["id"])).fetchall()
        for f in followers:
            create_notification(
                conn,
                f["user_id"],
                "story_update",
                f"Live Story Update: {story['title'][:60]}",
                headline[:120],
                actor_id=user["id"],
                link_url=f"#stories/{sid}",
            )
        return JSONResponse({"update_id": uid, "updates_count": cnt}, status_code=201)


async def toggle_story_follow(request: Request):
    sid = request.path_params["story_id"]
    with db_session() as conn:
        user = require_user(conn, request)
        if not conn.execute("SELECT 1 FROM live_stories WHERE id = ?", (sid,)).fetchone():
            raise HTTPException(status_code=404, detail="Story not found.")
        if request.method == "POST":
            conn.execute("INSERT OR IGNORE INTO story_follows (user_id, story_id) VALUES (?, ?)", (user["id"], sid))
            following = True
        else:
            conn.execute("DELETE FROM story_follows WHERE user_id = ? AND story_id = ?", (user["id"], sid))
            following = False
        cnt = conn.execute("SELECT COUNT(*) AS c FROM story_follows WHERE story_id = ?", (sid,)).fetchone()["c"]
        conn.execute("UPDATE live_stories SET followers_count = ? WHERE id = ?", (cnt, sid))
        return JSONResponse({"following": following, "followers_count": cnt})


async def toggle_story_save(request: Request):
    sid = request.path_params["story_id"]
    with db_session() as conn:
        user = require_user(conn, request)
        if request.method == "POST":
            conn.execute("INSERT OR IGNORE INTO saved_stories (user_id, story_id) VALUES (?, ?)", (user["id"], sid))
            return JSONResponse({"saved": True})
        conn.execute("DELETE FROM saved_stories WHERE user_id = ? AND story_id = ?", (user["id"], sid))
        return JSONResponse({"saved": False})


_story_summary_locks: dict[tuple[str, str], asyncio.Lock] = {}


def _get_story_summary_lock(story_id: str, language: str) -> asyncio.Lock:
    if len(_story_summary_locks) > 512:
        stale = [k for k, lk in _story_summary_locks.items() if not lk.locked()]
        for k in stale:
            _story_summary_locks.pop(k, None)
    key = (story_id, language)
    lock = _story_summary_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _story_summary_locks[key] = lock
    return lock


async def _parse_optional_json_object(request: Request, allow_empty: bool = False) -> dict[str, Any]:
    raw_body = await request.body()
    if not raw_body or not raw_body.strip():
        if allow_empty:
            return {}
        raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
    try:
        parsed = json.loads(raw_body)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON request body.")
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
    return parsed


def _check_story_ai_rate_limit(
    request: Request,
    viewer_id: str | None,
    anon_prefix: str,
    anon_limit: int,
    user_prefix: str,
    user_limit: int,
) -> JSONResponse | None:
    if not is_rate_limit_enabled():
        return None
    if viewer_id:
        allowed, retry_after = rate_limiter.check(f"{user_prefix}:{viewer_id}", limit=user_limit, window_seconds=60)
    else:
        client_ip = get_client_ip(request)
        allowed, retry_after = rate_limiter.check(f"{anon_prefix}:{client_ip}", limit=anon_limit, window_seconds=60)
    if not allowed:
        return JSONResponse(
            {"detail": "AI assistant rate limit exceeded. Please wait before sending more requests."},
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    return None


def _load_story_summary_state(conn: Any, request: Request, story_id: str, lang: str) -> dict[str, Any]:
    viewer = get_current_user(conn, request)
    story = conn.execute(
        """
        SELECT ls.*, l.name AS location_name, c.name AS category_name
        FROM live_stories ls
        JOIN locations l ON l.id = ls.location_id
        JOIN categories c ON c.id = ls.category_id
        WHERE ls.id = ? AND ls.is_removed = 0
        """,
        (story_id,),
    ).fetchone()
    if not story:
        raise HTTPException(status_code=404, detail="Story not found")

    updates = rows_to_dicts(
        conn.execute(
            """
            SELECT su.id, su.post_id, su.update_type, su.headline, su.body, su.verification_status, su.created_at
            FROM story_updates su
            WHERE su.story_id = ? AND su.is_removed = 0
            ORDER BY su.created_at ASC
            """,
            (story_id,),
        ).fetchall()
    )
    story_dict = dict(story)
    ai_ok = is_ai_enabled(conn)
    content_hash = compute_story_content_hash(story_dict, updates, ai_enabled=ai_ok)
    cached_row = conn.execute(
        "SELECT * FROM ai_summaries WHERE target_type = 'story' AND target_id = ? AND language = ?",
        (story_id, lang),
    ).fetchone()

    cached_payload = None
    if cached_row and cached_row["content_hash"] == content_hash:
        cached_payload = {
            "summary": cached_row["summary_text"],
            "provider": cached_row["provider"],
            "ai_disclaimer": AI_SUMMARY_DISCLAIMER,
            "source_links": parse_cached_source_links(cached_row["source_links_json"]),
            "cached": True,
        }

    return {
        "viewer_id": viewer["id"] if viewer else None,
        "ai_enabled": ai_ok,
        "story": story_dict,
        "updates": updates,
        "content_hash": content_hash,
        "cached": cached_payload,
    }


async def story_ai_summary(request: Request):
    sid = request.path_params["story_id"]
    body = await _parse_optional_json_object(request, allow_empty=True)
    raw_lang = body.get("language", "en")
    if not isinstance(raw_lang, str):
        raise HTTPException(status_code=400, detail="Language must be a string.")
    lang = raw_lang.strip().lower() or "en"
    if lang not in {"en", "hi", "mr"}:
        raise HTTPException(status_code=400, detail="Unsupported language. Supported: en, hi, mr.")

    state = await run_db_async(_load_story_summary_state, request, sid, lang)
    if state["cached"] is not None:
        return JSONResponse(state["cached"])

    lock = _get_story_summary_lock(sid, lang)
    async with lock:
        # Re-check cache after acquiring per-(story, language) lock to avoid duplicate LLM calls
        state = await run_db_async(_load_story_summary_state, request, sid, lang)
        if state["cached"] is not None:
            return JSONResponse(state["cached"])

        limited = _check_story_ai_rate_limit(
            request,
            state["viewer_id"],
            anon_prefix="story_ai_sum_anon",
            anon_limit=6,
            user_prefix="story_ai_sum_user",
            user_limit=12,
        )
        if limited is not None:
            return limited

        summary_text, provider, source_links = await generate_story_summary_payload(
            state["story"], state["updates"], lang, ai_enabled=state["ai_enabled"]
        )
        content_hash = state["content_hash"]

        def _save_summary(conn: Any) -> dict[str, Any]:
            conn.execute(
                """
                INSERT INTO ai_summaries (
                    id, target_type, target_id, language, summary_text, source_links_json, provider, content_hash
                ) VALUES (?, 'story', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_type, target_id, language) DO UPDATE SET
                    summary_text = excluded.summary_text,
                    source_links_json = excluded.source_links_json,
                    provider = excluded.provider,
                    content_hash = excluded.content_hash,
                    created_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                """,
                (new_id(), sid, lang, summary_text, json.dumps(source_links), provider, content_hash),
            )
            return {
                "summary": summary_text,
                "provider": provider,
                "ai_disclaimer": AI_SUMMARY_DISCLAIMER,
                "source_links": source_links,
                "cached": False,
            }

        return JSONResponse(await run_db_async(_save_summary))


async def story_ai_ask(request: Request):
    sid = request.path_params["story_id"]
    body = await _parse_optional_json_object(request, allow_empty=False)
    raw_question = body.get("question")
    if not isinstance(raw_question, str):
        raise HTTPException(status_code=400, detail="Question must be a non-empty text string.")
    question = raw_question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="Please enter a question.")
    if len(question) > MAX_STORY_QUESTION_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"Question must be at most {MAX_STORY_QUESTION_CHARS} characters.",
        )

    def _load_ask_context(conn: Any) -> dict[str, Any]:
        viewer = get_current_user(conn, request)
        if not conn.execute("SELECT 1 FROM live_stories WHERE id = ? AND is_removed = 0", (sid,)).fetchone():
            raise HTTPException(status_code=404, detail="Story not found.")
        rows = conn.execute(
            """
            SELECT id, post_id, update_type, headline, body, verification_status, created_at
            FROM story_updates
            WHERE story_id = ? AND is_removed = 0
            ORDER BY created_at DESC
            LIMIT 40
            """,
            (sid,),
        ).fetchall()
        updates = list(reversed(rows_to_dicts(rows)))
        return {
            "viewer_id": viewer["id"] if viewer else None,
            "ai_enabled": is_ai_enabled(conn),
            "updates": updates,
        }

    ctx = await run_db_async(_load_ask_context)
    limited = _check_story_ai_rate_limit(
        request,
        ctx["viewer_id"],
        anon_prefix="story_ai_ask_anon",
        anon_limit=6,
        user_prefix="story_ai_ask_user",
        user_limit=15,
    )
    if limited is not None:
        return limited

    res = await generate_story_answer_payload(ctx["updates"], question, ai_enabled=ctx["ai_enabled"])
    return JSONResponse(res)


# ---------------- PRISM PULSE (LIVE COMMUNITY DASHBOARD) ---------------- #

async def prism_pulse(request: Request):
    selected_loc = request.query_params.get("location_id", "loc-mumbai").strip()

    def _work(conn):
        viewer = get_current_user(conn, request)

        base_sql = """
            SELECT ps.*, u.username AS author_username, pr.display_name AS author_display_name,
                   pr.avatar_url AS author_avatar_url, pr.is_verified_badge AS author_verified_badge,
                   c.name AS category_name, c.slug AS category_slug, c.color AS category_color,
                   l.name AS location_name, l.slug AS location_slug, l.district AS location_district,
                   l.state AS location_state, l.country AS location_country,
                   l.latitude AS location_latitude, l.longitude AS location_longitude
            FROM posts ps
            JOIN users u ON u.id = ps.author_id
            JOIN profiles pr ON pr.user_id = u.id
            JOIN categories c ON c.id = ps.category_id
            JOIN locations l ON l.id = ps.location_id
            WHERE u.is_banned = 0 AND ps.visibility = 'public'
        """

        mumbai_pulse = enrich_posts(
            conn,
            conn.execute(f"{base_sql} AND (l.id = 'loc-mumbai' OR l.parent_id = 'loc-mumbai') ORDER BY ps.created_at DESC LIMIT 5").fetchall(),
            viewer,
        )
        palghar_pulse = enrich_posts(
            conn,
            conn.execute(f"{base_sql} AND l.district = 'Palghar' ORDER BY ps.created_at DESC LIMIT 5").fetchall(),
            viewer,
        )
        nearby_pulse = enrich_posts(
            conn,
            conn.execute(
                f"{base_sql} AND (l.id = ? OR l.parent_id = ?) ORDER BY ps.created_at DESC LIMIT 5",
                (selected_loc, selected_loc),
            ).fetchall(),
            viewer,
        )
        global_pulse = enrich_posts(
            conn,
            conn.execute(f"{base_sql} ORDER BY (ps.likes_count * 2 + ps.comments_count * 3 + ps.shares_count * 4) DESC, ps.created_at DESC LIMIT 5").fetchall(),
            viewer,
        )

        stories = rows_to_dicts(
            conn.execute(
                """
                SELECT ls.*, l.name AS location_name, c.name AS category_name
                FROM live_stories ls
                JOIN locations l ON l.id = ls.location_id
                JOIN categories c ON c.id = ls.category_id
                WHERE ls.is_removed = 0
                ORDER BY ls.is_breaking DESC, ls.updated_at DESC
                LIMIT 6
                """
            ).fetchall()
        )
        civic_issues = rows_to_dicts(
            conn.execute(
                """
                SELECT ci.*, l.name AS location_name
                FROM civic_issues ci
                JOIN locations l ON l.id = ci.location_id
                WHERE ci.is_removed = 0 AND ci.status <> 'resolved'
                ORDER BY ci.support_count DESC, ci.created_at DESC
                LIMIT 6
                """
            ).fetchall()
        )
        upcoming_events = rows_to_dicts(
            conn.execute(
                """
                SELECT e.*, l.name AS location_name, c.name AS category_name
                FROM events e
                JOIN locations l ON l.id = e.location_id
                JOIN categories c ON c.id = e.category_id
                WHERE e.moderation_status = 'approved'
                ORDER BY e.starts_at ASC
                LIMIT 6
                """
            ).fetchall()
        )
        trending_topics = rows_to_dicts(
            conn.execute(
                """
                SELECT h.tag, COUNT(ph.post_id) AS posts_count
                FROM hashtags h
                JOIN post_hashtags ph ON ph.hashtag_id = h.id
                JOIN posts p ON p.id = ph.post_id
                WHERE p.visibility = 'public'
                GROUP BY h.id
                ORDER BY posts_count DESC
                LIMIT 10
                """
            ).fetchall()
        )
        trending_locations = rows_to_dicts(
            conn.execute(
                """
                SELECT l.id, l.name, l.district, COUNT(p.id) AS posts_count
                FROM locations l
                JOIN posts p ON p.location_id = l.id AND p.visibility = 'public'
                GROUP BY l.id
                ORDER BY posts_count DESC
                LIMIT 8
                """
            ).fetchall()
        )
        followed_updates = []
        if viewer:
            followed_updates = enrich_posts(
                conn,
                conn.execute(
                    f"""{base_sql} AND EXISTS(
                        SELECT 1 FROM location_follows lf WHERE lf.user_id = ? AND (lf.location_id = ps.location_id OR lf.location_id = l.parent_id)
                    ) ORDER BY ps.created_at DESC LIMIT 6""",
                    (viewer["id"],),
                ).fetchall(),
                viewer,
            )

        return {
            "mumbai_pulse": mumbai_pulse,
            "palghar_pulse": palghar_pulse,
            "nearby_pulse": nearby_pulse,
            "global_pulse": global_pulse,
            "developing_stories": stories,
            "civic_issues": civic_issues,
            "upcoming_events": upcoming_events,
            "trending_topics": trending_topics,
            "trending_locations": trending_locations,
            "followed_updates": followed_updates,
        }

    return JSONResponse(await run_db_async(_work))


# ---------------- COMMUNITY GROUPS ---------------- #

async def list_or_create_groups(request: Request):
    if request.method == "GET":
        qp = request.query_params
        q = qp.get("q", "").strip()
        loc_id = qp.get("location_id", "").strip()
        mine = qp.get("mine") == "1"
        def _get_groups(conn):
            viewer = get_current_user(conn, request)
            viewer_id = viewer["id"] if viewer else ""
            where = ["g.is_removed = 0"]
            params: list[Any] = [viewer_id]
            if q:
                like_q = f"%{q}%"
                where.append("(g.name LIKE ? OR g.description LIKE ?)")
                params.extend([like_q, like_q])
            if loc_id:
                where.append("g.location_id = ?")
                params.append(loc_id)
            if mine:
                if not viewer_id:
                    return {"groups": []}
                where.append("EXISTS(SELECT 1 FROM group_members gm2 WHERE gm2.group_id = g.id AND gm2.user_id = ? AND gm2.status = 'active')")
                params.append(viewer_id)

            rows = conn.execute(
                f"""
                SELECT g.*, l.name AS location_name, c.name AS category_name,
                       (SELECT gm.status FROM group_members gm WHERE gm.group_id = g.id AND gm.user_id = ?) AS my_membership_status
                FROM community_groups g
                LEFT JOIN locations l ON l.id = g.location_id
                LEFT JOIN categories c ON c.id = g.category_id
                WHERE {' AND '.join(where)}
                ORDER BY g.members_count DESC, g.created_at DESC
                """,
                params,
            ).fetchall()
            return {"groups": rows_to_dicts(rows)}

        return JSONResponse(await run_db_async(_get_groups))

    body = await request.json()
    name = str(body.get("name", "")).strip()
    desc = str(body.get("description", "")).strip()[:1000]
    privacy = str(body.get("privacy", "public")).strip()
    location_id = body.get("location_id") or None
    category_id = body.get("category_id") or None
    if not name or len(name) > 80:
        raise HTTPException(status_code=400, detail="Group name (1-80 chars) is required.")
    if privacy not in {"public", "private"}:
        privacy = "public"

    with db_session() as conn:
        user = require_user(conn, request)
        if conn.execute("SELECT 1 FROM community_groups WHERE LOWER(name) = LOWER(?)", (name,)).fetchone():
            raise HTTPException(status_code=409, detail="A community group with this name already exists.")
        gid = new_id()
        slug = _slugify(name)
        if conn.execute("SELECT 1 FROM community_groups WHERE slug = ?", (slug,)).fetchone():
            slug = f"{slug}-{gid[:4]}"
        conn.execute(
            """
            INSERT INTO community_groups (id, name, slug, description, privacy, location_id, category_id, created_by, members_count)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (gid, name, slug, desc, privacy, location_id, category_id, user["id"]),
        )
        conn.execute(
            "INSERT INTO group_members (group_id, user_id, role, status) VALUES (?, ?, 'admin', 'active')",
            (gid, user["id"]),
        )
        return JSONResponse({"group_id": gid}, status_code=201)


async def group_detail(request: Request):
    gid = request.path_params["group_id"]

    def _work(conn):
        viewer = get_current_user(conn, request)
        viewer_id = viewer["id"] if viewer else ""
        group = conn.execute(
            """
            SELECT g.*, l.name AS location_name, c.name AS category_name
            FROM community_groups g
            LEFT JOIN locations l ON l.id = g.location_id
            LEFT JOIN categories c ON c.id = g.category_id
            WHERE g.id = ? AND g.is_removed = 0
            """,
            (gid,),
        ).fetchone()
        if not group:
            raise HTTPException(status_code=404, detail="Community group not found.")

        membership = (
            conn.execute("SELECT role, status FROM group_members WHERE group_id = ? AND user_id = ?", (gid, viewer_id)).fetchone()
            if viewer_id
            else None
        )
        is_active_member = membership is not None and membership["status"] == "active"
        is_platform_mod = viewer is not None and viewer["role"] in {"moderator", "admin"}

        if group["privacy"] == "private" and not is_active_member and not is_platform_mod:
            return {
                "group": dict(group),
                "my_membership": dict(membership) if membership else None,
                "restricted": True,
                "posts": [],
                "members": [],
                "polls": [],
            }

        posts = rows_to_dicts(
            conn.execute(
                """
                SELECT gp.*, u.username AS author_username, p.display_name AS author_display_name, p.avatar_url AS author_avatar_url
                FROM group_posts gp
                JOIN users u ON u.id = gp.author_id
                JOIN profiles p ON p.user_id = u.id
                WHERE gp.group_id = ? AND gp.is_removed = 0
                ORDER BY gp.is_pinned DESC, gp.created_at DESC
                LIMIT 50
                """,
                (gid,),
            ).fetchall()
        )
        replies_by_post: dict[str, list[dict[str, Any]]] = {}
        if posts:
            gp_ids = [gp["id"] for gp in posts]
            gp_ph = ",".join("?" for _ in gp_ids)
            reply_rows = conn.execute(
                f"""
                SELECT gd.*, u.username AS author_username, p.display_name AS author_display_name
                FROM group_discussions gd
                JOIN users u ON u.id = gd.author_id
                JOIN profiles p ON p.user_id = u.id
                WHERE gd.group_post_id IN ({gp_ph}) AND gd.is_removed = 0
                ORDER BY gd.created_at ASC
                """,
                gp_ids,
            ).fetchall()
            for r in reply_rows:
                replies_by_post.setdefault(r["group_post_id"], []).append(dict(r))
        for gp in posts:
            gp["replies"] = replies_by_post.get(gp["id"], [])

        members = rows_to_dicts(
            conn.execute(
                """
                SELECT gm.user_id, gm.role, gm.status, gm.joined_at, u.username, p.display_name, p.avatar_url
                FROM group_members gm
                JOIN users u ON u.id = gm.user_id
                JOIN profiles p ON p.user_id = u.id
                WHERE gm.group_id = ?
                ORDER BY CASE gm.role WHEN 'admin' THEN 0 WHEN 'moderator' THEN 1 ELSE 2 END, gm.joined_at ASC
                """,
                (gid,),
            ).fetchall()
        )
        polls = _fetch_polls(conn, viewer_id, group_id=gid)
        return {
            "group": dict(group),
            "my_membership": dict(membership) if membership else None,
            "restricted": False,
            "posts": posts,
            "members": members,
            "polls": polls,
        }

    return JSONResponse(await run_db_async(_work))


async def join_or_leave_group(request: Request):
    gid = request.path_params["group_id"]
    action = request.path_params["action"]
    with db_session() as conn:
        user = require_user(conn, request)
        group = conn.execute("SELECT * FROM community_groups WHERE id = ? AND is_removed = 0", (gid,)).fetchone()
        if not group:
            raise HTTPException(status_code=404, detail="Group not found.")

        if action == "join":
            existing = conn.execute("SELECT status FROM group_members WHERE group_id = ? AND user_id = ?", (gid, user["id"])).fetchone()
            if existing and existing["status"] == "banned":
                raise HTTPException(status_code=403, detail="You are banned from this group.")
            new_status = "pending" if group["privacy"] == "private" else "active"
            conn.execute(
                """
                INSERT INTO group_members (group_id, user_id, role, status)
                VALUES (?, ?, 'member', ?)
                ON CONFLICT(group_id, user_id) DO UPDATE SET status = excluded.status
                """,
                (gid, user["id"], new_status),
            )
        else:
            conn.execute("DELETE FROM group_members WHERE group_id = ? AND user_id = ?", (gid, user["id"]))

        cnt = conn.execute("SELECT COUNT(*) AS c FROM group_members WHERE group_id = ? AND status = 'active'", (gid,)).fetchone()["c"]
        conn.execute("UPDATE community_groups SET members_count = ? WHERE id = ?", (cnt, gid))
        return JSONResponse({"members_count": cnt, "action": action})


async def create_group_post(request: Request):
    gid = request.path_params["group_id"]
    body = await request.json()
    title = str(body.get("title", "")).strip()
    text = str(body.get("body", "")).strip()
    post_type = str(body.get("post_type", "discussion")).strip()
    is_pinned = bool(body.get("is_pinned", False))
    if not title or len(title) > 200:
        raise HTTPException(status_code=400, detail="Post title (1-200 chars) is required.")
    if post_type not in {"post", "discussion", "announcement"}:
        post_type = "discussion"

    with db_session() as conn:
        user = require_user(conn, request)
        mem = conn.execute("SELECT role, status FROM group_members WHERE group_id = ? AND user_id = ?", (gid, user["id"])).fetchone()
        if not mem or mem["status"] != "active":
            raise HTTPException(status_code=403, detail="Join the group before posting.")
        if (post_type == "announcement" or is_pinned) and mem["role"] not in {"admin", "moderator"}:
            raise HTTPException(status_code=403, detail="Only group admins/moderators can post pinned announcements.")

        pid = new_id()
        conn.execute(
            """
            INSERT INTO group_posts (id, group_id, author_id, post_type, title, body, is_pinned)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (pid, gid, user["id"], post_type, title, text[:3000], int(is_pinned)),
        )
        return JSONResponse({"id": pid}, status_code=201)


async def add_group_reply(request: Request):
    gp_id = request.path_params["gp_id"]
    body = await request.json()
    text = str(body.get("body", "")).strip()
    if not text or len(text) > 1500:
        raise HTTPException(status_code=400, detail="Reply must be 1-1500 characters.")
    with db_session() as conn:
        user = require_user(conn, request)
        gp = conn.execute("SELECT group_id FROM group_posts WHERE id = ? AND is_removed = 0", (gp_id,)).fetchone()
        if not gp:
            raise HTTPException(status_code=404, detail="Group post not found.")
        mem = conn.execute("SELECT status FROM group_members WHERE group_id = ? AND user_id = ?", (gp["group_id"], user["id"])).fetchone()
        if not mem or mem["status"] != "active":
            raise HTTPException(status_code=403, detail="Only active group members can reply.")
        rid = new_id()
        conn.execute(
            "INSERT INTO group_discussions (id, group_post_id, author_id, body) VALUES (?, ?, ?, ?)",
            (rid, gp_id, user["id"], text),
        )
        return JSONResponse({"id": rid}, status_code=201)


async def manage_group_member(request: Request):
    gid = request.path_params["group_id"]
    target_uid = request.path_params["user_id"]
    body = await request.json()
    action = str(body.get("action", "")).strip()
    with db_session() as conn:
        user = require_user(conn, request)
        mem = conn.execute("SELECT role FROM group_members WHERE group_id = ? AND user_id = ? AND status = 'active'", (gid, user["id"])).fetchone()
        if (not mem or mem["role"] not in {"admin", "moderator"}) and user["role"] not in {"moderator", "admin"}:
            raise HTTPException(status_code=403, detail="Group admin/moderator permission required.")
        if action == "approve":
            conn.execute("UPDATE group_members SET status = 'active' WHERE group_id = ? AND user_id = ?", (gid, target_uid))
        elif action == "ban":
            conn.execute("UPDATE group_members SET status = 'banned' WHERE group_id = ? AND user_id = ?", (gid, target_uid))
        elif action == "remove":
            conn.execute("DELETE FROM group_members WHERE group_id = ? AND user_id = ?", (gid, target_uid))
        elif action == "promote":
            conn.execute("UPDATE group_members SET role = 'moderator' WHERE group_id = ? AND user_id = ?", (gid, target_uid))
        else:
            raise HTTPException(status_code=400, detail="Unsupported member management action.")
        cnt = conn.execute("SELECT COUNT(*) AS c FROM group_members WHERE group_id = ? AND status = 'active'", (gid,)).fetchone()["c"]
        conn.execute("UPDATE community_groups SET members_count = ? WHERE id = ?", (cnt, gid))
        return JSONResponse({"ok": True, "members_count": cnt})


async def delete_group_post(request: Request):
    gp_id = request.path_params["gp_id"]
    with db_session() as conn:
        user = require_user(conn, request)
        gp = conn.execute("SELECT * FROM group_posts WHERE id = ?", (gp_id,)).fetchone()
        if not gp:
            raise HTTPException(status_code=404, detail="Group post not found.")
        mem = conn.execute("SELECT role FROM group_members WHERE group_id = ? AND user_id = ? AND status = 'active'", (gp["group_id"], user["id"])).fetchone()
        is_grp_mod = mem is not None and mem["role"] in {"admin", "moderator"}
        if gp["author_id"] != user["id"] and not is_grp_mod and user["role"] not in {"moderator", "admin"}:
            raise HTTPException(status_code=403, detail="Insufficient permissions.")
        conn.execute("UPDATE group_posts SET is_removed = 1 WHERE id = ?", (gp_id,))
        return JSONResponse({"deleted": True})


# ---------------- CIVIC WATCH (PUBLIC ISSUE TRACKER) ---------------- #

async def list_or_create_civic_issues(request: Request):
    if request.method == "GET":
        qp = request.query_params
        loc_id = qp.get("location_id", "").strip()
        issue_type = qp.get("issue_type", "").strip()
        status = qp.get("status", "").strip()
        q = qp.get("q", "").strip()
        with db_session() as conn:
            viewer = get_current_user(conn, request)
            viewer_id = viewer["id"] if viewer else ""
            where = ["ci.is_removed = 0"]
            params: list[Any] = [viewer_id, viewer_id]
            if loc_id:
                where.append("(ci.location_id = ? OR l.parent_id = ?)")
                params.extend([loc_id, loc_id])
            if issue_type:
                where.append("ci.issue_type = ?")
                params.append(issue_type)
            if status:
                where.append("ci.status = ?")
                params.append(status)
            if q:
                like_q = f"%{q}%"
                where.append("(ci.title LIKE ? OR ci.description LIKE ? OR ci.location_label LIKE ? OR l.name LIKE ?)")
                params.extend([like_q, like_q, like_q, like_q])
            rows = conn.execute(
                f"""
                SELECT ci.*, l.name AS location_name, l.district AS location_district,
                       u.username AS reporter_username, p.display_name AS reporter_display_name,
                       EXISTS(SELECT 1 FROM civic_issue_support cis WHERE cis.issue_id = ci.id AND cis.user_id = ?) AS is_supported,
                       EXISTS(SELECT 1 FROM civic_issue_follows cif WHERE cif.issue_id = ci.id AND cif.user_id = ?) AS is_following
                FROM civic_issues ci
                JOIN locations l ON l.id = ci.location_id
                JOIN users u ON u.id = ci.reporter_id
                JOIN profiles p ON p.user_id = u.id
                WHERE {' AND '.join(where)}
                ORDER BY ci.support_count DESC, ci.created_at DESC
                LIMIT 50
                """,
                params,
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["is_supported"] = bool(d["is_supported"])
                d["is_following"] = bool(d["is_following"])
                out.append(d)
            return JSONResponse({"issues": out})

    # POST create civic issue (supports multipart media)
    ct = (request.headers.get("content-type") or "").lower()
    media_url = ""
    media_type = ""
    if "multipart/form-data" in ct:
        form = await request.form()
        title = str(form.get("title", "")).strip()
        description = str(form.get("description", "")).strip()
        issue_type = str(form.get("issue_type", "infrastructure")).strip()
        location_id = str(form.get("location_id", "")).strip()
        location_label = str(form.get("location_label", "")).strip()[:120]
        media_file = form.get("media")
        if media_file and hasattr(media_file, "filename") and media_file.filename:
            saved = await save_uploaded_media(media_file)
            media_url = saved["url"]
            media_type = saved["media_type"]
    else:
        body = await request.json()
        title = str(body.get("title", "")).strip()
        description = str(body.get("description", "")).strip()
        issue_type = str(body.get("issue_type", "infrastructure")).strip()
        location_id = str(body.get("location_id", "")).strip()
        location_label = str(body.get("location_label", "")).strip()[:120]

    allowed_types = {"damaged_roads", "water_supply", "electricity", "garbage", "drainage", "streetlights", "infrastructure", "other"}
    if issue_type not in allowed_types:
        raise HTTPException(status_code=400, detail="Invalid civic issue category.")
    if not title or len(title) > 200:
        raise HTTPException(status_code=400, detail="Issue title (1-200 chars) is required.")

    with db_session() as conn:
        user = require_user(conn, request)
        loc = conn.execute("SELECT name FROM locations WHERE id = ?", (location_id,)).fetchone()
        if not loc:
            raise HTTPException(status_code=400, detail="Valid location is required.")
        iid = new_id()
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO civic_issues (id, reporter_id, title, description, issue_type, location_id, location_label, media_url, media_type, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'reported', ?, ?)
            """,
            (iid, user["id"], title, description[:3000], issue_type, location_id, location_label or loc["name"], media_url, media_type, now, now),
        )
        conn.execute("INSERT OR IGNORE INTO civic_issue_follows (issue_id, user_id) VALUES (?, ?)", (iid, user["id"]))
        return JSONResponse({"issue_id": iid}, status_code=201)


async def get_civic_issue(request: Request):
    iid = request.path_params["issue_id"]
    with db_session() as conn:
        viewer = get_current_user(conn, request)
        viewer_id = viewer["id"] if viewer else ""
        row = conn.execute(
            """
            SELECT ci.*, l.name AS location_name, l.district AS location_district,
                   u.username AS reporter_username, p.display_name AS reporter_display_name,
                   EXISTS(SELECT 1 FROM civic_issue_support cis WHERE cis.issue_id = ci.id AND cis.user_id = ?) AS is_supported,
                   EXISTS(SELECT 1 FROM civic_issue_follows cif WHERE cif.issue_id = ci.id AND cif.user_id = ?) AS is_following
            FROM civic_issues ci
            JOIN locations l ON l.id = ci.location_id
            JOIN users u ON u.id = ci.reporter_id
            JOIN profiles p ON p.user_id = u.id
            WHERE ci.id = ? AND ci.is_removed = 0
            """,
            (viewer_id, viewer_id, iid),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Civic issue not found.")
        updates = rows_to_dicts(
            conn.execute(
                """
                SELECT ciu.*, u.username AS author_username, p.display_name AS author_display_name
                FROM civic_issue_updates ciu
                JOIN users u ON u.id = ciu.author_id
                JOIN profiles p ON p.user_id = u.id
                WHERE ciu.issue_id = ?
                ORDER BY ciu.created_at ASC
                """,
                (iid,),
            ).fetchall()
        )
        issue = dict(row)
        issue["is_supported"] = bool(issue["is_supported"])
        issue["is_following"] = bool(issue["is_following"])
        return JSONResponse({"issue": issue, "updates": updates})


async def toggle_civic_support(request: Request):
    iid = request.path_params["issue_id"]
    with db_session() as conn:
        user = require_user(conn, request)
        issue = conn.execute("SELECT status FROM civic_issues WHERE id = ? AND is_removed = 0", (iid,)).fetchone()
        if not issue:
            raise HTTPException(status_code=404, detail="Issue not found.")
        if request.method == "POST":
            conn.execute("INSERT OR IGNORE INTO civic_issue_support (issue_id, user_id) VALUES (?, ?)", (iid, user["id"]))
            supported = True
        else:
            conn.execute("DELETE FROM civic_issue_support WHERE issue_id = ? AND user_id = ?", (iid, user["id"]))
            supported = False
        cnt = conn.execute("SELECT COUNT(*) AS c FROM civic_issue_support WHERE issue_id = ?", (iid,)).fetchone()["c"]
        # Automatically advance 'reported' -> 'community_supported' (never to official response/verified!)
        new_status = issue["status"]
        if cnt >= 1 and issue["status"] == "reported":
            new_status = "community_supported"
        conn.execute("UPDATE civic_issues SET support_count = ?, status = ?, updated_at = ? WHERE id = ?", (cnt, new_status, utc_now_iso(), iid))
        return JSONResponse({"supported": supported, "support_count": cnt, "status": new_status})


async def toggle_civic_follow(request: Request):
    iid = request.path_params["issue_id"]
    with db_session() as conn:
        user = require_user(conn, request)
        if request.method == "POST":
            conn.execute("INSERT OR IGNORE INTO civic_issue_follows (issue_id, user_id) VALUES (?, ?)", (iid, user["id"]))
            return JSONResponse({"following": True})
        conn.execute("DELETE FROM civic_issue_follows WHERE issue_id = ? AND user_id = ?", (iid, user["id"]))
        return JSONResponse({"following": False})


async def add_civic_update(request: Request):
    iid = request.path_params["issue_id"]
    body = await request.json()
    text = str(body.get("body", "")).strip()
    kind = str(body.get("update_kind", "community_update")).strip()
    ev_url = str(body.get("evidence_url", "")).strip()
    if kind not in {"community_update", "evidence"}:
        kind = "community_update"
    if not text or len(text) > 1500:
        raise HTTPException(status_code=400, detail="Update description (1-1500 chars) is required.")
    with db_session() as conn:
        user = require_user(conn, request)
        issue = conn.execute("SELECT title FROM civic_issues WHERE id = ? AND is_removed = 0", (iid,)).fetchone()
        if not issue:
            raise HTTPException(status_code=404, detail="Issue not found.")
        uid = new_id()
        conn.execute(
            "INSERT INTO civic_issue_updates (id, issue_id, author_id, update_kind, body, evidence_url) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, iid, user["id"], kind, text, ev_url),
        )
        followers = conn.execute("SELECT user_id FROM civic_issue_follows WHERE issue_id = ? AND user_id <> ?", (iid, user["id"])).fetchall()
        for f in followers:
            create_notification(
                conn, f["user_id"], "civic_update", f"Civic Watch Update: {issue['title'][:60]}", text[:120], actor_id=user["id"], link_url=f"#civic/{iid}"
            )
        return JSONResponse({"id": uid}, status_code=201)


async def civic_official_response(request: Request):
    iid = request.path_params["issue_id"]
    body = await request.json()
    status = str(body.get("status", "response_received")).strip()
    official_response = str(body.get("official_response", "")).strip()
    official_responder = str(body.get("official_responder", "")).strip()
    if status not in {"reported", "community_supported", "under_review", "response_received", "in_progress", "resolved"}:
        raise HTTPException(status_code=400, detail="Invalid civic issue status.")
    with db_session() as conn:
        actor = require_role(conn, request, {"moderator", "admin"})
        issue = conn.execute("SELECT * FROM civic_issues WHERE id = ?", (iid,)).fetchone()
        if not issue:
            raise HTTPException(status_code=404, detail="Civic issue not found.")
        now = utc_now_iso()
        conn.execute(
            """
            UPDATE civic_issues
            SET status = ?, official_response = ?, official_responder = ?,
                official_responded_at = CASE WHEN ? <> '' THEN ? ELSE official_responded_at END,
                updated_at = ?
            WHERE id = ?
            """,
            (status, official_response, official_responder, official_response, now, now, iid),
        )
        conn.execute(
            "INSERT INTO civic_issue_updates (id, issue_id, author_id, update_kind, body) VALUES (?, ?, ?, ?, ?)",
            (
                new_id(), iid, actor["id"],
                "official_response" if official_response else "status_change",
                official_response or f"Status updated to {status.replace('_', ' ').title()}",
            ),
        )
        followers = conn.execute("SELECT user_id FROM civic_issue_follows WHERE issue_id = ?", (iid,)).fetchall()
        for f in followers:
            create_notification(
                conn, f["user_id"], "civic_update", f"Civic Issue Status: {status.replace('_', ' ').title()}", issue["title"][:110], actor_id=actor["id"], link_url=f"#civic/{iid}"
            )
        return JSONResponse({"issue_id": iid, "status": status})


# ---------------- COMMUNITY POLLS ---------------- #

def _fetch_polls(conn: Any, viewer_id: str, location_id: str = "", group_id: str = "") -> list[dict[str, Any]]:
    where = ["p.is_removed = 0"]
    params: list[Any] = []
    if location_id:
        where.append("p.location_id = ?")
        params.append(location_id)
    if group_id:
        where.append("p.group_id = ?")
        params.append(group_id)
    rows = conn.execute(
        f"""
        SELECT p.*, u.username AS creator_username, pr.display_name AS creator_display_name,
               l.name AS location_name
        FROM polls p
        JOIN users u ON u.id = p.creator_id
        JOIN profiles pr ON pr.user_id = u.id
        LEFT JOIN locations l ON l.id = p.location_id
        WHERE {' AND '.join(where)}
        ORDER BY p.created_at DESC
        LIMIT 40
        """,
        params,
    ).fetchall()
    if not rows:
        return []
    poll_ids = [r["id"] for r in rows]
    ph = ",".join("?" for _ in poll_ids)
    opts_by_poll: dict[str, list[dict[str, Any]]] = {}
    for opt in conn.execute(
        f"SELECT * FROM poll_options WHERE poll_id IN ({ph}) ORDER BY sort_order ASC",
        poll_ids,
    ).fetchall():
        opts_by_poll.setdefault(opt["poll_id"], []).append(dict(opt))

    votes_by_poll: dict[str, str] = {}
    if viewer_id:
        for v in conn.execute(
            f"SELECT poll_id, option_id FROM poll_votes WHERE user_id = ? AND poll_id IN ({ph})",
            [viewer_id, *poll_ids],
        ).fetchall():
            votes_by_poll[v["poll_id"]] = v["option_id"]

    out = []
    for r in rows:
        d = dict(r)
        d["options"] = opts_by_poll.get(d["id"], [])
        d["my_vote_option_id"] = votes_by_poll.get(d["id"])
        out.append(d)
    return out


async def list_or_create_polls(request: Request):
    if request.method == "GET":
        loc_id = request.query_params.get("location_id", "").strip()
        group_id = request.query_params.get("group_id", "").strip()

        def _get_polls(conn):
            viewer = get_current_user(conn, request)
            return {"polls": _fetch_polls(conn, viewer["id"] if viewer else "", loc_id, group_id)}

        return JSONResponse(await run_db_async(_get_polls))

    body = await request.json()
    question = str(body.get("question", "")).strip()
    description = str(body.get("description", "")).strip()[:500]
    options = [str(o).strip() for o in (body.get("options") or []) if str(o).strip()]
    duration_days = min(max(int(body.get("duration_days", 7)), 1), 30)
    location_id = body.get("location_id") or None
    group_id = body.get("group_id") or None

    if not question or len(question) > 220:
        raise HTTPException(status_code=400, detail="Poll question (1-220 chars) is required.")
    if len(options) < 2 or len(options) > 6:
        raise HTTPException(status_code=400, detail="Please provide 2 to 6 answer options.")

    def _create_poll(conn):
        user = require_user(conn, request)
        pid = new_id()
        conn.execute(
            f"""
            INSERT INTO polls (id, creator_id, question, description, location_id, group_id, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+{duration_days} days'))
            """,
            (pid, user["id"], question, description, location_id, group_id),
        )
        for idx, opt in enumerate(options):
            conn.execute(
                "INSERT INTO poll_options (id, poll_id, label, votes_count, sort_order) VALUES (?, ?, ?, 0, ?)",
                (new_id(), pid, opt[:120], idx),
            )
        return {"poll_id": pid}

    return JSONResponse(await run_db_async(_create_poll), status_code=201)


async def vote_poll(request: Request):
    pid = request.path_params["poll_id"]
    body = await request.json()
    option_id = str(body.get("option_id", "")).strip()

    def _work(conn):
        user = require_user(conn, request)
        poll = conn.execute("SELECT * FROM polls WHERE id = ? AND is_removed = 0", (pid,)).fetchone()
        if not poll:
            raise HTTPException(status_code=404, detail="Poll not found.")
        if poll["expires_at"] <= utc_now_iso():
            raise HTTPException(status_code=400, detail="This poll has closed.")
        opt = conn.execute("SELECT id FROM poll_options WHERE id = ? AND poll_id = ?", (option_id, pid)).fetchone()
        if not opt:
            raise HTTPException(status_code=400, detail="Invalid poll option.")

        existing = conn.execute("SELECT 1 FROM poll_votes WHERE poll_id = ? AND user_id = ?", (pid, user["id"])).fetchone()
        if existing:
            raise HTTPException(status_code=409, detail="You have already voted in this poll.")

        conn.execute("INSERT INTO poll_votes (poll_id, user_id, option_id) VALUES (?, ?, ?)", (pid, user["id"], option_id))
        conn.execute(
            "UPDATE poll_options SET votes_count = (SELECT COUNT(*) FROM poll_votes WHERE option_id = poll_options.id) WHERE poll_id = ?",
            (pid,),
        )
        total = conn.execute("SELECT COUNT(*) AS c FROM poll_votes WHERE poll_id = ?", (pid,)).fetchone()["c"]
        conn.execute("UPDATE polls SET total_votes = ? WHERE id = ?", (total, pid))
        return {"voted": True, "poll": {"id": pid, "total_votes": total}}

    return JSONResponse(await run_db_async(_work))


# ---------------- LOCAL EVENTS CALENDAR ---------------- #

_EVENT_SELECT = """
    SELECT e.*, l.name AS location_name, l.district AS location_district,
           l.state AS location_state, l.country AS location_country,
           c.name AS category_name, c.color AS category_color,
           u.username AS organizer_username, p.display_name AS organizer_display_name,
           EXISTS(SELECT 1 FROM event_participants ep WHERE ep.event_id = e.id AND ep.user_id = ?) AS is_interested
    FROM events e
    JOIN locations l ON l.id = e.location_id
    JOIN categories c ON c.id = e.category_id
    JOIN users u ON u.id = e.organizer_id
    JOIN profiles p ON p.user_id = u.id
"""


async def _parse_event_payload(request: Request) -> dict[str, Any]:
    ct = (request.headers.get("content-type") or "").lower()
    media_url = ""
    if "multipart/form-data" in ct:
        form = await request.form()
        title = str(form.get("title", "")).strip()
        description = str(form.get("description", "")).strip()
        category_id = str(form.get("category_id", "cat-events")).strip() or "cat-events"
        location_id = str(form.get("location_id", "")).strip()
        location_label = str(form.get("location_label", "")).strip()[:120]
        starts_at = str(form.get("starts_at", "")).strip()
        media_file = form.get("media")
        if media_file and hasattr(media_file, "filename") and media_file.filename:
            saved = await save_uploaded_media(media_file)
            media_url = saved["url"]
    else:
        body = await request.json()
        title = str(body.get("title", "")).strip()
        description = str(body.get("description", "")).strip()
        category_id = str(body.get("category_id", "cat-events")).strip() or "cat-events"
        location_id = str(body.get("location_id", "")).strip()
        location_label = str(body.get("location_label", "")).strip()[:120]
        starts_at = str(body.get("starts_at", "")).strip()

    if not title or not starts_at:
        raise HTTPException(status_code=400, detail="Event title and start date/time are required.")
    return {
        "title": title[:200],
        "description": description[:2500],
        "category_id": category_id,
        "location_id": location_id,
        "location_label": location_label,
        "starts_at": starts_at,
        "media_url": media_url,
    }


def _serialize_event_row(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["is_interested"] = bool(d.get("is_interested"))
    return d


async def list_or_create_events(request: Request):
    if request.method == "GET":
        qp = request.query_params
        loc_id = qp.get("location_id", "").strip()
        country = qp.get("country", "").strip()
        state = qp.get("state", "").strip()
        city = qp.get("city", "").strip()
        area = qp.get("area", "").strip()
        cat_id = qp.get("category_id", "").strip()
        q = qp.get("q", "").strip()
        def _get_events(conn):
            viewer = get_current_user(conn, request)
            viewer_id = viewer["id"] if viewer else ""
            where = ["e.moderation_status = 'approved'"]
            params: list[Any] = [viewer_id]
            apply_location_filters(
                conn,
                where,
                params,
                loc_col="e.location_id",
                label_col="e.location_label",
                loc_alias="l",
                location_id=loc_id,
                country=country,
                state=state,
                city=city,
                area=area,
            )
            if cat_id:
                cat_ids = expand_category_ids(conn, cat_id)
                where.append(f"e.category_id IN ({','.join('?' for _ in cat_ids)})")
                params.extend(cat_ids)
            if q:
                like_q = f"%{q}%"
                where.append("(e.title LIKE ? OR e.description LIKE ? OR e.location_label LIKE ? OR l.name LIKE ?)")
                params.extend([like_q, like_q, like_q, like_q])
            rows = conn.execute(
                f"{_EVENT_SELECT} WHERE {' AND '.join(where)} ORDER BY e.starts_at ASC LIMIT 50",
                params,
            ).fetchall()
            out = [_serialize_event_row(r) for r in rows]

            my_out: list[dict[str, Any]] = []
            if viewer_id:
                my_rows = conn.execute(
                    f"""
                    {_EVENT_SELECT}
                    WHERE e.organizer_id = ? AND e.moderation_status <> 'removed'
                    ORDER BY CASE e.moderation_status
                        WHEN 'changes_requested' THEN 0
                        WHEN 'pending' THEN 1
                        WHEN 'rejected' THEN 2
                        ELSE 3
                    END, e.created_at DESC
                    LIMIT 30
                    """,
                    (viewer_id, viewer_id),
                ).fetchall()
                my_out = [_serialize_event_row(r) for r in my_rows]

            return {"events": out, "my_events": my_out}

        return JSONResponse(await run_db_async(_get_events))

    await run_db_async(lambda conn: require_user(conn, request))
    payload = await _parse_event_payload(request)

    def _create_event(conn):
        user = require_user(conn, request)
        loc = conn.execute("SELECT name FROM locations WHERE id = ? AND is_active = 1", (payload["location_id"],)).fetchone()
        if not loc:
            raise HTTPException(status_code=400, detail="Valid location is required.")
        cat = conn.execute("SELECT id FROM categories WHERE id = ? AND is_active = 1", (payload["category_id"],)).fetchone()
        if not cat:
            raise HTTPException(status_code=400, detail="Valid category is required.")

        mod_status = "approved" if user.get("is_trusted_contributor") else "pending"
        eid = new_id()
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO events (
                id, organizer_id, title, description, category_id, location_id,
                location_label, starts_at, media_url, moderation_status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                eid,
                user["id"],
                payload["title"],
                payload["description"],
                payload["category_id"],
                payload["location_id"],
                payload["location_label"] or loc["name"],
                payload["starts_at"],
                payload["media_url"],
                mod_status,
                now,
                now,
            ),
        )
        return {"event_id": eid, "moderation_status": mod_status}

    return JSONResponse(await run_db_async(_create_event), status_code=201)


async def event_detail_or_update(request: Request):
    eid = request.path_params["event_id"]
    if request.method == "GET":
        def _get_evt(conn):
            viewer = get_current_user(conn, request)
            viewer_id = viewer["id"] if viewer else ""
            row = conn.execute(f"{_EVENT_SELECT} WHERE e.id = ?", (viewer_id, eid)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Event not found.")
            is_mod = bool(viewer and viewer.get("role") in {"moderator", "admin"})
            is_org = bool(viewer and viewer["id"] == row["organizer_id"])
            if row["moderation_status"] != "approved" and not (is_org or is_mod):
                raise HTTPException(status_code=404, detail="Event not found.")
            if row["moderation_status"] == "removed" and not is_mod:
                raise HTTPException(status_code=404, detail="Event not found.")
            return {"event": _serialize_event_row(row)}

        return JSONResponse(await run_db_async(_get_evt))

    def _check_perm(conn):
        user = require_user(conn, request)
        existing = conn.execute("SELECT * FROM events WHERE id = ?", (eid,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Event not found.")
        is_mod = user.get("role") in {"moderator", "admin"}
        if existing["organizer_id"] != user["id"] and not is_mod:
            raise HTTPException(status_code=403, detail="Only the organizer or a moderator can edit this event.")
        if existing["moderation_status"] in {"rejected", "removed"} and not is_mod:
            raise HTTPException(status_code=403, detail="Rejected or removed events cannot be resubmitted.")

    await run_db_async(_check_perm)
    payload = await _parse_event_payload(request)

    def _update_evt(conn):
        user = require_user(conn, request)
        existing = conn.execute("SELECT * FROM events WHERE id = ?", (eid,)).fetchone()
        loc = conn.execute("SELECT name FROM locations WHERE id = ? AND is_active = 1", (payload["location_id"],)).fetchone()
        if not loc:
            raise HTTPException(status_code=400, detail="Valid location is required.")
        cat = conn.execute("SELECT id FROM categories WHERE id = ? AND is_active = 1", (payload["category_id"],)).fetchone()
        if not cat:
            raise HTTPException(status_code=400, detail="Valid category is required.")

        next_status = "approved" if user.get("is_trusted_contributor") else "pending"
        media_url = payload["media_url"] or existing["media_url"]
        now = utc_now_iso()
        conn.execute(
            """
            UPDATE events
            SET title = ?, description = ?, category_id = ?, location_id = ?, location_label = ?,
                starts_at = ?, media_url = ?, moderation_status = ?, moderation_notes = '', updated_at = ?
            WHERE id = ?
            """,
            (
                payload["title"],
                payload["description"],
                payload["category_id"],
                payload["location_id"],
                payload["location_label"] or loc["name"],
                payload["starts_at"],
                media_url,
                next_status,
                now,
                eid,
            ),
        )
        conn.execute("DELETE FROM translations WHERE source_type = 'event' AND source_id = ?", (eid,))
        return {"event_id": eid, "moderation_status": next_status}

    return JSONResponse(await run_db_async(_update_evt))


async def toggle_event_interested(request: Request):
    eid = request.path_params["event_id"]

    def _work(conn):
        user = require_user(conn, request)
        if not conn.execute("SELECT 1 FROM events WHERE id = ? AND moderation_status = 'approved'", (eid,)).fetchone():
            raise HTTPException(status_code=404, detail="Event not found or not yet approved.")
        if request.method == "POST":
            conn.execute("INSERT OR IGNORE INTO event_participants (event_id, user_id, status) VALUES (?, ?, 'interested')", (eid, user["id"]))
            interested = True
        else:
            conn.execute("DELETE FROM event_participants WHERE event_id = ? AND user_id = ?", (eid, user["id"]))
            interested = False
        cnt = conn.execute("SELECT COUNT(*) AS c FROM event_participants WHERE event_id = ?", (eid,)).fetchone()["c"]
        conn.execute("UPDATE events SET interested_count = ? WHERE id = ?", (cnt, eid))
        return {"interested": interested, "interested_count": cnt}

    return JSONResponse(await run_db_async(_work))


# ---------------- UNIFIED ADVANCED SEARCH ---------------- #

async def unified_search(request: Request):
    qp = request.query_params
    q = qp.get("q", "").strip()
    loc_id = qp.get("location_id", "").strip()
    country = qp.get("country", "").strip()
    state = qp.get("state", "").strip()
    city = qp.get("city", "").strip()
    area = qp.get("area", "").strip()
    cat_id = qp.get("category_id", "").strip()
    subcategory = qp.get("subcategory", "").strip()
    verification_status = qp.get("verification_status", "").strip()
    if verification_status and verification_status not in VALID_VERIFICATION_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid verification_status filter.")
    norm_media_type = normalize_post_type(qp.get("post_type", ""), qp.get("media_type", ""))
    date_from, date_to = validate_date_range(qp.get("date_from"), qp.get("date_to"))
    sort = qp.get("sort", "latest").strip().lower()
    if sort not in {"latest", "popular", "trending"}:
        raise HTTPException(status_code=400, detail="Invalid sort value.")
    limit = parse_int_query(qp.get("limit"), "limit", 10, 1, 50)
    offset = parse_int_query(qp.get("offset"), "offset", 0, 0, 100000)

    df_ts = f"{date_from}T00:00:00Z" if date_from and len(date_from) == 10 else date_from
    dt_ts = f"{date_to}T23:59:59Z" if date_to and len(date_to) == 10 else date_to

    def _run_unified_search(conn):
        cat_ids = expand_category_ids(conn, cat_id) if cat_id else []
        like_q = f"%{q}%" if q else ""

        # 1. Live Stories
        st_where = ["ls.is_removed = 0"]
        st_params: list[Any] = []
        if q:
            st_where.append("(ls.title LIKE ? OR ls.summary LIKE ? OR l.name LIKE ? OR c.name LIKE ?)")
            st_params.extend([like_q, like_q, like_q, like_q])
        apply_location_filters(
            conn, st_where, st_params,
            loc_col="ls.location_id", loc_alias="l",
            location_id=loc_id, country=country, state=state, city=city, area=area,
        )
        if cat_ids:
            st_where.append(f"ls.category_id IN ({','.join('?' for _ in cat_ids)})")
            st_params.extend(cat_ids)
        if subcategory:
            st_where.append(
                "(LOWER(c.id) = LOWER(?) OR LOWER(c.slug) = LOWER(?) OR LOWER(c.name) = LOWER(?) "
                "OR EXISTS(SELECT 1 FROM posts p2 WHERE p2.story_id = ls.id AND LOWER(p2.subcategory) = LOWER(?)))"
            )
            st_params.extend([subcategory, subcategory, subcategory, subcategory])
        if verification_status:
            st_where.append(
                "EXISTS(SELECT 1 FROM story_updates su WHERE su.story_id = ls.id AND su.is_removed = 0 AND su.verification_status = ?)"
            )
            st_params.append(verification_status)
        if norm_media_type == "text":
            st_where.append(
                "NOT EXISTS(SELECT 1 FROM story_updates su WHERE su.story_id = ls.id AND su.is_removed = 0 AND su.media_type <> '')"
            )
        elif norm_media_type in {"image", "video"}:
            st_where.append(
                "EXISTS(SELECT 1 FROM story_updates su WHERE su.story_id = ls.id AND su.is_removed = 0 AND su.media_type = ?)"
            )
            st_params.append(norm_media_type)
        if df_ts:
            st_where.append("ls.updated_at >= ?")
            st_params.append(df_ts)
        if dt_ts:
            st_where.append("ls.updated_at <= ?")
            st_params.append(dt_ts)
        st_order = "ls.updates_count DESC, ls.followers_count DESC, ls.updated_at DESC" if sort in {"popular", "trending"} else "ls.updated_at DESC"
        stories = rows_to_dicts(
            conn.execute(
                f"""
                SELECT ls.*, l.name AS location_name, c.name AS category_name
                FROM live_stories ls
                JOIN locations l ON l.id = ls.location_id
                JOIN categories c ON c.id = ls.category_id
                WHERE {' AND '.join(st_where)}
                ORDER BY {st_order} LIMIT ? OFFSET ?
                """,
                [*st_params, limit, offset],
            ).fetchall()
        )

        # 2. Civic Watch Issues
        ci_where = ["ci.is_removed = 0"]
        ci_params: list[Any] = []
        if q:
            ci_where.append("(ci.title LIKE ? OR ci.description LIKE ? OR ci.location_label LIKE ? OR l.name LIKE ?)")
            ci_params.extend([like_q, like_q, like_q, like_q])
        apply_location_filters(
            conn, ci_where, ci_params,
            loc_col="ci.location_id", label_col="ci.location_label", loc_alias="l",
            location_id=loc_id, country=country, state=state, city=city, area=area,
        )
        if cat_ids and "cat-issues" not in cat_ids:
            ci_where.append("1=0")
        if subcategory:
            ci_where.append("LOWER(ci.issue_type) = LOWER(?)")
            ci_params.append(subcategory)
        if verification_status:
            ci_where.append("1=0")
        if norm_media_type == "text":
            ci_where.append("ci.media_type = ''")
        elif norm_media_type in {"image", "video"}:
            ci_where.append("ci.media_type = ?")
            ci_params.append(norm_media_type)
        if df_ts:
            ci_where.append("ci.created_at >= ?")
            ci_params.append(df_ts)
        if dt_ts:
            ci_where.append("ci.created_at <= ?")
            ci_params.append(dt_ts)
        ci_order = "ci.support_count DESC, ci.created_at DESC" if sort in {"popular", "trending"} else "ci.created_at DESC"
        civic = rows_to_dicts(
            conn.execute(
                f"""
                SELECT ci.*, l.name AS location_name
                FROM civic_issues ci
                JOIN locations l ON l.id = ci.location_id
                WHERE {' AND '.join(ci_where)}
                ORDER BY {ci_order} LIMIT ? OFFSET ?
                """,
                [*ci_params, limit, offset],
            ).fetchall()
        )

        # 3. Community Groups
        gr_where = ["g.is_removed = 0"]
        gr_params: list[Any] = []
        if q:
            gr_where.append("(g.name LIKE ? OR g.description LIKE ? OR COALESCE(l.name, '') LIKE ?)")
            gr_params.extend([like_q, like_q, like_q])
        apply_location_filters(
            conn, gr_where, gr_params,
            loc_col="g.location_id", loc_alias="l",
            location_id=loc_id, country=country, state=state, city=city, area=area,
        )
        if cat_ids:
            gr_where.append(f"g.category_id IN ({','.join('?' for _ in cat_ids)})")
            gr_params.extend(cat_ids)
        if subcategory:
            gr_where.append("(LOWER(COALESCE(c.id, '')) = LOWER(?) OR LOWER(COALESCE(c.slug, '')) = LOWER(?) OR LOWER(COALESCE(c.name, '')) = LOWER(?))")
            gr_params.extend([subcategory, subcategory, subcategory])
        if verification_status or norm_media_type in {"image", "video"}:
            gr_where.append("1=0")
        if df_ts:
            gr_where.append("g.created_at >= ?")
            gr_params.append(df_ts)
        if dt_ts:
            gr_where.append("g.created_at <= ?")
            gr_params.append(dt_ts)
        gr_order = "g.members_count DESC, g.created_at DESC" if sort in {"popular", "trending"} else "g.created_at DESC"
        groups = rows_to_dicts(
            conn.execute(
                f"""
                SELECT g.*, l.name AS location_name
                FROM community_groups g
                LEFT JOIN locations l ON l.id = g.location_id
                LEFT JOIN categories c ON c.id = g.category_id
                WHERE {' AND '.join(gr_where)}
                ORDER BY {gr_order} LIMIT ? OFFSET ?
                """,
                [*gr_params, limit, offset],
            ).fetchall()
        )

        # 4. Approved Public Events ONLY
        ev_where = ["e.moderation_status = 'approved'"]
        ev_params: list[Any] = []
        if q:
            ev_where.append("(e.title LIKE ? OR e.description LIKE ? OR e.location_label LIKE ? OR l.name LIKE ?)")
            ev_params.extend([like_q, like_q, like_q, like_q])
        apply_location_filters(
            conn, ev_where, ev_params,
            loc_col="e.location_id", label_col="e.location_label", loc_alias="l",
            location_id=loc_id, country=country, state=state, city=city, area=area,
        )
        if cat_ids:
            ev_where.append(f"e.category_id IN ({','.join('?' for _ in cat_ids)})")
            ev_params.extend(cat_ids)
        if subcategory:
            ev_where.append("(LOWER(c.id) = LOWER(?) OR LOWER(c.slug) = LOWER(?) OR LOWER(c.name) = LOWER(?))")
            ev_params.extend([subcategory, subcategory, subcategory])
        if verification_status:
            ev_where.append("1=0")
        if norm_media_type == "text":
            ev_where.append("e.media_url = ''")
        elif norm_media_type == "image":
            ev_where.append("e.media_url <> ''")
        elif norm_media_type == "video":
            ev_where.append("1=0")
        if df_ts:
            ev_where.append("e.starts_at >= ?")
            ev_params.append(df_ts)
        if dt_ts:
            ev_where.append("e.starts_at <= ?")
            ev_params.append(dt_ts)
        ev_order = "e.interested_count DESC, e.starts_at ASC" if sort in {"popular", "trending"} else "e.starts_at ASC"
        events = rows_to_dicts(
            conn.execute(
                f"""
                SELECT e.*, l.name AS location_name, c.name AS category_name
                FROM events e
                JOIN locations l ON l.id = e.location_id
                JOIN categories c ON c.id = e.category_id
                WHERE {' AND '.join(ev_where)}
                ORDER BY {ev_order} LIMIT ? OFFSET ?
                """,
                [*ev_params, limit, offset],
            ).fetchall()
        )

        return {"stories": stories, "civic_issues": civic, "groups": groups, "events": events}

    return JSONResponse(await run_db_async(_run_unified_search))


# ---------------- AI & TRANSLATION ---------------- #

async def ai_suggest_category_route(request: Request):
    await run_db_async(lambda conn: require_user(conn, request))
    body = await _parse_optional_json_object(request, allow_empty=False)
    caption = str(body.get("caption", "")).strip()[:500]
    description = str(body.get("description", "")).strip()[:4000]

    def _load(conn):
        cats = rows_to_dicts(conn.execute("SELECT id, name, parent_id FROM categories WHERE is_active = 1").fetchall())
        return cats, is_ai_enabled(conn)

    cats, ai_ok = await run_db_async(_load)
    res = suggest_category(caption, description, cats)
    res["ai_enabled"] = ai_ok
    return JSONResponse(res)


async def ai_check_duplicate_route(request: Request):
    await run_db_async(lambda conn: require_user(conn, request))
    body = await _parse_optional_json_object(request, allow_empty=False)
    caption = str(body.get("caption", "")).strip()[:500]
    description = str(body.get("description", "")).strip()[:4000]
    location_id = str(body.get("location_id", "")).strip()[:80]
    category_id = str(body.get("category_id", "")).strip()[:80]

    def _load(conn):
        res = detect_duplicate_reports(conn, caption, description, location_id, category_id)
        res["ai_enabled"] = is_ai_enabled(conn)
        return res

    return JSONResponse(await run_db_async(_load))


def _fetch_translatable_source(conn: Any, source_type: str, source_id: str, viewer: dict[str, Any] | None) -> Any:
    if source_type == "post":
        row = conn.execute(
            """
            SELECT p.caption AS title, p.description AS body, p.language, p.visibility, p.author_id,
                   u.is_banned, u.is_suspended
            FROM posts p
            JOIN users u ON u.id = p.author_id
            WHERE p.id = ? AND p.visibility <> 'removed'
            """,
            (source_id,),
        ).fetchone()
        if not row or row["is_banned"] or row["is_suspended"]:
            return None
        if row["visibility"] != "public":
            if not viewer:
                raise HTTPException(status_code=403, detail="Sign in to view or translate follower-only updates.")
            if viewer["id"] != row["author_id"]:
                is_fol = conn.execute(
                    "SELECT 1 FROM followers WHERE follower_id = ? AND following_id = ?",
                    (viewer["id"], row["author_id"]),
                ).fetchone()
                if not is_fol:
                    raise HTTPException(status_code=403, detail="This post is visible only to followers.")
        return row
    if source_type == "story":
        return conn.execute(
            "SELECT title, summary AS body, 'auto' AS language FROM live_stories WHERE id = ? AND is_removed = 0",
            (source_id,),
        ).fetchone()
    if source_type == "civic_issue":
        return conn.execute(
            "SELECT title, description AS body, 'auto' AS language FROM civic_issues WHERE id = ? AND is_removed = 0",
            (source_id,),
        ).fetchone()
    row = conn.execute(
        "SELECT title, description AS body, 'auto' AS language, moderation_status, organizer_id FROM events WHERE id = ? AND moderation_status <> 'removed'",
        (source_id,),
    ).fetchone()
    if not row:
        return None
    if row["moderation_status"] != "approved":
        is_allowed = bool(viewer and (viewer["id"] == row["organizer_id"] or viewer.get("role") in {"moderator", "admin"}))
        if not is_allowed:
            return None
    return row


async def translate_route(request: Request):
    body = await _parse_optional_json_object(request, allow_empty=False)
    raw_type = body.get("source_type", "post")
    raw_id = body.get("source_id", "")
    raw_target = body.get("target_language", "en")
    raw_source = body.get("source_language")

    if not isinstance(raw_type, str) or not isinstance(raw_id, str) or not isinstance(raw_target, str):
        raise HTTPException(status_code=400, detail="Valid source_type, source_id, and target_language strings are required.")

    source_type = raw_type.strip()
    source_id = raw_id.strip()
    target_lang = raw_target.strip().lower()
    if source_type not in {"post", "story", "civic_issue", "event"} or not source_id:
        raise HTTPException(status_code=400, detail="Valid source_type and source_id required.")
    if target_lang not in SUPPORTED_TARGET_LANGUAGES:
        raise HTTPException(status_code=400, detail="Unsupported target language. Supported: en, hi, mr.")
    if raw_source is not None:
        if not isinstance(raw_source, str) or raw_source.strip().lower() not in SUPPORTED_SOURCE_LANGUAGES:
            raise HTTPException(status_code=400, detail="Unsupported source language. Supported: auto, en, hi, mr.")
        req_source_lang = raw_source.strip().lower()
    else:
        req_source_lang = ""

    def _lookup(conn):
        viewer = get_current_user(conn, request)
        row = _fetch_translatable_source(conn, source_type, source_id, viewer)
        if not row:
            raise HTTPException(status_code=404, detail="Source item not found.")

        row_lang = str(row["language"] or "auto").strip().lower()
        source_lang = req_source_lang or (row_lang if row_lang in SUPPORTED_SOURCE_LANGUAGES else "auto")
        title = row["title"]
        desc = row["body"] or ""
        ai_ok = is_ai_enabled(conn)
        content_hash = compute_translation_content_hash(title, desc, source_lang, ai_enabled=ai_ok)

        cached = conn.execute(
            "SELECT * FROM translations WHERE source_type = ? AND source_id = ? AND target_language = ?",
            (source_type, source_id, target_lang),
        ).fetchone()
        cached_payload = None
        if cached and cached["content_hash"] == content_hash:
            cached_payload = dict(cached)
            cached_payload["cached"] = True

        return {
            "viewer_id": viewer["id"] if viewer else None,
            "ai_enabled": ai_ok,
            "title": title,
            "body": desc,
            "source_lang": source_lang,
            "content_hash": content_hash,
            "cached": cached_payload,
        }

    lookup = await run_db_async(_lookup)
    if lookup["cached"]:
        return JSONResponse(lookup["cached"])

    # Enforce tighter cache-miss rate limits to prevent unauthenticated external API abuse
    if is_rate_limit_enabled():
        client_ip = get_client_ip(request)
        if lookup["viewer_id"]:
            allowed, retry_after = rate_limiter.check(
                f"translate_miss_user:{lookup['viewer_id']}", limit=20, window_seconds=60
            )
        else:
            allowed, retry_after = rate_limiter.check(
                f"translate_miss_anon:{client_ip}", limit=8, window_seconds=60
            )
        if not allowed:
            return JSONResponse(
                {"detail": "Translation rate limit exceeded. Please wait before translating more items."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )

    t_title, t_body, provider = await generate_translation(
        lookup["title"],
        lookup["body"],
        target_lang,
        source_lang=lookup["source_lang"],
        ai_enabled=lookup["ai_enabled"],
    )
    content_hash = lookup["content_hash"]

    def _store(conn):
        tid = new_id()
        conn.execute(
            """
            INSERT INTO translations (
                id, source_type, source_id, target_language, translated_title, translated_body, provider, content_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_type, source_id, target_language) DO UPDATE SET
                translated_title = excluded.translated_title,
                translated_body = excluded.translated_body,
                provider = excluded.provider,
                content_hash = excluded.content_hash,
                created_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
            """,
            (tid, source_type, source_id, target_lang, t_title, t_body, provider, content_hash),
        )
        return {
            "source_type": source_type,
            "source_id": source_id,
            "target_language": target_lang,
            "translated_title": t_title,
            "translated_body": t_body,
            "provider": provider,
            "cached": False,
        }

    return JSONResponse(await run_db_async(_store))


# ---------------- MODERATION APPEALS ---------------- #

SUPPORTED_APPEAL_TARGETS = {"post", "event", "civic_issue", "story", "account", "user"}


def _validate_and_describe_appeal_target(conn, user: dict[str, Any], target_type: str, target_id: str) -> str:
    if target_type == "post":
        row = conn.execute(
            "SELECT id, author_id, caption, visibility, verification_status FROM posts WHERE id = ?",
            (target_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Target post not found.")
        if row["author_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="You can only submit appeals for your own posts.")
        if row["visibility"] != "removed" and row["verification_status"] not in {"under_review", "disputed", "false_misleading"}:
            raise HTTPException(status_code=400, detail="Only removed or flagged posts are eligible for an appeal.")
        return row["caption"]

    if target_type == "event":
        row = conn.execute(
            "SELECT id, organizer_id, title, moderation_status FROM events WHERE id = ?",
            (target_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Target event not found.")
        if row["organizer_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="You can only submit appeals for your own events.")
        if row["moderation_status"] not in {"changes_requested", "rejected", "removed"}:
            raise HTTPException(status_code=400, detail="Only rejected, removed, or changes-requested events can be appealed.")
        return row["title"]

    if target_type == "civic_issue":
        row = conn.execute(
            "SELECT id, reporter_id, title, is_removed FROM civic_issues WHERE id = ?",
            (target_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Target civic issue not found.")
        if row["reporter_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="You can only submit appeals for civic issues you reported.")
        if not row["is_removed"]:
            raise HTTPException(status_code=400, detail="Only removed civic issues are eligible for an appeal.")
        return row["title"]

    if target_type == "story":
        row = conn.execute(
            "SELECT id, created_by, title, is_removed FROM live_stories WHERE id = ?",
            (target_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Target live story not found.")
        if row["created_by"] != user["id"]:
            raise HTTPException(status_code=403, detail="You can only submit appeals for live stories you created.")
        if not row["is_removed"]:
            raise HTTPException(status_code=400, detail="Only removed live stories are eligible for an appeal.")
        return row["title"]

    # account / user appeal
    if target_id != user["id"]:
        raise HTTPException(status_code=403, detail="You can only submit account appeals for your own account.")
    if not (user.get("is_suspended") or user.get("is_banned")):
        raise HTTPException(status_code=400, detail="Your account has no active suspension or restriction to appeal.")
    return f"Account @{user['username']}"


async def appeals_route(request: Request):
    if request.method == "GET":
        def _list(conn):
            user = require_user(conn, request)
            appeal_rows = conn.execute(
                """
                SELECT a.*, rev.username AS reviewer_username
                FROM moderation_appeals a
                LEFT JOIN users rev ON rev.id = a.reviewed_by
                WHERE a.user_id = ?
                ORDER BY a.created_at DESC
                """,
                (user["id"],),
            ).fetchall()
            appeals = []
            pending_pairs: set[tuple[str, str]] = set()
            for r in appeal_rows:
                d = dict(r)
                if d["status"] == "pending":
                    pending_pairs.add((d["target_type"], d["target_id"]))
                label = d["target_id"]
                if d["target_type"] == "post":
                    pr = conn.execute("SELECT caption FROM posts WHERE id = ?", (d["target_id"],)).fetchone()
                    if pr:
                        label = pr["caption"]
                elif d["target_type"] == "event":
                    er = conn.execute("SELECT title FROM events WHERE id = ?", (d["target_id"],)).fetchone()
                    if er:
                        label = er["title"]
                elif d["target_type"] == "civic_issue":
                    cr = conn.execute("SELECT title FROM civic_issues WHERE id = ?", (d["target_id"],)).fetchone()
                    if cr:
                        label = cr["title"]
                elif d["target_type"] == "story":
                    sr = conn.execute("SELECT title FROM live_stories WHERE id = ?", (d["target_id"],)).fetchone()
                    if sr:
                        label = sr["title"]
                d["target_label"] = label
                appeals.append(d)

            eligible: list[dict[str, str]] = []
            for pr in conn.execute(
                """
                SELECT id, caption, visibility, verification_status
                FROM posts
                WHERE author_id = ?
                  AND (visibility = 'removed' OR verification_status IN ('under_review', 'disputed', 'false_misleading'))
                ORDER BY updated_at DESC LIMIT 30
                """,
                (user["id"],),
            ).fetchall():
                if ("post", pr["id"]) not in pending_pairs:
                    st_label = "Removed" if pr["visibility"] == "removed" else pr["verification_status"].replace("_", " ").title()
                    eligible.append({
                        "target_type": "post",
                        "target_id": pr["id"],
                        "label": pr["caption"],
                        "status_label": st_label,
                    })
            for er in conn.execute(
                """
                SELECT id, title, moderation_status
                FROM events
                WHERE organizer_id = ?
                  AND moderation_status IN ('changes_requested', 'rejected', 'removed')
                ORDER BY updated_at DESC LIMIT 20
                """,
                (user["id"],),
            ).fetchall():
                if ("event", er["id"]) not in pending_pairs:
                    eligible.append({
                        "target_type": "event",
                        "target_id": er["id"],
                        "label": er["title"],
                        "status_label": er["moderation_status"].replace("_", " ").title(),
                    })
            for cr in conn.execute(
                "SELECT id, title FROM civic_issues WHERE reporter_id = ? AND is_removed = 1 ORDER BY updated_at DESC LIMIT 10",
                (user["id"],),
            ).fetchall():
                if ("civic_issue", cr["id"]) not in pending_pairs:
                    eligible.append({
                        "target_type": "civic_issue",
                        "target_id": cr["id"],
                        "label": cr["title"],
                        "status_label": "Removed",
                    })
            for sr in conn.execute(
                "SELECT id, title FROM live_stories WHERE created_by = ? AND is_removed = 1 ORDER BY updated_at DESC LIMIT 10",
                (user["id"],),
            ).fetchall():
                if ("story", sr["id"]) not in pending_pairs:
                    eligible.append({
                        "target_type": "story",
                        "target_id": sr["id"],
                        "label": sr["title"],
                        "status_label": "Removed",
                    })

            return {"appeals": appeals, "eligible_targets": eligible}

        return JSONResponse(await run_db_async(_list))

    await run_db_async(lambda conn: require_user(conn, request))
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Valid JSON payload is required.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Appeal payload must be a JSON object.")

    target_type = str(body.get("target_type", "post")).strip().lower()
    target_id = str(body.get("target_id", "")).strip()
    reason = str(body.get("reason", "")).strip()

    if target_type not in SUPPORTED_APPEAL_TARGETS:
        raise HTTPException(
            status_code=400,
            detail="Unsupported target_type. Allowed values: post, event, civic_issue, story, account.",
        )
    if not target_id or len(target_id) > 120:
        raise HTTPException(status_code=400, detail="Valid target_id is required.")
    if len(reason) < 5 or len(reason) > 1500:
        raise HTTPException(status_code=400, detail="Appeal reason must be between 5 and 1500 characters.")

    def _create(conn):
        user = require_user(conn, request)
        target_label = _validate_and_describe_appeal_target(conn, user, target_type, target_id)
        dup = conn.execute(
            """
            SELECT id FROM moderation_appeals
            WHERE user_id = ? AND target_type = ? AND target_id = ? AND status = 'pending'
            """,
            (user["id"], target_type, target_id),
        ).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail="You already have a pending appeal for this item.")

        aid = new_id()
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO moderation_appeals (id, user_id, target_type, target_id, reason, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (aid, user["id"], target_type, target_id, reason, now, now),
        )
        return {"appeal_id": aid, "status": "pending", "target_type": target_type, "target_id": target_id, "target_label": target_label}

    return JSONResponse(await run_db_async(_create), status_code=201)


ecosystem_routes = [
    Route("/api/stories", list_or_create_stories, methods=["GET", "POST"]),
    Route("/api/stories/{story_id}", get_story_detail, methods=["GET"]),
    Route("/api/stories/{story_id}/updates", add_story_update, methods=["POST"]),
    Route("/api/stories/{story_id}/follow", toggle_story_follow, methods=["POST", "DELETE"]),
    Route("/api/stories/{story_id}/save", toggle_story_save, methods=["POST", "DELETE"]),
    Route("/api/stories/{story_id}/ai-summary", story_ai_summary, methods=["POST"]),
    Route("/api/stories/{story_id}/ai-ask", story_ai_ask, methods=["POST"]),
    Route("/api/pulse", prism_pulse, methods=["GET"]),
    Route("/api/groups", list_or_create_groups, methods=["GET", "POST"]),
    Route("/api/groups/{group_id}", group_detail, methods=["GET"]),
    Route("/api/groups/{group_id}/{action:join|leave}", join_or_leave_group, methods=["POST"]),
    Route("/api/groups/{group_id}/posts", create_group_post, methods=["POST"]),
    Route("/api/group-posts/{gp_id}/replies", add_group_reply, methods=["POST"]),
    Route("/api/group-posts/{gp_id}", delete_group_post, methods=["DELETE"]),
    Route("/api/groups/{group_id}/members/{user_id}/manage", manage_group_member, methods=["POST"]),
    Route("/api/civic-issues", list_or_create_civic_issues, methods=["GET", "POST"]),
    Route("/api/civic-issues/{issue_id}", get_civic_issue, methods=["GET"]),
    Route("/api/civic-issues/{issue_id}/support", toggle_civic_support, methods=["POST", "DELETE"]),
    Route("/api/civic-issues/{issue_id}/follow", toggle_civic_follow, methods=["POST", "DELETE"]),
    Route("/api/civic-issues/{issue_id}/updates", add_civic_update, methods=["POST"]),
    Route("/api/civic-issues/{issue_id}/official-response", civic_official_response, methods=["POST"]),
    Route("/api/polls", list_or_create_polls, methods=["GET", "POST"]),
    Route("/api/polls/{poll_id}/vote", vote_poll, methods=["POST"]),
    Route("/api/events", list_or_create_events, methods=["GET", "POST"]),
    Route("/api/events/{event_id}", event_detail_or_update, methods=["GET", "PUT"]),
    Route("/api/events/{event_id}/interested", toggle_event_interested, methods=["POST", "DELETE"]),
    Route("/api/search/all", unified_search, methods=["GET"]),
    Route("/api/ai/suggest-category", ai_suggest_category_route, methods=["POST"]),
    Route("/api/ai/check-duplicate", ai_check_duplicate_route, methods=["POST"]),
    Route("/api/translate", translate_route, methods=["POST"]),
    Route("/api/appeals", appeals_route, methods=["GET", "POST"]),
]
