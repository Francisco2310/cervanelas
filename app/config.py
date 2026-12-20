"""Application configuration loaded from environment variables / .env."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parents[1]
APP_DIR = ROOT_DIR / "app"
STATIC_DIR = APP_DIR / "static"
TEMPLATES_DIR = APP_DIR / "templates"


class Settings(BaseSettings):
    """Typed runtime settings."""

    model_config = SettingsConfigDict(
        env_file=str(ROOT_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["dev", "test", "prod"] = "dev"
    base_url: str = "http://localhost:8000"
    secret_key: str = "troque-esta-chave"
    database_url: str = "sqlite:///./data/app.db"

    # Session, CSRF, and legal acceptance settings
    session_cookie_name: str = "sk_session"
    session_max_age_seconds: int = 1209600  # 14 days
    csrf_cookie_name: str = "sk_csrf"
    terms_version: str = "1.0"
    password_reset_ttl_minutes: int = 60  # 1 hour (RF04)

    # Staff gate session settings (D11, RF22)
    staff_cookie_name: str = "sk_staff"
    staff_initial_pin: str = "123456"

    # Admin panel session and initial credentials (RF38)
    admin_cookie_name: str = "sk_admin"
    admin_session_max_age_seconds: int = 86400
    admin_initial_user: str = "admin"
    admin_initial_password: str = "admin123456"
    admin_password_hash: str = ""

    # Uploaded event photos directory (RF44)
    uploads_dir: str = "data/uploads"

    # Email provider settings (console allowed only in dev/test)
    email_provider: Literal["console", "smtp", "resend"] = "console"
    email_from: str = "República Só Kanelas <nao-responda@localhost>"
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    resend_api_key: str = ""

    # Payment provider settings (fake allowed only in dev/test)
    payment_provider: Literal["fake", "mercadopago"] = "fake"
    webhook_secret: str = "dev-webhook-secret-troque"
    reconcile_interval_seconds: int = 60

    # Mercado Pago settings (Orders API by default; legacy Payments API optional)
    mp_api_mode: Literal["orders", "payments"] = "orders"
    mp_access_token: str = ""
    mp_webhook_secret: str = ""
    mp_api_base_url: str = "https://api.mercadopago.com"
    mp_timeout_seconds: float = 15.0

    # Brand asset paths relative to app/static/
    brand_logo_light: str = "brand/brasao-claro.svg"
    brand_logo_dark: str = "brand/brasao-escuro.svg"
    brand_mark: str = "brand/marca.svg"
    brand_mark_dark: str = "brand/marca-escura.svg"
    brand_mark_png: str = "brand/marca-512.png"
    brand_favicon: str = "brand/favicon.svg"

    @property
    def is_dev(self) -> bool:
        return self.app_env == "dev"

    @property
    def brand_mark_png_path(self) -> Path:
        return STATIC_DIR / self.brand_mark_png

    @property
    def resolved_uploads_dir(self) -> Path:
        path = Path(self.uploads_dir)
        if not path.is_absolute():
            path = ROOT_DIR / path
        return path


@lru_cache
def get_settings() -> Settings:
    return Settings()


def validate_production_settings(settings: Settings) -> None:
    """Fail fast in production when critical secrets or providers are misconfigured."""
    if settings.app_env != "prod":
        return

    errors: list[str] = []
    secret_key = (settings.secret_key or "").strip()
    if not secret_key or secret_key == "troque-esta-chave" or len(secret_key) < 24:
        errors.append(
            "SECRET_KEY inválida ou curta demais (defina uma chave aleatória com pelo menos 24 caracteres)."
        )

    if settings.payment_provider == "fake":
        errors.append(
            "PAYMENT_PROVIDER=fake não é permitido em produção (configure 'mercadopago')."
        )
    elif settings.payment_provider == "mercadopago":
        if not (settings.mp_access_token or "").strip():
            errors.append("MP_ACCESS_TOKEN é obrigatório quando PAYMENT_PROVIDER=mercadopago.")
        if not (settings.mp_webhook_secret or "").strip():
            errors.append("MP_WEBHOOK_SECRET é obrigatório quando PAYMENT_PROVIDER=mercadopago.")

    if settings.email_provider == "console":
        errors.append(
            "EMAIL_PROVIDER=console não é permitido em produção (configure 'resend' ou 'smtp')."
        )
    elif settings.email_provider == "resend":
        if not (settings.resend_api_key or "").strip():
            errors.append("RESEND_API_KEY é obrigatório quando EMAIL_PROVIDER=resend.")
    elif settings.email_provider == "smtp":
        if not (
            (settings.smtp_host or "").strip()
            and (settings.smtp_user or "").strip()
            and (settings.smtp_password or "").strip()
        ):
            errors.append(
                "SMTP_HOST, SMTP_USER e SMTP_PASSWORD são obrigatórios quando EMAIL_PROVIDER=smtp."
            )

    if errors:
        joined = " | ".join(errors)
        raise RuntimeError(f"Configuração de produção inválida: {joined}")
