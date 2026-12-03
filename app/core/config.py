import logging
import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# Resolve .env from an absolute path (project root, or ENV_FILE) so settings never
# depend on the process working directory.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = Path(os.getenv("ENV_FILE") or PROJECT_ROOT / ".env")

# Ensure .env values are available before Settings is instantiated.
load_dotenv(dotenv_path=ENV_FILE, override=False)

# Value the project used to ship as the default; never accepted as a real secret.
_INSECURE_JWT_SECRET = "dev-insecure-change-me"
_MIN_JWT_SECRET_LENGTH = 32


class ConfigError(RuntimeError):
    """Raised at startup when required configuration is missing or insecure."""


def _bool_from_env(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _str_from_env(name: str, default: str) -> str:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip() or default


def _int_from_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _storage_backend_from_env() -> str:
    # STORAGE_PROVIDER is the old name for STORAGE_BACKEND; kept as an alias for one release.
    return (_str_from_env("STORAGE_BACKEND", "") or _str_from_env("STORAGE_PROVIDER", "") or "onedrive").lower()


@dataclass(frozen=True)
class Settings:
    SCHEDULER_INTERVAL_SECONDS: int = _int_from_env("SCHEDULER_INTERVAL_SECONDS", 300)
    MAX_FILES_PER_CYCLE: int = _int_from_env("MAX_FILES_PER_CYCLE", 2)
    MAX_CYCLES_PER_RUN: int = _int_from_env("MAX_CYCLES_PER_RUN", 20)
    PROCESSING_DELAY_SECONDS: int = _int_from_env("PROCESSING_DELAY_SECONDS", 5)
    STORAGE_BACKEND: str = _storage_backend_from_env()
    # Absolute path to the local-filesystem storage root. Required when STORAGE_BACKEND=server.
    STORAGE_ROOT: str = _str_from_env("STORAGE_ROOT", "")
    # How long an intake file's size and mtime must stay unchanged before the poller treats it
    # as fully written (server mode only; guards against grabbing a file mid-upload/mid-copy).
    INTAKE_STABLE_SECONDS: int = _int_from_env("INTAKE_STABLE_SECONDS", 10)
    # Browser-upload size limit for the server-mode intake upload endpoint.
    MAX_UPLOAD_MB: int = _int_from_env("MAX_UPLOAD_MB", 100)
    MS_CLIENT_ID: str = _str_from_env("MS_CLIENT_ID", "")
    MS_CLIENT_SECRET: str = _str_from_env("MS_CLIENT_SECRET", "")
    MS_REDIRECT_URI: str = _str_from_env("MS_REDIRECT_URI", "http://localhost:8000/auth/callback")
    FRONTEND_DASHBOARD_URL: str = _str_from_env("FRONTEND_DASHBOARD_URL", "http://localhost:5173/dashboard")
    FRONTEND_ADMIN_URL: str = _str_from_env("FRONTEND_ADMIN_URL", "http://localhost:5173/admin")
    MS_DEPT_OAUTH_PROMPT: str = _str_from_env("MS_DEPT_OAUTH_PROMPT", "select_account")
    MAX_PDF_SIZE_MB: int = _int_from_env("MAX_PDF_SIZE_MB", 100)
    JWT_SECRET: str = _str_from_env("JWT_SECRET", "")
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = _int_from_env("JWT_EXPIRE_MINUTES", 480)
    SUPER_ADMIN_USERNAME: str = _str_from_env("SUPER_ADMIN_USERNAME", "admin")
    # No default: required the first time the database is created (see main.py bootstrap).
    SUPER_ADMIN_PASSWORD: str = _str_from_env("SUPER_ADMIN_PASSWORD", "")
    # Comma-separated browser origins allowed to call the API cross-origin.
    # Leave empty when the frontend and API share one origin (nginx proxy).
    CORS_ORIGINS: str = _str_from_env("CORS_ORIGINS", "")
    # Interactive API docs (/docs, /redoc, /openapi.json) are off unless enabled.
    ENABLE_DOCS: bool = _bool_from_env("ENABLE_DOCS", False)
    # Secure flag for the OAuth cookies. Set COOKIE_SECURE=false only for plain-http local dev.
    COOKIE_SECURE: bool = _bool_from_env("COOKIE_SECURE", True)
    # Root log level: DEBUG, INFO, WARNING, ERROR, CRITICAL.
    LOG_LEVEL: str = _str_from_env("LOG_LEVEL", "INFO").upper()
    # IANA timezone name used for the daily end-of-day report's eod_time comparison
    # and last-sent-date tracking (e.g. "America/New_York"). Does not affect the
    # interval-based scheduler or any other timestamp stored in the database.
    APP_TIMEZONE: str = _str_from_env("APP_TIMEZONE", "Asia/Kolkata")

    @property
    def STORAGE_PROVIDER(self) -> str:
        """Alias of STORAGE_BACKEND (old name), kept for one release."""
        return self.STORAGE_BACKEND

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.CORS_ORIGINS.split(",") if o.strip()]


settings = Settings()


def _env_missing(*names: str) -> list[str]:
    return [name for name in names if not (os.getenv(name) or "").strip()]


def _looks_like_localhost(url: str) -> bool:
    return "localhost" in url or "127.0.0.1" in url


_VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def validate_settings() -> None:
    """Fail fast, with one clear message, when required configuration is missing or insecure."""
    problems: list[str] = []

    if settings.LOG_LEVEL not in _VALID_LOG_LEVELS:
        problems.append(f"LOG_LEVEL must be one of {sorted(_VALID_LOG_LEVELS)}, got: {settings.LOG_LEVEL!r}")

    try:
        ZoneInfo(settings.APP_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        problems.append(
            f"APP_TIMEZONE is not a valid IANA timezone name: {settings.APP_TIMEZONE!r} "
            "(e.g. 'America/New_York', 'Asia/Kolkata')."
        )

    if settings.JWT_SECRET == _INSECURE_JWT_SECRET or len(settings.JWT_SECRET) < _MIN_JWT_SECRET_LENGTH:
        problems.append(
            f"JWT_SECRET must be set to a random string of at least {_MIN_JWT_SECRET_LENGTH} characters "
            "(generate one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\")."
        )

    if "*" in settings.cors_origins:
        problems.append("CORS_ORIGINS must list explicit origins; '*' is not allowed.")

    has_adobe_pair = (
        not _env_missing("ADOBE_CLIENT_ID", "ADOBE_CLIENT_SECRET")
        or not _env_missing("PDF_SERVICES_CLIENT_ID", "PDF_SERVICES_CLIENT_SECRET")
    )
    if not has_adobe_pair:
        problems.append("ADOBE_CLIENT_ID and ADOBE_CLIENT_SECRET are required.")

    smtp_missing = _env_missing("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "EMAIL_FROM")
    if smtp_missing:
        problems.append(f"Missing SMTP settings: {', '.join(smtp_missing)}.")

    if (os.getenv("SMTP_TLS_INSECURE") or "").strip().lower() in {"1", "true", "yes", "y"}:
        logger.warning(
            "=" * 70 + "\n"
            "SMTP_TLS_INSECURE is enabled: SMTP certificate verification is OFF.\n"
            "Email to your SMTP server can be intercepted or tampered with.\n"
            "Never enable this in production; unset SMTP_TLS_INSECURE instead.\n"
            + "=" * 70
        )

    if settings.STORAGE_BACKEND == "server":
        if not settings.STORAGE_ROOT:
            problems.append("STORAGE_ROOT must be set to an absolute path when STORAGE_BACKEND=server.")
        else:
            storage_root = Path(settings.STORAGE_ROOT)
            if not storage_root.is_absolute():
                problems.append(f"STORAGE_ROOT must be an absolute path, got: {settings.STORAGE_ROOT!r}")
            else:
                try:
                    storage_root.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    problems.append(f"STORAGE_ROOT '{storage_root}' does not exist and could not be created: {exc}")
                else:
                    if not os.access(storage_root, os.W_OK):
                        problems.append(f"STORAGE_ROOT '{storage_root}' is not writable by the service user.")

    if settings.STORAGE_BACKEND == "onedrive":
        ms_missing = _env_missing("MS_CLIENT_ID", "MS_CLIENT_SECRET")
        if ms_missing:
            problems.append(f"Missing Microsoft settings (required for onedrive storage): {', '.join(ms_missing)}.")

    # COOKIE_SECURE=true is the signal that this is meant to be a real deployment, not
    # local dev — in which case a URL still pointing at localhost/127.0.0.1 is almost
    # certainly a forgotten override, not a deliberate choice. Local dev is unaffected:
    # it runs with COOKIE_SECURE=false, which skips this entirely.
    if settings.COOKIE_SECURE:
        for name, value in (
            ("FRONTEND_DASHBOARD_URL", settings.FRONTEND_DASHBOARD_URL),
            ("FRONTEND_ADMIN_URL", settings.FRONTEND_ADMIN_URL),
        ):
            if _looks_like_localhost(value):
                problems.append(
                    f"{name} is still '{value}' (a localhost default) while COOKIE_SECURE=true. "
                    "Set it to your real hostname, or set COOKIE_SECURE=false for local dev."
                )
        if settings.STORAGE_BACKEND == "onedrive" and _looks_like_localhost(settings.MS_REDIRECT_URI):
            problems.append(
                f"MS_REDIRECT_URI is still '{settings.MS_REDIRECT_URI}' (a localhost default) while "
                "COOKIE_SECURE=true. Set it to your real hostname's callback URL, or set "
                "COOKIE_SECURE=false for local dev."
            )

    if problems:
        raise ConfigError(
            f"Invalid configuration (env file: {ENV_FILE}):\n  - " + "\n  - ".join(problems)
        )

if settings.STORAGE_BACKEND not in ("onedrive", "server"):
    raise ValueError(
        f"Invalid STORAGE_BACKEND '{settings.STORAGE_BACKEND}'. Use 'onedrive' or 'server' "
        "(STORAGE_PROVIDER is accepted as an alias)."
    )
