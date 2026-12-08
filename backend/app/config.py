import json
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_DIR = Path(__file__).resolve().parents[2]

_WEAK_SECRET_VALUES = {
    "change-this-secret-key",
    "change-this-to-a-very-strong-secret-key-in-production",
    "secret",
    "examguard-secret",
    "examguard-pro-secret",
}
_WEAK_ADMIN_PASSWORDS = {
    "piyush@123",
    "admin",
    "admin123",
    "password",
    "123456",
    "12345678",
    "topper123",
}


class Settings(BaseSettings):
    APP_NAME: str = "ExamGuard Pro"
    ENVIRONMENT: str = "development"
    SECRET_KEY: str = "change-this-secret-key"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 120
    LOGIN_RATE_LIMIT_PER_MINUTE: int = 30
    WS_TICKET_TTL_SECONDS: int = 60
    SEED_DEMO_DATA: bool = True

    DATABASE_URL: str = "sqlite+aiosqlite:///./examguard_prod.db"
    DB_ECHO: bool = False
    DB_POOL_SIZE: int = 20
    DB_MAX_OVERFLOW: int = 40
    DB_POOL_TIMEOUT: int = 30
    CORS_ORIGINS: list[str] = ["*"]
    ALLOWED_IP_RANGES: str = "127.0.0.1/32,::1/128"
    REPORTS_DIR: Path = PROJECT_DIR / "reports"

    ADMIN_USERNAME: str = "piyushbarnwal811@gmail.com"
    ADMIN_PASSWORD: str = "piyush@123"

    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    EMAIL_FROM: str = ""
    SMTP_USE_SSL: bool = False
    SMTP_STARTTLS: bool = True
    SMTP_TIMEOUT_SECONDS: int = 20
    FRONTEND_URL: str = "https://examguard-ai.vercel.app" # isme /exam mat lagao
    FRONTEND_EXAM_URL: str = "https://examguard-ai.vercel.app/exam"
    EXAM_INVITE_EXPIRE_HOURS: int = 72

    PISTON_API_URL: str = "https://emkc.org/api/v2/piston/execute"
    PISTON_API_TOKEN: str = ""
    PISTON_AUTH_HEADER: str = "Authorization"
    PISTON_AUTH_SCHEME: str = "Bearer"
    PISTON_COMPILE_TIMEOUT_MS: int = 10_000
    PISTON_RUN_TIMEOUT_MS: int = 3_000
    PISTON_MAX_CONCURRENT_EXECUTIONS: int = 20
    LOCAL_CODE_EXECUTION_FALLBACK: bool = True
    MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024  # 10 MB
    AUTO_SUBMIT_GRACE_SECONDS: int = 60
    DEFAULT_CONTEST_TITLE: str = "ExamGuard Pro Coding Contest"
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-flash-latest"
    GEMINI_TIMEOUT_SECONDS: int = 90
    GEMINI_REMOTE_ENABLED: bool = True

    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_WEBHOOK_SECRET: str = ""

    @field_validator("SMTP_USER", "SMTP_PASSWORD", "EMAIL_FROM", mode="before")
    @classmethod
    def _clean_env_value(cls, value):
        if value is None:
            return value
        text = str(value).strip()
        if "#" in text:
            text = text.split("#", 1)[0].strip()
        return text or ""

    @field_validator("EMAIL_FROM", mode="before")
    @classmethod
    def _set_email_from_default(cls, value, info):
        if value is None or not str(value).strip():
            smtp_user = (info.data or {}).get("SMTP_USER") or ""
            return str(smtp_user).strip()
        return str(value).strip()

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value):
        if isinstance(value, str):
            raw = value.strip()
            if raw.startswith("["):
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        return [str(x).strip() for x in parsed if str(x).strip()]
                except ValueError:
                    pass
            return [part.strip() for part in raw.split(",") if part.strip()]
        return value

    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


def is_production_env(settings_obj: Settings) -> bool:
    return str(settings_obj.ENVIRONMENT or "").strip().lower() in {"production", "prod"}


def validate_runtime_security(settings_obj: Settings) -> list[str]:
    """Validates critical security configuration on startup; fails closed in production."""
    issues: list[str] = []
    secret = (settings_obj.SECRET_KEY or "").strip()
    if secret.lower() in _WEAK_SECRET_VALUES or len(secret) < 32:
        issues.append(
            "SECRET_KEY is weak or shorter than 32 characters."
        )

    admin_pw = (settings_obj.ADMIN_PASSWORD or "").strip()
    if admin_pw.lower() in _WEAK_ADMIN_PASSWORDS or len(admin_pw) < 10:
        issues.append(
            "ADMIN_PASSWORD is weak, default, or shorter than 10 characters."
        )

    origins = [o.strip() for o in (settings_obj.CORS_ORIGINS or []) if o and o.strip()]
    if not origins or "*" in origins:
        issues.append(
            "CORS_ORIGINS must list explicit trusted domains (wildcard '*' is disallowed)."
        )

    if is_production_env(settings_obj) and issues:
        raise RuntimeError(
            "PRODUCTION SECURITY BLOCKED STARTUP: " + " | ".join(issues)
        )
    return issues


@lru_cache
def get_settings() -> Settings:
    return Settings()

