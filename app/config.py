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

    ENV: str = os.getenv("PRISM_ENV", os.getenv("ENVIRONMENT", "development")).strip().lower()
    ALLOW_DEV_TOKENS: bool = os.getenv("PRISM_ALLOW_DEV_TOKENS", "0").strip().lower() in {"1", "true", "yes"}

    SECRET_KEY: str = _load_or_create_secret()
    SESSION_COOKIE_NAME: str = "prism_session"
    SESSION_MAX_AGE_SECONDS: int = 60 * 60 * 24 * 14  # 14 days
    BASE_URL: str = os.getenv("PRISM_BASE_URL", "http://127.0.0.1:8000").rstrip("/")

    def is_production_runtime(self) -> bool:
        """Return True whenever runtime configuration indicates production or non-local hosting."""
        env_val = os.getenv("PRISM_ENV", os.getenv("ENVIRONMENT", self.ENV)).strip().lower()
        if env_val in {"production", "prod", "staging"}:
            return True
        if os.getenv("RAILWAY_ENVIRONMENT", "").strip() or os.getenv("RAILWAY_PROJECT_ID", "").strip():
            return True
        base_url = os.getenv("PRISM_BASE_URL", self.BASE_URL).strip().lower()
        local_prefixes = ("http://127.0.0.1", "http://localhost", "http://testserver")
        if not base_url.startswith(local_prefixes):
            return True
        return False

    def allow_dev_tokens(self) -> bool:
        """Explicit opt-in for returning verification/reset tokens in local dev when SMTP is unset."""
        if self.is_production_runtime():
            return False
        raw = os.getenv("PRISM_ALLOW_DEV_TOKENS")
        if raw is not None:
            return raw.strip().lower() in {"1", "true", "yes"}
        return bool(self.ALLOW_DEV_TOKENS)

    # Optional Google OAuth 2.0
    GOOGLE_CLIENT_ID: str = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    GOOGLE_CLIENT_SECRET: str = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    GOOGLE_REDIRECT_URI: str = os.getenv(
        "GOOGLE_REDIRECT_URI", f"{BASE_URL}/api/auth/google/callback"
    ).strip()

    # Optional transactional email delivery (Google Apps Script Web App or SMTP)
    EMAIL_PROVIDER: str = os.getenv("EMAIL_PROVIDER", "auto").strip().lower() or "auto"
    APPS_SCRIPT_EMAIL_URL: str = os.getenv("APPS_SCRIPT_EMAIL_URL", "").strip()
    APPS_SCRIPT_EMAIL_SECRET: str = os.getenv("APPS_SCRIPT_EMAIL_SECRET", "").strip()
    SMTP_HOST: str = os.getenv("SMTP_HOST", "").strip()
    SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USER: str = os.getenv("SMTP_USER", "").strip()
    SMTP_PASS: str = os.getenv("SMTP_PASS", "").strip()
    SMTP_FROM: str = os.getenv("SMTP_FROM", "noreply@prismpost.local").strip()

    # Optional AI & Translation integrations
    AI_PROVIDER: str = os.getenv("PRISM_AI_PROVIDER", "auto").strip().lower() or "auto"
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "").strip()
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "").strip()
    AI_MODEL: str = os.getenv("PRISM_AI_MODEL", "llama-3.1-8b-instant").strip() or "llama-3.1-8b-instant"
    OPENAI_MODEL: str = os.getenv("PRISM_OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    TRANSLATE_PROVIDER: str = os.getenv("TRANSLATE_PROVIDER", "auto").strip().lower() or "auto"
    TRANSLATE_API_URL: str = os.getenv("TRANSLATE_API_URL", "").strip()
    TRANSLATE_API_KEY: str = os.getenv("TRANSLATE_API_KEY", "").strip()

    _DEFAULTS: dict[str, str] = {
        "EMAIL_PROVIDER": "auto",
        "APPS_SCRIPT_EMAIL_URL": "",
        "APPS_SCRIPT_EMAIL_SECRET": "",
        "SMTP_HOST": "",
        "AI_PROVIDER": "auto",
        "GROQ_API_KEY": "",
        "OPENAI_API_KEY": "",
        "AI_MODEL": "llama-3.1-8b-instant",
        "OPENAI_MODEL": "gpt-4o-mini",
        "TRANSLATE_PROVIDER": "auto",
        "TRANSLATE_API_URL": "",
        "TRANSLATE_API_KEY": "",
    }

    def _effective(self, attr: str, env_name: str) -> str:
        default = self._DEFAULTS[attr]
        cur = str(getattr(self, attr, default)).strip()
        if cur != default:
            return cur
        env_val = os.getenv(env_name)
        if env_val is not None:
            return env_val.strip() or default
        return default

    def get_email_provider(self) -> str:
        return self._effective("EMAIL_PROVIDER", "EMAIL_PROVIDER").lower()

    def get_apps_script_email_url(self) -> str:
        return self._effective("APPS_SCRIPT_EMAIL_URL", "APPS_SCRIPT_EMAIL_URL")

    def get_apps_script_email_secret(self) -> str:
        return self._effective("APPS_SCRIPT_EMAIL_SECRET", "APPS_SCRIPT_EMAIL_SECRET")

    def get_smtp_host(self) -> str:
        return self._effective("SMTP_HOST", "SMTP_HOST")

    def is_email_configured(self) -> bool:
        mode = self.get_email_provider()
        has_apps_script = bool(self.get_apps_script_email_url() and self.get_apps_script_email_secret())
        has_smtp = bool(self.get_smtp_host())
        if mode in {"disabled", "none", "off"}:
            return False
        if mode == "apps_script":
            return has_apps_script
        if mode == "smtp":
            return has_smtp
        if mode == "auto":
            return has_apps_script or has_smtp
        return False

    def get_ai_provider(self) -> str:
        return self._effective("AI_PROVIDER", "PRISM_AI_PROVIDER").lower()

    def get_groq_api_key(self) -> str:
        return self._effective("GROQ_API_KEY", "GROQ_API_KEY")

    def get_openai_api_key(self) -> str:
        return self._effective("OPENAI_API_KEY", "OPENAI_API_KEY")

    def get_ai_model(self) -> str:
        return self._effective("AI_MODEL", "PRISM_AI_MODEL")

    def get_openai_model(self) -> str:
        return self._effective("OPENAI_MODEL", "PRISM_OPENAI_MODEL")

    def get_translate_provider(self) -> str:
        return self._effective("TRANSLATE_PROVIDER", "TRANSLATE_PROVIDER").lower()

    def get_translate_api_url(self) -> str:
        return self._effective("TRANSLATE_API_URL", "TRANSLATE_API_URL")

    def get_translate_api_key(self) -> str:
        return self._effective("TRANSLATE_API_KEY", "TRANSLATE_API_KEY")

    # Upload validation limits
    MAX_IMAGE_BYTES: int = 10 * 1024 * 1024  # 10 MB per image
    MAX_VIDEO_BYTES: int = 50 * 1024 * 1024  # 50 MB per video
    MAX_MEDIA_PER_POST: int = 6
    ALLOWED_IMAGE_MIMES: set[str] = {"image/jpeg", "image/png", "image/webp", "image/gif"}
    ALLOWED_VIDEO_MIMES: set[str] = {"video/mp4", "video/webm", "video/quicktime"}

    # Automated SQLite backup & storage protection defaults (conservative for 500 MB volume)
    AUTO_BACKUP_ENABLED: bool = os.getenv("PRISM_AUTO_BACKUP_ENABLED", "1").strip().lower() in {"1", "true", "yes"}
    BACKUP_INTERVAL_HOURS: float = max(float(os.getenv("PRISM_BACKUP_INTERVAL_HOURS", "24")), 1.0)
    BACKUP_COOLDOWN_HOURS: float = max(float(os.getenv("PRISM_BACKUP_COOLDOWN_HOURS", "20")), 0.0)
    BACKUP_RETENTION_COUNT: int = max(int(os.getenv("PRISM_BACKUP_RETENTION_COUNT", "7")), 1)
    BACKUP_MAX_TOTAL_MB: int = max(int(os.getenv("PRISM_BACKUP_MAX_TOTAL_MB", "100")), 1)
    BACKUP_MIN_FREE_MB: int = max(int(os.getenv("PRISM_BACKUP_MIN_FREE_MB", "32")), 1)
    PRE_RESTORE_RETENTION_COUNT: int = max(int(os.getenv("PRISM_PRE_RESTORE_RETENTION_COUNT", "2")), 1)
    BACKUP_STARTUP_DELAY_SECONDS: float = max(float(os.getenv("PRISM_BACKUP_STARTUP_DELAY_SECONDS", "30")), 0.0)

    def is_auto_backup_enabled(self) -> bool:
        raw = os.getenv("PRISM_AUTO_BACKUP_ENABLED")
        if raw is not None:
            return raw.strip().lower() in {"1", "true", "yes"}
        return bool(self.AUTO_BACKUP_ENABLED)

    # Bootstrap admin credentials (PRISM_ADMIN_PASSWORD must be supplied via env on fresh DB)
    ADMIN_EMAIL: str = os.getenv("PRISM_ADMIN_EMAIL", "admin@prismpost.org")
    ADMIN_USERNAME: str = os.getenv("PRISM_ADMIN_USERNAME", "prism_admin")
    ADMIN_PASSWORD: str = os.getenv("PRISM_ADMIN_PASSWORD", "").strip()

    def __init__(self) -> None:
        self.ADMIN_PASSWORD = os.getenv("PRISM_ADMIN_PASSWORD", "").strip()


settings = Settings()
