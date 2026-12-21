import os
import secrets
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _load_or_create_secret() -> str:
    env_secret = os.getenv("PRISM_SECRET_KEY", "").strip()
    if env_secret:
        return env_secret
    secret_file = BASE_DIR / ".prism_secret"
    if secret_file.exists():
        return secret_file.read_text(encoding="utf-8").strip()
    generated = secrets.token_urlsafe(48)
    secret_file.write_text(generated, encoding="utf-8")
    return generated


class Settings:
    APP_NAME: str = "Prism Post"
    TAGLINE_PRIMARY: str = "The World Through Your Lens."
    TAGLINE_SECONDARY: str = "See It. Share It. Shape It."

    BASE_DIR: Path = BASE_DIR
    DB_PATH: Path = Path(os.getenv("PRISM_DB_PATH", str(BASE_DIR / "prism_post.db")))
    MIGRATIONS_DIR: Path = BASE_DIR / "migrations"
    UPLOADS_DIR: Path = Path(os.getenv("PRISM_UPLOADS_DIR", str(BASE_DIR / "uploads")))
    STATIC_DIR: Path = BASE_DIR / "static"

    SECRET_KEY: str = _load_or_create_secret()
    SESSION_COOKIE_NAME: str = "prism_session"
    SESSION_MAX_AGE_SECONDS: int = 60 * 60 * 24 * 14  # 14 days
    BASE_URL: str = os.getenv("PRISM_BASE_URL", "http://127.0.0.1:8000").rstrip("/")

    # Optional Google OAuth 2.0
    GOOGLE_CLIENT_ID: str = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    GOOGLE_CLIENT_SECRET: str = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    GOOGLE_REDIRECT_URI: str = os.getenv(
        "GOOGLE_REDIRECT_URI", f"{BASE_URL}/api/auth/google/callback"
    ).strip()

    # Optional SMTP email delivery
    SMTP_HOST: str = os.getenv("SMTP_HOST", "").strip()
    SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USER: str = os.getenv("SMTP_USER", "").strip()
    SMTP_PASS: str = os.getenv("SMTP_PASS", "").strip()
    SMTP_FROM: str = os.getenv("SMTP_FROM", "noreply@prismpost.local").strip()

    # Optional AI & Translation integrations
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "").strip()
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "").strip()
    AI_MODEL: str = os.getenv("PRISM_AI_MODEL", "llama-3.1-8b-instant").strip()
    TRANSLATE_API_URL: str = os.getenv("TRANSLATE_API_URL", "").strip()

    # Upload validation limits
    MAX_IMAGE_BYTES: int = 10 * 1024 * 1024  # 10 MB per image
    MAX_VIDEO_BYTES: int = 50 * 1024 * 1024  # 50 MB per video
    MAX_MEDIA_PER_POST: int = 6
    ALLOWED_IMAGE_MIMES: set[str] = {"image/jpeg", "image/png", "image/webp", "image/gif"}
    ALLOWED_VIDEO_MIMES: set[str] = {"video/mp4", "video/webm", "video/quicktime"}

    # Bootstrap admin credentials (override in production via env)
    ADMIN_EMAIL: str = os.getenv("PRISM_ADMIN_EMAIL", "admin@prismpost.org")
    ADMIN_USERNAME: str = os.getenv("PRISM_ADMIN_USERNAME", "prism_admin")
    ADMIN_PASSWORD: str = os.getenv("PRISM_ADMIN_PASSWORD", "PrismAdmin!2026")


settings = Settings()
