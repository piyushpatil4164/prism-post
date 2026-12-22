import io
import math
import os
import re
import smtplib
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import anyio
from PIL import Image, ImageOps
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException

from app.config import settings
from app.database import new_id

HASHTAG_RE = re.compile(r"#([A-Za-z0-9_]{2,40})")
_ISO_DATE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:\d{2})?)?$"
)
VALID_VERIFICATION_STATUSES = {"community_submitted", "under_review", "verified", "disputed", "corrected"}
VALID_POST_TYPES = {"text", "image", "photo", "video"}


def parse_int_query(raw: str | None, name: str, default: int, minimum: int, maximum: int) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid integer value for '{name}'.")
    if val < minimum:
        raise HTTPException(status_code=400, detail=f"Parameter '{name}' must be >= {minimum}.")
    return min(val, maximum)


def validate_date_param(raw: str | None, name: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if not _ISO_DATE_RE.match(val):
        raise HTTPException(status_code=400, detail=f"Invalid date format for '{name}'. Use YYYY-MM-DD.")
    try:
        datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid calendar date for '{name}'.")
    return val


def validate_date_range(date_from: str | None, date_to: str | None) -> tuple[str, str]:
    df = validate_date_param(date_from, "date_from")
    dt = validate_date_param(date_to, "date_to")
    if df and dt:
        df_cmp = f"{df}T00:00:00Z" if len(df) == 10 else df
        dt_cmp = f"{dt}T23:59:59Z" if len(dt) == 10 else dt
        if df_cmp > dt_cmp:
            raise HTTPException(status_code=400, detail="'date_from' cannot be later than 'date_to'.")
    return df, dt


def expand_location_ids(conn: Any, location_id: str) -> list[str]:
    """Return location_id plus all active descendant areas/towns/talukas."""
    seen: list[str] = [location_id]
    queue: list[str] = [location_id]
    while queue:
        curr = queue.pop(0)
        children = conn.execute(
            "SELECT id FROM locations WHERE parent_id = ? AND is_active = 1",
            (curr,),
        ).fetchall()
        for c in children:
            cid = c["id"]
            if cid not in seen:
                seen.append(cid)
                queue.append(cid)
    return seen


def expand_category_ids(conn: Any, category_id: str) -> list[str]:
    """Resolve a category id/slug and include active child categories."""
    root = conn.execute(
        "SELECT id FROM categories WHERE (id = ? OR LOWER(slug) = LOWER(?)) AND is_active = 1",
        (category_id, category_id),
    ).fetchone()
    root_id = root["id"] if root else category_id
    seen: list[str] = [root_id]
    queue: list[str] = [root_id]
    while queue:
        curr = queue.pop(0)
        children = conn.execute(
            "SELECT id FROM categories WHERE parent_id = ? AND is_active = 1",
            (curr,),
        ).fetchall()
        for c in children:
            cid = c["id"]
            if cid not in seen:
                seen.append(cid)
                queue.append(cid)
    return seen


def apply_location_filters(
    conn: Any,
    where: list[str],
    params: list[Any],
    *,
    loc_col: str,
    label_col: str | None = None,
    loc_alias: str = "l",
    location_id: str = "",
    country: str = "",
    state: str = "",
    city: str = "",
    area: str = "",
) -> None:
    """Apply hierarchical location_id, country, state, city, and area filters consistently."""
    if location_id:
        loc_ids = expand_location_ids(conn, location_id)
        ph = ",".join("?" for _ in loc_ids)
        where.append(f"{loc_col} IN ({ph})")
        params.extend(loc_ids)
    if country:
        where.append(f"LOWER({loc_alias}.country) = LOWER(?)")
        params.append(country)
    if state:
        where.append(f"LOWER({loc_alias}.state) = LOWER(?)")
        params.append(state)
    if city:
        where.append(
            f"(LOWER({loc_alias}.district) = LOWER(?) "
            f"OR ({loc_alias}.area_type IN ('city', 'district', 'taluka', 'town') AND LOWER({loc_alias}.name) = LOWER(?)) "
            f"OR EXISTS (SELECT 1 FROM locations lp WHERE lp.id = {loc_alias}.parent_id AND LOWER(lp.name) = LOWER(?)))"
        )
        params.extend([city, city, city])
    if area:
        matched = conn.execute(
            "SELECT id FROM locations WHERE (id = ? OR LOWER(slug) = LOWER(?) OR LOWER(name) = LOWER(?)) AND is_active = 1 LIMIT 1",
            (area, area, area),
        ).fetchone()
        if matched:
            area_ids = expand_location_ids(conn, matched["id"])
            ph = ",".join("?" for _ in area_ids)
            where.append(f"{loc_col} IN ({ph})")
            params.extend(area_ids)
        elif label_col:
            like_a = f"%{area}%"
            where.append(f"(LOWER({loc_alias}.name) LIKE LOWER(?) OR LOWER(COALESCE({label_col}, '')) LIKE LOWER(?))")
            params.extend([like_a, like_a])
        else:
            where.append(f"LOWER({loc_alias}.name) LIKE LOWER(?)")
            params.append(f"%{area}%")


def normalize_post_type(post_type: str, media_type: str) -> str:
    """Validate and normalize post_type / media_type filter values."""
    pt = post_type.strip().lower()
    mt = media_type.strip().lower()
    if pt and pt not in VALID_POST_TYPES:
        raise HTTPException(status_code=400, detail="Invalid post_type filter. Use text, photo, image, or video.")
    if mt and mt not in VALID_POST_TYPES:
        raise HTTPException(status_code=400, detail="Invalid media_type filter. Use text, photo, image, or video.")
    norm_pt = "image" if pt == "photo" else pt
    norm_mt = "image" if mt == "photo" else mt
    if norm_pt and norm_mt and norm_pt != norm_mt:
        raise HTTPException(status_code=400, detail="Conflicting post_type and media_type filters.")
    return norm_pt or norm_mt


def extract_hashtags(text: str) -> list[str]:
    seen: set[str] = set()
    tags: list[str] = []
    for match in HASHTAG_RE.findall(text or ""):
        low = match.lower()
        if low not in seen:
            seen.add(low)
            tags.append(low)
    return tags[:15]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def send_email_or_log(to_email: str, subject: str, body: str) -> bool:
    """Send email via SMTP when configured; returns True if SMTP sent, False if running in local preview mode."""
    if not settings.SMTP_HOST:
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.SMTP_FROM
    msg["To"] = to_email
    msg.set_content(body)
    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=10) as server:
        server.starttls()
        if settings.SMTP_USER:
            server.login(settings.SMTP_USER, settings.SMTP_PASS)
        server.send_message(msg)
    return True


def _detect_video_signature(head: bytes, content_type: str) -> tuple[bool, str]:
    if content_type == "video/mp4" or content_type == "video/quicktime":
        if b"ftyp" in head[:32]:
            ext = ".mov" if content_type == "video/quicktime" else ".mp4"
            return True, ext
    if content_type == "video/webm":
        if head.startswith(b"\x1a\x45\xdf\xa3"):
            return True, ".webm"
    return False, ""


def _save_image_sync(raw_bytes: bytes, content_type: str, file_id: str) -> dict[str, Any]:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.verify()
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        fmt = (img.format or "PNG").upper()
        ext = ".jpg" if fmt == "JPEG" else f".{fmt.lower()}"
        if fmt not in {"JPEG", "PNG", "WEBP", "GIF"}:
            raise HTTPException(status_code=400, detail="Unsupported image format.")
        width, height = img.size
        out_name = f"{file_id}{ext}"
        out_path = settings.UPLOADS_DIR / out_name
        if fmt == "GIF":
            out_path.write_bytes(raw_bytes)
        else:
            # Strip EXIF metadata (including GPS coordinates) for user privacy
            clean_img = img.convert("RGB") if fmt == "JPEG" else img
            save_kwargs = {"optimize": True}
            if fmt == "JPEG":
                save_kwargs["quality"] = 88
            clean_img.save(out_path, format=fmt, **save_kwargs)
        final_size = out_path.stat().st_size

    return {
        "media_type": "image",
        "file_path": f"uploads/{out_name}",
        "url": f"/uploads/{out_name}",
        "thumbnail_url": f"/uploads/{out_name}",
        "mime_type": content_type,
        "file_size": final_size,
        "width": width,
        "height": height,
    }


def _save_avatar_sync(raw_bytes: bytes) -> str:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.verify()
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((512, 512))
        settings.UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        out_name = f"avatar_{new_id()}.jpg"
        out_path = settings.UPLOADS_DIR / out_name
        img.save(out_path, format="JPEG", quality=88, optimize=True)
        return f"/uploads/{out_name}"


async def save_uploaded_media(upload: UploadFile) -> dict[str, Any]:
    try:
        raw_bytes = await upload.read()
    finally:
        await upload.close()

    size = len(raw_bytes)
    if size == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    content_type = (upload.content_type or "").lower().split(";")[0].strip()
    settings.UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    file_id = new_id()

    if content_type in settings.ALLOWED_IMAGE_MIMES:
        if size > settings.MAX_IMAGE_BYTES:
            raise HTTPException(status_code=400, detail="Image exceeds the 10 MB limit.")
        try:
            return await anyio.to_thread.run_sync(_save_image_sync, raw_bytes, content_type, file_id)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid or corrupted image file.")

    if content_type in settings.ALLOWED_VIDEO_MIMES:
        if size > settings.MAX_VIDEO_BYTES:
            raise HTTPException(status_code=400, detail="Video exceeds the 50 MB limit.")
        ok, ext = _detect_video_signature(raw_bytes[:64], content_type)
        if not ok:
            raise HTTPException(status_code=400, detail="Invalid video file signature. Allowed: MP4, WebM, MOV.")
        out_name = f"{file_id}{ext}"
        out_path = settings.UPLOADS_DIR / out_name
        await anyio.to_thread.run_sync(out_path.write_bytes, raw_bytes)
        return {
            "media_type": "video",
            "file_path": f"uploads/{out_name}",
            "url": f"/uploads/{out_name}",
            "thumbnail_url": "",
            "mime_type": content_type,
            "file_size": size,
            "width": None,
            "height": None,
        }

    raise HTTPException(
        status_code=400,
        detail="Unsupported file type. Upload JPEG, PNG, WebP, GIF images or MP4, WebM, MOV videos.",
    )


async def save_avatar_image(upload: UploadFile) -> str:
    try:
        raw_bytes = await upload.read()
    finally:
        await upload.close()
    if len(raw_bytes) == 0 or len(raw_bytes) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Avatar image must be non-empty and under 5 MB.")
    try:
        return await anyio.to_thread.run_sync(_save_avatar_sync, raw_bytes)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid profile image.")


def create_notification(
    conn: Any,
    user_id: str,
    notif_type: str,
    title: str,
    body: str,
    actor_id: str | None = None,
    post_id: str | None = None,
    link_url: str = "",
    skip_pref_check: bool = False,
) -> None:
    if actor_id and actor_id == user_id:
        return

    pref_col_map = {
        "like": "notify_likes",
        "comment": "notify_comments",
        "reply": "notify_replies",
        "follow": "notify_follows",
        "location_update": "notify_location_updates",
        "category_update": "notify_category_updates",
        "breaking_news": "notify_breaking_news",
        "story_update": "notify_story_updates",
        "civic_update": "notify_civic_updates",
        "group_activity": "notify_group_activity",
        "poll_activity": "notify_poll_activity",
        "event_reminder": "notify_events",
    }
    pref_col = None if skip_pref_check else pref_col_map.get(notif_type)
    if pref_col:
        row = conn.execute(f"SELECT {pref_col} AS enabled FROM user_preferences WHERE user_id = ?", (user_id,)).fetchone()
        if row and not row["enabled"]:
            return

    conn.execute(
        """
        INSERT INTO notifications (id, user_id, actor_id, type, title, body, link_url, post_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (new_id(), user_id, actor_id, notif_type, title, body, link_url, post_id),
    )


def enrich_posts(
    conn: Any,
    post_rows: list[Any],
    viewer: dict[str, Any] | None = None,
    include_real_author_for_mod: bool = False,
) -> list[dict[str, Any]]:
    if not post_rows:
        return []

    viewer_id = viewer["id"] if viewer else None
    viewer_role = viewer["role"] if viewer else "guest"
    can_see_mod_author = include_real_author_for_mod and viewer_role in {"moderator", "admin"}

    post_ids = [r["id"] for r in post_rows]
    placeholders = ",".join("?" for _ in post_ids)

    media_rows = conn.execute(
        f"SELECT * FROM post_media WHERE post_id IN ({placeholders}) ORDER BY sort_order ASC",
        post_ids,
    ).fetchall()
    media_by_post: dict[str, list[dict[str, Any]]] = {}
    for m in media_rows:
        media_by_post.setdefault(m["post_id"], []).append(dict(m))

    tag_rows = conn.execute(
        f"""
        SELECT ph.post_id, h.tag
        FROM post_hashtags ph
        JOIN hashtags h ON h.id = ph.hashtag_id
        WHERE ph.post_id IN ({placeholders})
        """,
        post_ids,
    ).fetchall()
    tags_by_post: dict[str, list[str]] = {}
    for t in tag_rows:
        tags_by_post.setdefault(t["post_id"], []).append(t["tag"])

    liked_set: set[str] = set()
    saved_set: set[str] = set()
    following_set: set[str] = set()
    if viewer_id:
        for row in conn.execute(
            f"SELECT post_id FROM likes WHERE user_id = ? AND post_id IN ({placeholders})",
            [viewer_id, *post_ids],
        ).fetchall():
            liked_set.add(row["post_id"])
        for row in conn.execute(
            f"SELECT post_id FROM saved_posts WHERE user_id = ? AND post_id IN ({placeholders})",
            [viewer_id, *post_ids],
        ).fetchall():
            saved_set.add(row["post_id"])
        author_ids = list({r["author_id"] for r in post_rows})
        if author_ids:
            ap = ",".join("?" for _ in author_ids)
            for row in conn.execute(
                f"SELECT following_id FROM followers WHERE follower_id = ? AND following_id IN ({ap})",
                [viewer_id, *author_ids],
            ).fetchall():
                following_set.add(row["following_id"])

    ev_rows = conn.execute(
        f"SELECT post_id, COUNT(*) AS cnt FROM verification_records WHERE post_id IN ({placeholders}) GROUP BY post_id",
        post_ids,
    ).fetchall()
    ev_counts = {r["post_id"]: r["cnt"] for r in ev_rows}

    result: list[dict[str, Any]] = []
    for r in post_rows:
        d = dict(r)
        is_anon = bool(d.get("is_anonymous"))
        is_owner = viewer_id is not None and d["author_id"] == viewer_id

        if is_anon:
            author_obj = {
                "id": None,
                "username": "anonymous",
                "display_name": "Anonymous Citizen Reporter",
                "avatar_url": "",
                "is_verified_badge": False,
                "is_anonymous": True,
            }
            if can_see_mod_author:
                author_obj["mod_attributed_username"] = d.get("author_username")
                author_obj["mod_attributed_user_id"] = d.get("author_id")
        else:
            author_obj = {
                "id": d["author_id"],
                "username": d.get("author_username"),
                "display_name": d.get("author_display_name") or d.get("author_username"),
                "avatar_url": d.get("author_avatar_url") or "",
                "is_verified_badge": bool(d.get("author_verified_badge")),
                "is_anonymous": False,
            }

        result.append(
            {
                "id": d["id"],
                "caption": d["caption"],
                "description": d["description"],
                "category": {
                    "id": d["category_id"],
                    "name": d.get("category_name"),
                    "slug": d.get("category_slug"),
                    "color": d.get("category_color"),
                    "subcategory": d.get("subcategory") or "",
                },
                "subcategory": d.get("subcategory") or "",
                "location": {
                    "id": d["location_id"],
                    "name": d.get("location_name"),
                    "slug": d.get("location_slug"),
                    "district": d.get("location_district"),
                    "state": d.get("location_state"),
                    "country": d.get("location_country"),
                    "label": d.get("location_label") or d.get("location_name"),
                    "is_approximate": bool(d.get("is_approximate_location")),
                    "latitude": d.get("location_latitude") if d.get("is_approximate_location") else (d.get("latitude") or d.get("location_latitude")),
                    "longitude": d.get("location_longitude") if d.get("is_approximate_location") else (d.get("longitude") or d.get("location_longitude")),
                },
                "author": author_obj,
                "is_owner": is_owner,
                "visibility": d["visibility"],
                "is_anonymous": is_anon,
                "verification_status": d["verification_status"],
                "is_breaking": bool(d["is_breaking"]),
                "is_sensitive": bool(d["is_sensitive"]),
                "language": d.get("language") or "en",
                "story_id": d.get("story_id"),
                "likes_count": d["likes_count"],
                "comments_count": d["comments_count"],
                "shares_count": d["shares_count"],
                "evidence_count": ev_counts.get(d["id"], 0),
                "is_liked": d["id"] in liked_set,
                "is_saved": d["id"] in saved_set,
                "is_following_author": (not is_anon) and (d["author_id"] in following_set),
                "hashtags": tags_by_post.get(d["id"], []),
                "media": media_by_post.get(d["id"], []),
                "created_at": d["created_at"],
                "updated_at": d["updated_at"],
            }
        )
    return result


def recompute_reputation(conn: Any, user_id: str, persist: bool = True) -> dict[str, Any]:
    """Compute transparent contributor reputation from verified reports, accepted evidence, and corrections (never likes/followers)."""
    verified_posts = conn.execute(
        "SELECT COUNT(*) AS c FROM posts WHERE author_id = ? AND verification_status = 'verified' AND visibility <> 'removed'",
        (user_id,),
    ).fetchone()["c"]
    accepted_ev = conn.execute(
        "SELECT COUNT(*) AS c FROM verification_records WHERE submitted_by = ? AND record_type = 'evidence' AND status = 'accepted'",
        (user_id,),
    ).fetchone()["c"]
    accepted_corr = conn.execute(
        "SELECT COUNT(*) AS c FROM verification_records WHERE submitted_by = ? AND record_type = 'correction' AND status = 'accepted'",
        (user_id,),
    ).fetchone()["c"]
    comments = conn.execute(
        "SELECT COUNT(*) AS c FROM comments WHERE author_id = ? AND is_deleted = 0",
        (user_id,),
    ).fetchone()["c"]

    score = verified_posts * 25 + accepted_ev * 15 + accepted_corr * 20 + min(comments, 50) * 2
    if persist:
        conn.execute(
            """
            INSERT INTO reporter_reputation (user_id, score, verified_posts_count, accepted_evidence_count, accepted_corrections_count, constructive_comments_count)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                score = excluded.score,
                verified_posts_count = excluded.verified_posts_count,
                accepted_evidence_count = excluded.accepted_evidence_count,
                accepted_corrections_count = excluded.accepted_corrections_count,
                constructive_comments_count = excluded.constructive_comments_count,
                updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
            """,
            (user_id, score, verified_posts, accepted_ev, accepted_corr, comments),
        )
    return {
        "score": score,
        "verified_posts_count": verified_posts,
        "accepted_evidence_count": accepted_ev,
        "accepted_corrections_count": accepted_corr,
        "constructive_comments_count": comments,
    }
