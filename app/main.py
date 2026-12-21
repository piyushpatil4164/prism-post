import mimetypes
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from app.config import settings
from app.database import init_db
from app.routes_admin import admin_routes
from app.routes_auth import auth_routes
from app.routes_ecosystem import ecosystem_routes
from app.routes_posts import post_routes
from app.routes_social import social_routes
from app.routes_users import user_routes


class SecurityHeadersMiddleware:
    """Pure ASGI middleware that injects security headers without wrapping response streams."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}
                for key, val in [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"SAMEORIGIN"),
                    (b"referrer-policy", b"strict-origin-when-cross-origin"),
                ]:
                    if key not in existing:
                        headers.append((key, val))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


@asynccontextmanager
async def lifespan(app):
    init_db()
    yield


async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


async def index_page(request: Request):
    return FileResponse(settings.STATIC_DIR / "index.html")


async def health_check(request: Request):
    return JSONResponse({"status": "ok", "app": settings.APP_NAME})


async def serve_upload(request: Request):
    """Serve uploaded media safely, supporting HTTP Range requests for HTML5 video playback."""
    filename = request.path_params["filename"]
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    file_path = (settings.UPLOADS_DIR / filename).resolve()
    uploads_root = settings.UPLOADS_DIR.resolve()
    if not str(file_path).startswith(str(uploads_root)) or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Media file not found.")

    file_size = file_path.stat().st_size
    mime_type, _ = mimetypes.guess_type(str(file_path))
    mime_type = mime_type or "application/octet-stream"

    range_header = request.headers.get("range")
    if range_header and range_header.startswith("bytes="):
        spec = range_header.replace("bytes=", "").split(",")[0].strip()
        start_s, _, end_s = spec.partition("-")
        start = int(start_s) if start_s else 0
        end = int(end_s) if end_s else file_size - 1
        end = min(end, file_size - 1)
        if start > end or start >= file_size:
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
        exception_handlers={HTTPException: http_exception_handler},
    )
    app.add_middleware(SecurityHeadersMiddleware)
    return app


app = create_app()
