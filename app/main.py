import asyncio
import logging
import mimetypes
import secrets
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import anyio
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from app.backup import get_backup_health, run_scheduled_backup_if_due
from app.config import settings
from app.database import init_db, run_db_async, shutdown_db
from app.routes_admin import admin_routes
from app.routes_auth import auth_routes
from app.routes_ecosystem import ecosystem_routes
from app.routes_posts import post_routes
from app.routes_social import social_routes
from app.routes_users import user_routes
from app.security import CSRF_COOKIE_NAME, get_client_ip, is_rate_limit_enabled, rate_limiter

logger = logging.getLogger("prism_post")
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

_CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data: blob: https:; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "frame-ancestors 'self'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

_CSRF_EXEMPT_PATHS = {
    "/api/auth/login",
    "/api/auth/register",
    "/api/auth/forgot-password",
    "/api/auth/reset-password",
    "/api/auth/verify-email",
}

_AUTH_RATE_PATHS = {
    "/api/auth/login",
    "/api/auth/register",
    "/api/auth/forgot-password",
    "/api/auth/reset-password",
    "/api/auth/resend-verification",
}


class SecurityAndHardeningMiddleware:
    """Pure ASGI middleware enforcing security headers, rate limiting, and CSRF/Origin protection."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        method = request.method.upper()
        path = request.url.path

        # 1. Origin & CSRF checks for state-changing requests
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            if origin:
                req_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip().lower()
                origin_host = urlparse(origin).netloc.lower()
                if req_host and origin_host and origin_host != req_host:
                    resp = JSONResponse({"detail": "Cross-origin request rejected."}, status_code=403)
                    await resp(scope, receive, send)
                    return

            if path.startswith("/api/") and path not in _CSRF_EXEMPT_PATHS:
                if request.cookies.get(settings.SESSION_COOKIE_NAME):
                    csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME, "")
                    csrf_header = request.headers.get("x-csrf-token", "")
                    if not csrf_cookie or not csrf_header or not secrets.compare_digest(csrf_cookie, csrf_header):
                        resp = JSONResponse({"detail": "CSRF validation failed."}, status_code=403)
                        await resp(scope, receive, send)
                        return

        # 2. Sliding-window rate limiting on auth & sensitive mutations
        if is_rate_limit_enabled() and method in {"POST", "PUT", "PATCH", "DELETE"}:
            client_ip = get_client_ip(request)
            if path in _AUTH_RATE_PATHS:
                allowed, retry_after = rate_limiter.check(f"auth:{client_ip}", limit=15, window_seconds=60)
                if not allowed:
                    resp = JSONResponse(
                        {"detail": "Too many authentication requests. Please try again shortly."},
                        status_code=429,
                        headers={"Retry-After": str(retry_after)},
                    )
                    await resp(scope, receive, send)
                    return
            elif path == "/api/translate":
                allowed, retry_after = rate_limiter.check(f"translate:{client_ip}", limit=20, window_seconds=60)
                if not allowed:
                    resp = JSONResponse(
                        {"detail": "Translation rate limit exceeded. Please slow down and try again."},
                        status_code=429,
                        headers={"Retry-After": str(retry_after)},
                    )
                    await resp(scope, receive, send)
                    return
            elif path.startswith("/api/stories/") and (path.endswith("/ai-summary") or path.endswith("/ai-ask")):
                allowed, retry_after = rate_limiter.check(f"story_ai:{client_ip}", limit=12, window_seconds=60)
                if not allowed:
                    resp = JSONResponse(
                        {"detail": "AI assistant rate limit exceeded. Please slow down and try again."},
                        status_code=429,
                        headers={"Retry-After": str(retry_after)},
                    )
                    await resp(scope, receive, send)
                    return
            elif path in {"/api/posts", "/api/reports"} or path.startswith("/api/ai/") or path.endswith("/messages"):
                allowed, retry_after = rate_limiter.check(f"write:{client_ip}", limit=40, window_seconds=60)
                if not allowed:
                    resp = JSONResponse(
                        {"detail": "Rate limit exceeded. Please slow down and try again."},
                        status_code=429,
                        headers={"Retry-After": str(retry_after)},
                    )
                    await resp(scope, receive, send)
                    return

        is_https = (
            settings.BASE_URL.startswith("https://")
            or request.headers.get("x-forwarded-proto", "").lower() == "https"
            or request.url.scheme == "https"
        )

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}
                pairs = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"SAMEORIGIN"),
                    (b"referrer-policy", b"strict-origin-when-cross-origin"),
                    (b"permissions-policy", b"geolocation=(self), camera=(), microphone=()"),
                    (b"content-security-policy", _CSP_POLICY.encode("ascii")),
                ]
                if is_https:
                    pairs.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
                if path.startswith("/static/js/") or path.startswith("/static/css/") or path == "/static/index.html":
                    pairs.append((b"cache-control", b"no-cache"))
                elif path.startswith("/static/"):
                    pairs.append((b"cache-control", b"public, max-age=86400"))
                for key, val in pairs:
                    if key not in existing:
                        headers.append((key, val))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


async def _daily_backup_loop() -> None:
    """Periodic background runner invoking WAL-safe SQLite backup when cooldown allows."""
    await asyncio.sleep(settings.BACKUP_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await anyio.to_thread.run_sync(run_scheduled_backup_if_due)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Unexpected error in scheduled backup loop: %s", exc)
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(app):
    await anyio.to_thread.run_sync(init_db)
    backup_task: asyncio.Task[None] | None = None
    if settings.is_auto_backup_enabled():
        backup_task = asyncio.create_task(_daily_backup_loop())
        logger.info("Scheduled daily SQLite backup task enabled (interval=%.1fh)", settings.BACKUP_INTERVAL_HOURS)
    logger.info("Prism Post runtime started")
    try:
        yield
    finally:
        if backup_task is not None:
            backup_task.cancel()
            try:
                await backup_task
            except asyncio.CancelledError:
                pass
        await anyio.to_thread.run_sync(shutdown_db)
        logger.info("Prism Post runtime shutdown complete")


async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


async def sqlite_operational_exception_handler(request: Request, exc: sqlite3.OperationalError):
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        logger.warning("SQLite busy/locked on %s %s: %s", request.method, request.url.path, exc)
        return JSONResponse(
            {"detail": "Database is temporarily busy. Please retry shortly."},
            status_code=503,
            headers={"Retry-After": "2"},
        )
    logger.exception("SQLite operational error on %s %s", request.method, request.url.path)
    return JSONResponse({"detail": "Database error occurred."}, status_code=500)


async def sqlite_exception_handler(request: Request, exc: sqlite3.Error):
    logger.exception("Unhandled SQLite error on %s %s", request.method, request.url.path)
    return JSONResponse({"detail": "Database error occurred."}, status_code=500)


async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled server exception on %s %s", request.method, request.url.path)
    return JSONResponse({"detail": "Internal server error."}, status_code=500)


async def index_page(request: Request):
    return FileResponse(settings.STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


async def health_check(request: Request):
    try:
        ok = await run_db_async(lambda conn: conn.execute("SELECT 1").fetchone()[0] == 1)
    except sqlite3.Error as exc:
        logger.error("Health check database failure: %s", exc)
        return JSONResponse({"status": "error", "app": settings.APP_NAME, "db": "unavailable"}, status_code=503)

    backup_state = "unknown"
    try:
        bk = await anyio.to_thread.run_sync(get_backup_health)
        backup_state = bk.get("health", "unknown")
    except Exception as exc:
        logger.warning("Backup health summary unavailable: %s", exc)

    return JSONResponse(
        {
            "status": "ok" if ok else "error",
            "app": settings.APP_NAME,
            "db": "ok" if ok else "error",
            "backup": backup_state,
        }
    )


class _InvalidRangeError(ValueError):
    """Raised when an HTTP Range header is malformed or unsatisfiable."""


def _parse_single_range_spec(spec: str, file_size: int) -> tuple[int, int]:
    """Parse one RFC 9110 byte-range-spec (start-end, start-, or -suffix) against file_size."""
    if not spec or "-" not in spec or file_size <= 0:
        raise _InvalidRangeError("Empty or unsatisfiable range.")
    start_s, sep, end_s = spec.partition("-")
    if not sep or "-" in end_s:
        raise _InvalidRangeError("Malformed byte range syntax.")
    start_s = start_s.strip()
    end_s = end_s.strip()
    if not start_s and not end_s:
        raise _InvalidRangeError("Both range bounds missing.")
    if (start_s and not start_s.isdigit()) or (end_s and not end_s.isdigit()):
        raise _InvalidRangeError("Range bounds must be non-negative integers.")

    if not start_s:
        suffix_len = int(end_s)
        if suffix_len <= 0:
            raise _InvalidRangeError("Suffix range must be positive.")
        start = max(0, file_size - suffix_len)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else file_size - 1
        if start >= file_size or start > end:
            raise _InvalidRangeError("Byte range out of bounds.")
        end = min(end, file_size - 1)
    return start, end


def _parse_byte_range(range_header: str, file_size: int) -> tuple[int, int]:
    """Parse an HTTP Range header, validating all specs and returning the first selected range."""
    raw = range_header.strip()
    if not raw.lower().startswith("bytes="):
        raise _InvalidRangeError("Unsupported or malformed Range unit.")
    range_set = raw[6:].strip()
    if not range_set:
        raise _InvalidRangeError("Empty byte range set.")
    parts = [p.strip() for p in range_set.split(",")]
    if any(not p for p in parts):
        raise _InvalidRangeError("Malformed multi-range list.")
    parsed = [_parse_single_range_spec(part, file_size) for part in parts]
    return parsed[0]


async def serve_upload(request: Request):
    """Serve uploaded media safely, supporting HTTP Range requests for HTML5 video playback."""
    filename = request.path_params["filename"]
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    file_path = (settings.UPLOADS_DIR / filename).resolve()
    uploads_root = settings.UPLOADS_DIR.resolve()
    if not file_path.is_relative_to(uploads_root) or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Media file not found.")

    file_size = file_path.stat().st_size
    mime_type, _ = mimetypes.guess_type(str(file_path))
    mime_type = mime_type or "application/octet-stream"

    range_header = request.headers.get("range")
    if range_header is not None:
        try:
            start, end = _parse_byte_range(range_header, file_size)
        except _InvalidRangeError:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
        chunk_len = end - start + 1

        def iter_range():
            with open(file_path, "rb") as f:
                f.seek(start)
                remaining = chunk_len
                while remaining > 0:
                    data = f.read(min(65536, remaining))
                    if not data:
                        break
                    remaining -= len(data)
                    yield data

        return StreamingResponse(
            iter_range(),
            status_code=206,
            media_type=mime_type,
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(chunk_len),
                "Cache-Control": "public, max-age=86400",
            },
        )

    return FileResponse(
        file_path,
        media_type=mime_type,
        headers={"Accept-Ranges": "bytes", "Cache-Control": "public, max-age=86400"},
    )


def create_app() -> Starlette:
    settings.STATIC_DIR.mkdir(parents=True, exist_ok=True)
    settings.UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

    routes = [
        Route("/", index_page, methods=["GET"]),
        Route("/api/health", health_check, methods=["GET"]),
        Route("/uploads/{filename}", serve_upload, methods=["GET"]),
        *auth_routes,
        *user_routes,
        *post_routes,
        *ecosystem_routes,
        *social_routes,
        *admin_routes,
        Mount("/static", StaticFiles(directory=str(settings.STATIC_DIR)), name="static"),
    ]
    app = Starlette(
        routes=routes,
        lifespan=lifespan,
        exception_handlers={
            HTTPException: http_exception_handler,
            sqlite3.OperationalError: sqlite_operational_exception_handler,
            sqlite3.Error: sqlite_exception_handler,
            Exception: unhandled_exception_handler,
        },
    )
    app.add_middleware(SecurityAndHardeningMiddleware)
    return app


app = create_app()
