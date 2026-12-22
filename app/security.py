import hashlib
import ipaddress
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Any

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from app.config import settings
from app.database import new_id

_serializer = URLSafeTimedSerializer(settings.SECRET_KEY, salt="prism-post-session-v1")
_oauth_state_serializer = URLSafeTimedSerializer(settings.SECRET_KEY, salt="prism-post-oauth-state-v1")

OAUTH_STATE_COOKIE_NAME = "prism_oauth_state"
OAUTH_STATE_MAX_AGE_SECONDS = 600

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{3,28}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_future_iso(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_username(username: str) -> str:
    cleaned = username.strip().lower()
    if not USERNAME_RE.match(cleaned):
        raise HTTPException(
            status_code=400,
            detail="Username must be 3-28 characters using letters, numbers, or underscores.",
        )
    return cleaned


def validate_email(email: str) -> str:
    cleaned = email.strip().lower()
    if not EMAIL_RE.match(cleaned) or len(cleaned) > 254:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    return cleaned


def validate_password(password: str) -> str:
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters long.")
    if not any(c.isalpha() for c in password) or not any(c.isdigit() for c in password):
        raise HTTPException(
            status_code=400,
            detail="Password must include at least one letter and one number.",
        )
    return password


def create_session(conn: Any, user_id: str) -> str:
    raw_token = secrets.token_urlsafe(32)
    token_hash = sha256_hex(raw_token)
    conn.execute(
        """
        INSERT INTO auth_tokens (id, user_id, token_hash, token_type, expires_at)
        VALUES (?, ?, ?, 'session', ?)
        """,
        (new_id(), user_id, token_hash, utc_future_iso(settings.SESSION_MAX_AGE_SECONDS)),
    )
    return _serializer.dumps({"uid": user_id, "tok": raw_token})


CSRF_COOKIE_NAME = "prism_csrf"


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter keyed by (bucket, client_ip)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                retry_after = max(1, int(window_seconds - (now - q[0])) + 1)
                return False, retry_after
            q.append(now)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = SlidingWindowRateLimiter()


def is_rate_limit_enabled() -> bool:
    return os.getenv("PRISM_RATE_LIMIT_ENABLED", "1").strip().lower() not in {"0", "false", "no"}


_MAX_IP_HEADER_LEN = 64
_MAX_XFF_HEADER_LEN = 512


def _parse_valid_ip(raw: str | None) -> str | None:
    """Validate an IPv4/IPv6 literal, rejecting malformed, zoned, or oversized values."""
    if not raw or len(raw) > _MAX_IP_HEADER_LEN:
        return None
    candidate = raw.strip()
    if not candidate or "%" in candidate:
        return None
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def get_client_ip(request: Request) -> str:
    """Resolve client IP safely: trust X-Real-IP only in production; ignore client X-Forwarded-For in production."""
    is_prod = settings.is_production_runtime()

    real_ip = _parse_valid_ip(request.headers.get("x-real-ip"))
    if real_ip:
        return real_ip

    if not is_prod:
        xff_raw = request.headers.get("x-forwarded-for")
        if xff_raw and len(xff_raw) <= _MAX_XFF_HEADER_LEN:
            xff_ip = _parse_valid_ip(xff_raw.split(",", 1)[0])
            if xff_ip:
                return xff_ip

    peer_raw = request.client.host if request.client else None
    peer_ip = _parse_valid_ip(peer_raw)
    if peer_ip:
        return peer_ip
    if not is_prod and peer_raw == "testclient":
        return "testclient"
    return "unknown"


def attach_session_cookie(response: Response, signed_cookie: str) -> None:
    is_secure = settings.BASE_URL.startswith("https://")
    response.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=signed_cookie,
        max_age=settings.SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_secure,
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=secrets.token_urlsafe(24),
        max_age=settings.SESSION_MAX_AGE_SECONDS,
        httponly=False,
        samesite="lax",
        secure=is_secure,
        path="/",
    )


def ensure_csrf_cookie(request: Request, response: Response) -> None:
    if request.cookies.get(settings.SESSION_COOKIE_NAME) and not request.cookies.get(CSRF_COOKIE_NAME):
        response.set_cookie(
            key=CSRF_COOKIE_NAME,
            value=secrets.token_urlsafe(24),
            max_age=settings.SESSION_MAX_AGE_SECONDS,
            httponly=False,
            samesite="lax",
            secure=settings.BASE_URL.startswith("https://"),
            path="/",
        )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=settings.SESSION_COOKIE_NAME, path="/")
    response.delete_cookie(key=CSRF_COOKIE_NAME, path="/")


def is_https_request(request: Request) -> bool:
    return (
        settings.BASE_URL.startswith("https://")
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"
        or request.url.scheme == "https"
    )


def create_oauth_state() -> str:
    return _oauth_state_serializer.dumps({"n": secrets.token_urlsafe(24)})


def verify_oauth_state(query_state: str, cookie_state: str) -> bool:
    if not query_state or not cookie_state:
        return False
    if len(query_state) > 512 or len(cookie_state) > 512:
        return False
    if not secrets.compare_digest(query_state, cookie_state):
        return False
    try:
        payload = _oauth_state_serializer.loads(query_state, max_age=OAUTH_STATE_MAX_AGE_SECONDS)
        return isinstance(payload, dict) and bool(payload.get("n"))
    except (BadSignature, SignatureExpired):
        return False


def attach_oauth_state_cookie(response: Response, state: str, request: Request) -> None:
    response.set_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        value=state,
        max_age=OAUTH_STATE_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
        path="/",
    )


def clear_oauth_state_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        path="/",
        secure=is_https_request(request),
        httponly=True,
        samesite="lax",
    )


def revoke_session_from_request(conn: Any, request: Request) -> None:
    cookie_val = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if not cookie_val:
        return
    try:
        payload = _serializer.loads(cookie_val, max_age=settings.SESSION_MAX_AGE_SECONDS)
        tok = payload.get("tok")
        if tok:
            conn.execute(
                "UPDATE auth_tokens SET used_at = ? WHERE token_hash = ? AND token_type = 'session'",
                (utc_now_iso(), sha256_hex(tok)),
            )
    except (BadSignature, SignatureExpired):
        pass


def get_current_user(conn: Any, request: Request) -> dict[str, Any] | None:
    cookie_val = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if not cookie_val:
        return None
    try:
        payload = _serializer.loads(cookie_val, max_age=settings.SESSION_MAX_AGE_SECONDS)
    except (BadSignature, SignatureExpired):
        return None

    uid = payload.get("uid")
    raw_tok = payload.get("tok")
    if not uid or not raw_tok:
        return None

    tok_hash = sha256_hex(raw_tok)
    now_iso = utc_now_iso()
    token_row = conn.execute(
        """
        SELECT id FROM auth_tokens
        WHERE user_id = ? AND token_hash = ? AND token_type = 'session'
          AND used_at IS NULL AND expires_at > ?
        """,
        (uid, tok_hash, now_iso),
    ).fetchone()
    if not token_row:
        return None

    user = conn.execute(
        """
        SELECT u.id, u.username, u.email, u.email_verified, u.is_suspended, u.is_banned, u.created_at,
               p.display_name, p.bio, p.avatar_url, p.location_id, p.location_label, p.show_location, p.is_verified_badge,
               COALESCE(r.role, 'user') AS role
        FROM users u
        LEFT JOIN profiles p ON p.user_id = u.id
        LEFT JOIN user_roles r ON r.user_id = u.id
        WHERE u.id = ?
        """,
        (uid,),
    ).fetchone()
    if not user:
        return None
    u_dict = dict(user)
    if u_dict["is_banned"] or u_dict["is_suspended"]:
        return None
    u_dict["is_trusted_contributor"] = is_trusted_for_direct_publishing(conn, u_dict)
    return u_dict


def is_trusted_for_direct_publishing(conn: Any, user: dict[str, Any]) -> bool:
    """Reuse user_roles and user_badges to determine direct publishing privileges."""
    if user.get("role") in {"moderator", "admin"}:
        return True
    row = conn.execute(
        """
        SELECT 1 FROM user_badges
        WHERE user_id = ? AND is_active = 1
          AND badge_code IN ('trusted_contributor', 'verified_journalist')
        LIMIT 1
        """,
        (user["id"],),
    ).fetchone()
    return bool(row)


def require_user(conn: Any, request: Request) -> dict[str, Any]:
    user = get_current_user(conn, request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required. Please sign in.")
    return user


def require_role(conn: Any, request: Request, allowed_roles: set[str]) -> dict[str, Any]:
    user = require_user(conn, request)
    if user.get("role") not in allowed_roles:
        raise HTTPException(status_code=403, detail="Insufficient permissions for this action.")
    return user
