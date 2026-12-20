"""Tests for Phase 9: Postgres normalization, Alembic migrations, prod guards, readiness, and RF12."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings, validate_production_settings
from app.db import Base, normalize_database_url
from app.models import ContentEntry, EventConfig, Order, Payment, User, utcnow
from app.seed import ensure_seed_data
from app.services.orders import reconcile_pending_payments
from app.services.payments import (
    PaymentProvider,
    PaymentProviderError,
    PaymentStatusResult,
    PixChargeRequest,
    PixChargeResult,
    RefundResult,
)
from app.services.readiness import build_event_readiness_report
from app.services.security import hash_password
from scripts.migrate_and_seed import INITIAL_SCHEMA_TABLES, run_migrate_and_seed
from tests.conftest import extract_csrf


def _admin_login(client: TestClient) -> None:
    get_resp = client.get("/admin/entrar")
    assert get_resp.status_code == 200
    csrf = extract_csrf(get_resp.text)
    post_resp = client.post(
        "/admin/entrar",
        data={"username": "admin", "password": "admin123456", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert post_resp.status_code == 303


def test_normalize_database_url_and_psycopg_import() -> None:
    import psycopg  # noqa: F401 - verifies driver is installed

    assert (
        normalize_database_url("postgres://user:pass%40word@host:5432/db?sslmode=require")
        == "postgresql+psycopg://user:pass%40word@host:5432/db?sslmode=require"
    )
    assert (
        normalize_database_url("postgresql://user:pass%40word@host/db")
        == "postgresql+psycopg://user:pass%40word@host/db"
    )
    assert (
        normalize_database_url("postgresql+psycopg://user:pass@host/db")
        == "postgresql+psycopg://user:pass@host/db"
    )
    assert normalize_database_url("sqlite:///./data/app.db") == "sqlite:///./data/app.db"


def test_alembic_roundtrip_and_migrate_and_seed_legacy_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root_dir = Path(__file__).resolve().parents[1]
    alembic_ini = str(root_dir / "alembic.ini")

    # 1. Full Alembic roundtrip: upgrade -> seed -> downgrade -> upgrade
    db_file = tmp_path / "alembic_roundtrip.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()

    cfg = Config(alembic_ini)
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    engine = create_engine(db_url, future=True)
    factory = sessionmaker(bind=engine, future=True)
    with factory() as db:
        event_cfg = ensure_seed_data(db)
        assert event_cfg.event_name == "Cervanelas"
    engine.dispose()

    command.downgrade(cfg, "base")
    engine = create_engine(db_url, future=True)
    assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
    engine.dispose()

    command.upgrade(cfg, "head")
    engine = create_engine(db_url, future=True)
    tables_after = set(inspect(engine).get_table_names())
    assert INITIAL_SCHEMA_TABLES.issubset(tables_after)
    assert "alembic_version" in tables_after
    engine.dispose()

    # 2. Pre-existing DB created via create_all (without alembic_version) should be stamped.
    legacy_file = tmp_path / "legacy.db"
    legacy_url = f"sqlite:///{legacy_file.as_posix()}"
    legacy_engine = create_engine(legacy_url, future=True)
    Base.metadata.create_all(bind=legacy_engine)
    assert "alembic_version" not in set(inspect(legacy_engine).get_table_names())
    legacy_engine.dispose()

    monkeypatch.setenv("DATABASE_URL", legacy_url)
    get_settings.cache_clear()
    result = run_migrate_and_seed(legacy_url)
    assert result["stamped"] is True
    assert result["dialect"] == "sqlite"

    legacy_engine = create_engine(legacy_url, future=True)
    assert "alembic_version" in set(inspect(legacy_engine).get_table_names())
    legacy_engine.dispose()

    # 3. Running again is idempotent (stamped=False).
    result_second = run_migrate_and_seed(legacy_url)
    assert result_second["stamped"] is False
    get_settings.cache_clear()


def _valid_prod_settings(**overrides: object) -> Settings:
    data: dict[str, object] = {
        "app_env": "prod",
        "base_url": "https://cervanelas.com.br",
        "secret_key": "a-very-strong-production-secret-key-123456",
        "payment_provider": "mercadopago",
        "mp_access_token": "TEST-mp-access-token-secret",
        "mp_webhook_secret": "mp-webhook-secret-value",
        "email_provider": "resend",
        "resend_api_key": "re_secret_api_key_value",
    }
    data.update(overrides)
    return Settings(**data)


def test_validate_production_settings_blocks_misconfigurations() -> None:
    # Valid prod passes
    validate_production_settings(_valid_prod_settings())

    # Weak / default SECRET_KEY
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        validate_production_settings(_valid_prod_settings(secret_key="troque-esta-chave"))
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        validate_production_settings(_valid_prod_settings(secret_key="short"))

    # Fake payment provider
    with pytest.raises(RuntimeError, match="PAYMENT_PROVIDER=fake"):
        validate_production_settings(_valid_prod_settings(payment_provider="fake"))

    # Mercado Pago missing credentials
    with pytest.raises(RuntimeError, match="MP_ACCESS_TOKEN"):
        validate_production_settings(_valid_prod_settings(mp_access_token=""))
    with pytest.raises(RuntimeError, match="MP_WEBHOOK_SECRET"):
        validate_production_settings(_valid_prod_settings(mp_webhook_secret=""))

    # Console email provider
    with pytest.raises(RuntimeError, match="EMAIL_PROVIDER=console"):
        validate_production_settings(_valid_prod_settings(email_provider="console"))

    # Resend missing API key
    with pytest.raises(RuntimeError, match="RESEND_API_KEY"):
        validate_production_settings(_valid_prod_settings(resend_api_key=""))

    # SMTP missing credentials
    with pytest.raises(RuntimeError, match="SMTP_HOST"):
        validate_production_settings(
            _valid_prod_settings(
                email_provider="smtp",
                smtp_host="smtp.gmail.com",
                smtp_user="user@gmail.com",
                smtp_password="",
            )
        )


def test_security_headers_and_hsts_in_prod(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert "strict-transport-security" not in resp.headers

    monkeypatch.setenv("APP_ENV", "prod")
    get_settings.cache_clear()
    prod_resp = client.get("/health")
    assert prod_resp.status_code == 200
    assert "max-age=31536000" in (prod_resp.headers.get("strict-transport-security") or "")
    get_settings.cache_clear()


def test_readiness_report_and_admin_checklist_hide_secrets(
    client: TestClient, db_session_factory: sessionmaker[Session]
) -> None:
    # Anonymous user redirected to admin login
    anon = client.get("/admin/checklist", follow_redirects=False)
    assert anon.status_code == 303
    assert anon.headers["location"] == "/admin/entrar"

    # Build report with sensitive-looking provider tokens and ensure none leak
    secret_mp_token = "SUPER-SECRET-MP-TOKEN-XYZ"
    secret_mp_webhook = "SUPER-SECRET-MP-WEBHOOK-XYZ"
    secret_resend = "re_SUPER_SECRET_RESEND_XYZ"
    settings = _valid_prod_settings(
        mp_access_token=secret_mp_token,
        mp_webhook_secret=secret_mp_webhook,
        resend_api_key=secret_resend,
    )

    with db_session_factory() as db:
        cfg = ensure_seed_data(db)
        report_before = build_event_readiness_report(db, settings, cfg)
        assert "{{data_evento}}" in report_before["pending_placeholders"]
        serialized = str(report_before)
        assert secret_mp_token not in serialized
        assert secret_mp_webhook not in serialized
        assert secret_resend not in serialized

        # Fill all EventConfig and ContentEntry placeholders and customize admin/PIN
        cfg.event_date = "20/11/2027"
        cfg.start_time = "22h"
        cfg.venue = "Chácara Só Kanelas"
        cfg.address = "Rua das Flores, 100"
        cfg.map_url = "https://maps.example.com/local"
        cfg.price_label = "R$ 85,00"
        cfg.cancellation_deadline = "2027-11-18"
        cfg.sales_end = "2027-11-20"
        cfg.refund_eta = "5 dias úteis"
        cfg.support_contact = "suporte@cervanelas.com.br"
        cfg.instagram = "@sokanelas"
        cfg.pin_hash = hash_password("987654")
        cfg.admin_password_hash = hash_password("nova-senha-forte-2027")

        for entry in db.query(ContentEntry).all():
            entry.value = {"ok": "preenchido"}
        db.commit()

        report_after = build_event_readiness_report(db, settings, cfg)
        assert report_after["pending_placeholders"] == []
        assert report_after["blockers_count"] == 0

    # Reset admin password to default for login test via HTTP
    with db_session_factory() as db:
        cfg = db.get(EventConfig, 1)
        assert cfg is not None
        cfg.admin_password_hash = hash_password("admin123456")
        db.commit()

    _admin_login(client)
    page = client.get("/admin/checklist")
    assert page.status_code == 200
    assert "Checklist" in page.text
    assert "/webhooks/pagamentos" in page.text


class _FlakyReconcileProvider(PaymentProvider):
    """Test provider where one payment errors and another reports approved."""

    def create_pix_charge(self, request: PixChargeRequest) -> PixChargeResult:
        raise NotImplementedError

    def get_payment_status(self, provider_payment_id: str) -> PaymentStatusResult:
        if provider_payment_id == "PAY-ERR":
            raise PaymentProviderError("Temporary provider failure")
        if provider_payment_id == "PAY-OK":
            return PaymentStatusResult(provider_payment_id="PAY-OK", status="approved")
        return PaymentStatusResult(provider_payment_id=provider_payment_id, status="pending")

    def refund_payment(
        self, provider_payment_id: str, amount: Decimal | None = None
    ) -> RefundResult:
        raise NotImplementedError

    def verify_webhook_signature(
        self, payload: bytes, headers: dict[str, str], query_params: dict[str, str]
    ) -> bool:
        return False

    def parse_webhook_event(
        self, payload: bytes, query_params: dict[str, str]
    ) -> list[tuple[str, str]]:
        return []


def test_reconcile_pending_payments_resilience_and_admin_endpoint(
    client: TestClient, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        ensure_seed_data(db)
        user = User(
            name="Maria Teste",
            email="maria.rf12@example.com",
            cpf="52998224725",
            birth_date=date(1998, 5, 10),
            password_hash=hash_password("senha12345"),
            terms_version="1.0",
            terms_accepted_at=utcnow(),
        )
        db.add(user)
        db.flush()

        order_err = Order(
            user_id=user.id, quantity=1, total_amount=Decimal("85.00"), status="pending"
        )
        order_ok = Order(
            user_id=user.id, quantity=1, total_amount=Decimal("85.00"), status="pending"
        )
        db.add_all([order_err, order_ok])
        db.flush()

        expires = utcnow() + timedelta(minutes=15)
        db.add_all(
            [
                Payment(
                    order_id=order_err.id,
                    mp_payment_id="PAY-ERR",
                    status="pending",
                    amount=Decimal("85.00"),
                    expires_at=expires,
                ),
                Payment(
                    order_id=order_ok.id,
                    mp_payment_id="PAY-OK",
                    status="pending",
                    amount=Decimal("85.00"),
                    expires_at=expires,
                ),
            ]
        )
        db.commit()

        updated = reconcile_pending_payments(db, _FlakyReconcileProvider())
        assert updated == 1

        db.refresh(order_err)
        db.refresh(order_ok)
        assert order_err.status == "pending"
        assert order_ok.status == "paid"

    # Also test POST /admin/pedidos/reconciliar with CSRF
    _admin_login(client)
    dash = client.get("/admin")
    assert dash.status_code == 200
    csrf = extract_csrf(dash.text)
    rec_resp = client.post(
        "/admin/pedidos/reconciliar",
        data={"next_url": "/admin/checklist", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert rec_resp.status_code == 303
    assert rec_resp.headers["location"].startswith("/admin/checklist?ok=")
