import hashlib
import hmac
import io
import logging
import math
import os
import re
import secrets
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import anyio
import httpx
from PIL import Image, ImageOps
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException

from app.config import settings
from app.database import new_id

email_logger = logging.getLogger("prism_post.email")

VALID_EMAIL_PROVIDERS = {"auto", "apps_script", "smtp", "disabled"}
VALID_TRANSACTIONAL_EMAIL_TYPES = {"verify_email", "resend_verification", "password_reset", "transactional"}
_EMAIL_SINGLE_ADDR_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
_APPS_SCRIPT_TIMEOUT_SECONDS = 12.0
_MAX_EMAIL_SUBJECT_CHARS = 200
_MAX_EMAIL_BODY_CHARS = 4000
_MAX_APPS_SCRIPT_REDIRECTS = 3
_ALLOWED_APPS_SCRIPT_HOSTS = {"script.google.com", "script.googleusercontent.com"}

HASHTAG_RE = re.compile(r"#([A-Za-z0-9_]{2,40})")
_ISO_DATE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:\d{2})?)?$"
)
VALID_VERIFICATION_STATUSES = {
    "community_submitted",
    "under_review",
    "verified",
    "disputed",
    "corrected",
    "false_misleading",
}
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


def expand_category_ancestors(conn: Any, category_id: str) -> list[str]:
    """Return category_id plus all active ancestor category IDs safely without cycles."""
    rows = conn.execute("SELECT id, parent_id FROM categories WHERE is_active = 1").fetchall()
    parent_by_id = {r["id"]: r["parent_id"] for r in rows}
    seen: list[str] = [category_id]
    curr = parent_by_id.get(category_id)
    while curr and curr in parent_by_id and curr not in seen:
        seen.append(curr)
        curr = parent_by_id.get(curr)
    return seen


def expand_followed_category_ids(conn: Any, user_id: str) -> list[str]:
    """Expand a user's followed categories to include all active descendant category IDs."""
    followed = [
        r["category_id"]
        for r in conn.execute("SELECT category_id FROM category_follows WHERE user_id = ?", (user_id,)).fetchall()
    ]
    if not followed:
        return []
    rows = conn.execute("SELECT id, parent_id FROM categories WHERE is_active = 1").fetchall()
    children_map: dict[str, list[str]] = {}
    for r in rows:
        if r["parent_id"]:
            children_map.setdefault(r["parent_id"], []).append(r["id"])
    seen: list[str] = []
    seen_set: set[str] = set()
    queue: list[str] = []
    for cid in followed:
        if cid not in seen_set:
            seen_set.add(cid)
            seen.append(cid)
            queue.append(cid)
    while queue:
        curr = queue.pop(0)
        for child_id in children_map.get(curr, []):
            if child_id not in seen_set:
                seen_set.add(child_id)
                seen.append(child_id)
                queue.append(child_id)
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
    smtp_host = settings.get_smtp_host()
    if not smtp_host:
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.SMTP_FROM
    msg["To"] = to_email
    msg.set_content(body)
    with smtplib.SMTP(smtp_host, settings.SMTP_PORT, timeout=10) as server:
        server.starttls()
        if settings.SMTP_USER:
            server.login(settings.SMTP_USER, settings.SMTP_PASS)
        server.send_message(msg)
    return True


def _validate_apps_script_endpoint_url(url: str) -> str | None:
    """Validate that the configured Apps Script URL targets Google's HTTPS /macros/s/.../exec endpoint."""
    cleaned = (url or "").strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return None
    parsed = urlsplit(cleaned)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or host != "script.google.com"
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or not parsed.path.startswith("/macros/s/")
        or not parsed.path.endswith("/exec")
        or parsed.query
        or parsed.fragment
    ):
        return None
    return cleaned


def _is_trusted_apps_script_redirect(url: Any) -> bool:
    if not url:
        return False
    parsed = urlsplit(str(url))
    host = (parsed.hostname or "").lower()
    return (
        parsed.scheme == "https"
        and host in _ALLOWED_APPS_SCRIPT_HOSTS
        and parsed.port is None
        and parsed.username is None
        and parsed.password is None
    )


def _validate_transactional_email(
    to_email: str,
    subject: str,
    body: str,
    email_type: str,
) -> tuple[str, str, str, str] | None:
    clean_to = (to_email or "").strip()
    if (
        not clean_to
        or len(clean_to) > 254
        or any(ch in clean_to for ch in "\r\n,;<>")
        or not _EMAIL_SINGLE_ADDR_RE.match(clean_to)
    ):
        return None
    clean_type = (email_type or "transactional").strip().lower()
    if clean_type not in VALID_TRANSACTIONAL_EMAIL_TYPES:
        return None
    clean_subject = re.sub(r"[\r\n]+", " ", (subject or "").strip())
    if not clean_subject or len(clean_subject) > _MAX_EMAIL_SUBJECT_CHARS:
        return None
    clean_body = (body or "").strip()
    if not clean_body or len(clean_body) > _MAX_EMAIL_BODY_CHARS:
        return None
    return clean_to, clean_subject, clean_body, clean_type


def build_apps_script_email_payload(
    *,
    to_email: str,
    subject: str,
    body: str,
    email_type: str,
    secret: str,
    timestamp: int | None = None,
    nonce: str | None = None,
) -> dict[str, Any]:
    """Build signed HTTPS payload for Google Apps Script with timestamp + nonce replay protection."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    req_nonce = nonce or secrets.token_urlsafe(16)
    subject_hash = hashlib.sha256(subject.encode("utf-8")).hexdigest()
    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    canonical = f"{ts}\n{req_nonce}\n{email_type}\n{to_email}\n{subject_hash}\n{body_hash}"
    signature = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "to": to_email,
        "subject": subject,
        "body": body,
        "email_type": email_type,
        "timestamp": ts,
        "nonce": req_nonce,
        "signature": signature,
    }


def _resolve_email_provider() -> str:
    mode = settings.get_email_provider()
    if mode in {"disabled", "none", "off"}:
        return "disabled"
    if mode not in VALID_EMAIL_PROVIDERS:
        email_logger.warning("Unsupported EMAIL_PROVIDER setting '%s'; disabling outbound email", mode[:32])
        return "disabled"
    has_apps_script = bool(settings.get_apps_script_email_url() and settings.get_apps_script_email_secret())
    has_smtp = bool(settings.get_smtp_host())
    if mode == "apps_script":
        return "apps_script" if has_apps_script else "disabled"
    if mode == "smtp":
        return "smtp" if has_smtp else "disabled"
    if has_apps_script:
        return "apps_script"
    if has_smtp:
        return "smtp"
    return "disabled"


async def _send_via_apps_script(
    to_email: str,
    subject: str,
    body: str,
    email_type: str,
) -> bool:
    endpoint_url = _validate_apps_script_endpoint_url(settings.get_apps_script_email_url())
    secret = settings.get_apps_script_email_secret()
    if not endpoint_url or not secret:
        email_logger.warning("Apps Script email URL/secret missing or invalid; email skipped")
        return False

    payload = build_apps_script_email_payload(
        to_email=to_email,
        subject=subject,
        body=body,
        email_type=email_type,
        secret=secret,
    )
    expected_nonce = payload["nonce"]
    current_url = endpoint_url

    try:
        async with httpx.AsyncClient(timeout=_APPS_SCRIPT_TIMEOUT_SECONDS, follow_redirects=False) as client:
            resp = await client.post(
                current_url,
                json=payload,
                headers={"Accept": "application/json"},
            )
            hops = 0
            while resp.status_code in {301, 302, 303}:
                if hops >= _MAX_APPS_SCRIPT_REDIRECTS:
                    email_logger.warning("Apps Script email delivery aborted after excessive redirects")
                    return False
                location = (resp.headers.get("location") or "").strip()
                if not location:
                    email_logger.warning("Apps Script redirect missing Location header (HTTP %d)", resp.status_code)
                    return False
                next_url = urljoin(current_url, location)
                if not _is_trusted_apps_script_redirect(next_url):
                    email_logger.warning("Apps Script redirect blocked due to untrusted target host")
                    return False
                current_url = next_url
                hops += 1
                # Convert POST->GET on 301/302/303 so signed body is sent only to script.google.com
                resp = await client.get(current_url, headers={"Accept": "application/json"})

            if resp.status_code in {307, 308}:
                email_logger.warning("Apps Script email delivery rejected unexpected redirect status HTTP %d", resp.status_code)
                return False
    except httpx.TimeoutException:
        email_logger.warning("Apps Script email delivery timed out (%s)", email_type)
        return False
    except httpx.HTTPError as exc:
        email_logger.warning("Apps Script email delivery HTTP failure (%s)", type(exc).__name__)
        return False

    resp_url = getattr(resp, "url", None)
    if resp_url and not _is_trusted_apps_script_redirect(resp_url):
        email_logger.warning("Apps Script final response originated from untrusted URL")
        return False

    if resp.status_code != 200:
        email_logger.warning("Apps Script email delivery returned HTTP %d", resp.status_code)
        return False

    try:
        data = resp.json()
    except ValueError:
        email_logger.warning("Apps Script email delivery returned non-JSON response")
        return False

    if not isinstance(data, dict) or data.get("status") != "success":
        err_code = str(data.get("code", "unknown_error"))[:40] if isinstance(data, dict) else "invalid_payload"
        email_logger.warning("Apps Script email delivery failed (%s)", err_code)
        return False

    if "nonce" in data and not secrets.compare_digest(str(data.get("nonce", "")), expected_nonce):
        email_logger.warning("Apps Script response failed nonce verification")
        return False

    return True


async def send_email_async(
    to_email: str,
    subject: str,
    body: str,
    *,
    email_type: str = "transactional",
) -> bool:
    """Send transactional email outside DB transactions via configured Apps Script or SMTP provider."""
    provider = _resolve_email_provider()
    if provider == "disabled":
        return False

    validated = _validate_transactional_email(to_email, subject, body, email_type)
    if not validated:
        email_logger.warning("Transactional email rejected local validation (%s)", email_type)
        return False
    clean_to, clean_subject, clean_body, clean_type = validated

    if provider == "apps_script":
        return await _send_via_apps_script(clean_to, clean_subject, clean_body, clean_type)

    try:
        return await anyio.to_thread.run_sync(send_email_or_log, clean_to, clean_subject, clean_body)
    except Exception as exc:
        email_logger.warning("SMTP email delivery failed (%s)", type(exc).__name__)
        return False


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


media_logger = logging.getLogger("prism_post.media")
_UPLOAD_CHUNK_BYTES = 256 * 1024  # 256 KB streaming chunks


async def _read_upload_chunks_bounded(upload: UploadFile, max_bytes: int, limit_error: str) -> bytes:
    """Read an uploaded file in bounded chunks, aborting immediately if max_bytes is exceeded."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=400, detail=limit_error)
        chunks.append(chunk)
    return b"".join(chunks)


async def _stream_video_to_file(upload: UploadFile, content_type: str, file_id: str) -> dict[str, Any]:
    """Stream video upload chunks to a staging file, validating signature and size incrementally."""
    tmp_path = settings.UPLOADS_DIR / f".{file_id}.upload.tmp"
    head_buf = bytearray()
    size = 0
    ext = ""
    sig_checked = False
    tmp_file = None

    try:
        while True:
            chunk = await upload.read(_UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            if size > settings.MAX_VIDEO_BYTES:
                raise HTTPException(status_code=400, detail="Video exceeds the 50 MB limit.")

            if len(head_buf) < 64:
                needed = 64 - len(head_buf)
                head_buf.extend(chunk[:needed])
            if not sig_checked and len(head_buf) >= 32:
                ok, ext = _detect_video_signature(bytes(head_buf), content_type)
                if not ok:
                    raise HTTPException(status_code=400, detail="Invalid video file signature. Allowed: MP4, WebM, MOV.")
                sig_checked = True

            if tmp_file is None:
                tmp_file = open(tmp_path, "wb")
            await anyio.to_thread.run_sync(tmp_file.write, chunk)

        if size == 0:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
        if not sig_checked:
            ok, ext = _detect_video_signature(bytes(head_buf), content_type)
            if not ok:
                raise HTTPException(status_code=400, detail="Invalid video file signature. Allowed: MP4, WebM, MOV.")

        if tmp_file is not None:
            await anyio.to_thread.run_sync(tmp_file.close)
            tmp_file = None

        out_name = f"{file_id}{ext}"
        out_path = settings.UPLOADS_DIR / out_name
        await anyio.to_thread.run_sync(os.replace, tmp_path, out_path)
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
    except BaseException:
        if tmp_file is not None:
            try:
                tmp_file.close()
            except OSError:
                pass
            tmp_file = None
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


async def save_uploaded_media(upload: UploadFile) -> dict[str, Any]:
    content_type = (upload.content_type or "").lower().split(";")[0].strip()
    is_image = content_type in settings.ALLOWED_IMAGE_MIMES
    is_video = content_type in settings.ALLOWED_VIDEO_MIMES
    if not is_image and not is_video:
        await upload.close()
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Upload JPEG, PNG, WebP, GIF images or MP4, WebM, MOV videos.",
        )

    settings.UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    file_id = new_id()

    try:
        if is_image:
            raw_bytes = await _read_upload_chunks_bounded(
                upload,
                settings.MAX_IMAGE_BYTES,
                "Image exceeds the 10 MB limit.",
            )
            if not raw_bytes:
                raise HTTPException(status_code=400, detail="Uploaded file is empty.")
            try:
                return await anyio.to_thread.run_sync(_save_image_sync, raw_bytes, content_type, file_id)
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid or corrupted image file.")

        return await _stream_video_to_file(upload, content_type, file_id)
    finally:
        await upload.close()


async def save_avatar_image(upload: UploadFile) -> str:
    try:
        raw_bytes = await _read_upload_chunks_bounded(
            upload,
            5 * 1024 * 1024,
            "Avatar image must be non-empty and under 5 MB.",
        )
    finally:
        await upload.close()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Avatar image must be non-empty and under 5 MB.")
    try:
        return await anyio.to_thread.run_sync(_save_avatar_sync, raw_bytes)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid profile image.")


def _normalize_upload_refs(file_path: str, url: str = "") -> tuple[str, str, str] | None:
    """Return (basename, 'uploads/<name>', '/uploads/<name>') only for valid local upload references."""
    raw = (file_path or "").strip()
    if not raw and url:
        raw = url.strip().lstrip("/")
    if not raw or "\\" in raw:
        return None
    if raw.startswith("uploads/"):
        rel = raw[len("uploads/"):]
    else:
        rel = raw
    if not rel or "/" in rel or rel in {".", ".."} or ".." in rel:
        return None
    return rel, f"uploads/{rel}", f"/uploads/{rel}"


def is_media_file_referenced(conn: Any, file_path: str, url: str = "") -> bool:
    """Return True if any database record still references the upload file."""
    refs = _normalize_upload_refs(file_path, url)
    if not refs:
        return True
    name, rel_path, pub_url = refs
    checks = (
        ("SELECT 1 FROM post_media WHERE file_path IN (?, ?) OR url IN (?, ?) LIMIT 1", (rel_path, name, pub_url, rel_path)),
        ("SELECT 1 FROM verification_records WHERE media_url IN (?, ?) LIMIT 1", (pub_url, rel_path)),
        ("SELECT 1 FROM story_updates WHERE media_url IN (?, ?) LIMIT 1", (pub_url, rel_path)),
        ("SELECT 1 FROM civic_issues WHERE media_url IN (?, ?) LIMIT 1", (pub_url, rel_path)),
        ("SELECT 1 FROM group_posts WHERE media_url IN (?, ?) LIMIT 1", (pub_url, rel_path)),
        ("SELECT 1 FROM events WHERE media_url IN (?, ?) LIMIT 1", (pub_url, rel_path)),
        ("SELECT 1 FROM profiles WHERE avatar_url IN (?, ?) LIMIT 1", (pub_url, rel_path)),
    )
    for sql, params in checks:
        if conn.execute(sql, params).fetchone():
            return True
    return False


def safe_delete_upload_file(file_path: str) -> bool:
    """Safely delete an unreferenced upload file strictly inside UPLOADS_DIR without following symlinks."""
    refs = _normalize_upload_refs(file_path)
    if not refs:
        media_logger.warning("Skipped unsafe upload cleanup path: %r", file_path)
        return False
    name, _, _ = refs
    try:
        uploads_root = settings.UPLOADS_DIR
        if uploads_root.is_symlink():
            media_logger.warning("Skipped upload cleanup because UPLOADS_DIR is a symlink")
            return False
        uploads_resolved = uploads_root.resolve()
        candidate = uploads_root / name
        if candidate.is_symlink():
            media_logger.warning("Skipped upload cleanup for symlink path: %s", name)
            return False
        candidate_resolved = candidate.resolve()
        if candidate_resolved.parent != uploads_resolved or not candidate_resolved.is_relative_to(uploads_resolved):
            media_logger.warning("Skipped upload cleanup outside UPLOADS_DIR: %s", name)
            return False
        if not candidate.exists():
            return False
        candidate.unlink()
        return True
    except OSError as exc:
        media_logger.warning("Failed to delete orphaned upload %s: %s", name, exc)
        return False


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
    false_misleading_posts = conn.execute(
        "SELECT COUNT(*) AS c FROM posts WHERE author_id = ? AND verification_status = 'false_misleading' AND visibility <> 'removed'",
        (user_id,),
    ).fetchone()["c"]

    score = max(
        0,
        verified_posts * 25 + accepted_ev * 15 + accepted_corr * 20 + min(comments, 50) * 2 - false_misleading_posts * 15,
    )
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
        "false_misleading_posts_count": false_misleading_posts,
    }
