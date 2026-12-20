"""Tests for MercadoPagoProvider (Orders API & legacy Payments API), webhook x-signature, and prod guards."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.models import EventConfig, Order, Payment, Refund, Ticket
from app.services.mercadopago import MercadoPagoProvider, _format_mp_expiration_duration
from app.services.payments import (
    FakePixProvider,
    PaymentProviderError,
    PixChargeRequest,
    get_payment_provider,
)
from tests.conftest import extract_csrf


def _sign_mp_webhook(
    secret: str,
    data_id: str,
    request_id: str = "req-123",
    ts: str = "1700000000",
) -> dict[str, str]:
    manifest = f"id:{data_id.lower()};request-id:{request_id};ts:{ts};"
    v1 = hmac.new(
        secret.encode("utf-8"),
        manifest.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "x-signature": f"ts={ts},v1={v1}",
        "x-request-id": request_id,
    }


def _mp_settings(**overrides: Any) -> Settings:
    base = {
        "app_env": "test",
        "payment_provider": "mercadopago",
        "mp_api_mode": "orders",
        "mp_access_token": "TEST-token-secret-123",
        "mp_webhook_secret": "mp-webhook-secret-xyz",
        "mp_api_base_url": "https://api.mercadopago.com",
    }
    base.update(overrides)
    return Settings(**base)


def _sample_charge_req(expires_minutes: int = 15, amount: str = "170.00") -> PixChargeRequest:
    return PixChargeRequest(
        order_id=42,
        amount=Decimal(amount),
        description="2x Ingresso Cervanelas",
        payer_email="comprador@example.com",
        payer_name="Maria da Silva",
        payer_cpf="111.444.777-35",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=expires_minutes),
    )


def _register_user(
    client: TestClient,
    *,
    email: str = "mpuser@example.com",
    cpf: str = "111.444.777-35",
    password: str = "SenhaForte123!",
) -> None:
    page = client.get("/criar-conta")
    assert page.status_code == 200
    csrf = extract_csrf(page.text)
    resp = client.post(
        "/criar-conta",
        data={
            "csrf_token": csrf,
            "name": "Comprador MP",
            "email": email,
            "cpf": cpf,
            "birth_date": "1995-06-15",
            "password": password,
            "password_confirm": password,
            "accept_terms": "on",
        },
        follow_redirects=False,
    )
    assert resp.status_code in (302, 303), resp.text


def _configure_open_event(db_session_factory: sessionmaker[Session]) -> None:
    with db_session_factory() as db:
        cfg = db.get(EventConfig, 1)
        assert cfg is not None
        cfg.price_amount = Decimal("85.00")
        cfg.sales_end = "2099-12-31T23:59:59-03:00"
        cfg.cancellation_deadline = "2099-12-30T23:59:59-03:00"
        cfg.refund_days = 7
        db.commit()


def test_format_mp_expiration_duration_variants() -> None:
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
    assert _format_mp_expiration_duration(now + timedelta(seconds=30), now=now) == "PT30M"
    assert _format_mp_expiration_duration(now + timedelta(minutes=15), now=now) == "PT30M"
    assert _format_mp_expiration_duration(now + timedelta(minutes=45), now=now) == "PT45M"
    assert _format_mp_expiration_duration(now + timedelta(hours=2), now=now) == "PT2H"
    assert _format_mp_expiration_duration(now + timedelta(hours=1, minutes=30), now=now) == "PT1H30M"
    assert _format_mp_expiration_duration(now + timedelta(days=1), now=now) == "P1D"
    assert _format_mp_expiration_duration(now + timedelta(days=1, hours=2, minutes=15), now=now) == "P1DT2H15M"


def test_orders_api_create_pix_charge_and_fallback_qr() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if len(captured) == 1:
            return httpx.Response(
                201,
                json={
                    "id": "ORD01ABC123",
                    "status": "action_required",
                    "transactions": {
                        "payments": [
                            {
                                "id": "PAY01TX1",
                                "status": "action_required",
                                "payment_method": {
                                    "id": "pix",
                                    "type": "bank_transfer",
                                    "qr_code": "000201PIXCODE1",
                                    "qr_code_base64": "BASE64DATA==",
                                },
                            }
                        ]
                    },
                },
            )
        return httpx.Response(
            201,
            json={
                "id": "ORD01NOBASE64",
                "status": "action_required",
                "transactions": {
                    "payments": [
                        {
                            "id": "PAY01TX2",
                            "status": "action_required",
                            "payment_method": {
                                "id": "pix",
                                "type": "bank_transfer",
                                "qr_code": "000201FALLBACKCODE",
                                "qr_code_base64": "",
                            },
                        }
                    ]
                },
            },
        )

    provider = MercadoPagoProvider(_mp_settings(), transport=httpx.MockTransport(handler))
    res1 = provider.create_pix_charge(_sample_charge_req())

    req1 = captured[0]
    assert req1.method == "POST"
    assert req1.url.path == "/v1/orders"
    assert req1.headers["Authorization"] == "Bearer TEST-token-secret-123"
    assert req1.headers.get("X-Idempotency-Key")
    body1 = json.loads(req1.content.decode("utf-8"))
    assert body1["type"] == "online"
    assert body1["processing_mode"] == "automatic"
    assert body1["total_amount"] == "170.00"
    assert body1["external_reference"] == "order_42"
    assert body1["payer"]["first_name"] == "Maria"
    assert body1["payer"]["last_name"] == "da Silva"
    assert body1["payer"]["identification"] == {"type": "CPF", "number": "11144477735"}
    tx_pay = body1["transactions"]["payments"][0]
    assert tx_pay["amount"] == "170.00"
    assert tx_pay["expiration_time"] == "PT30M"
    assert tx_pay["payment_method"] == {"id": "pix", "type": "bank_transfer"}

    assert res1.provider_payment_id == "ORD01ABC123"
    assert res1.copy_paste_code == "000201PIXCODE1"
    assert res1.qr_code_data_uri == "data:image/png;base64,BASE64DATA=="

    # Fallback QR generation when qr_code_base64 is empty
    res2 = provider.create_pix_charge(_sample_charge_req())
    assert res2.provider_payment_id == "ORD01NOBASE64"
    assert res2.copy_paste_code == "000201FALLBACKCODE"
    assert res2.qr_code_data_uri.startswith("data:image/png;base64,")


@pytest.mark.parametrize(
    ("order_status", "tx_status", "expected"),
    [
        ("action_required", "action_required", "pending"),
        ("processed", "processed", "approved"),
        ("expired", "expired", "expired"),
        ("canceled", "canceled", "cancelled"),
    ],
)
def test_orders_api_get_payment_status_mapping(
    order_status: str,
    tx_status: str,
    expected: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1/orders/ORD01STATUS"
        return httpx.Response(
            200,
            json={
                "id": "ORD01STATUS",
                "status": order_status,
                "transactions": {"payments": [{"status": tx_status}]},
            },
        )

    provider = MercadoPagoProvider(_mp_settings(), transport=httpx.MockTransport(handler))
    result = provider.get_payment_status("ORD01STATUS")
    assert result.provider_payment_id == "ORD01STATUS"
    assert result.status == expected


def test_orders_api_refund_total_partial_and_errors() -> None:
    # 1. Total refund (no body)
    total_calls: list[httpx.Request] = []

    def handler_total(request: httpx.Request) -> httpx.Response:
        total_calls.append(request)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "ORD01TOTAL",
                    "total_amount": "85.00",
                    "transactions": {
                        "payments": [{"id": "PAY01TOTAL", "status": "processed"}],
                        "refunds": [],
                    },
                },
            )
        return httpx.Response(
            201,
            json={
                "id": "ORD01TOTAL",
                "status": "refunded",
                "transactions": {
                    "refunds": [{"id": "REF01FULL", "status": "processed"}],
                },
            },
        )

    provider = MercadoPagoProvider(_mp_settings(), transport=httpx.MockTransport(handler_total))
    res_total = provider.refund_payment("ORD01TOTAL", Decimal("85.00"))
    assert res_total.status == "approved"
    assert res_total.provider_refund_id == "REF01FULL"
    assert total_calls[1].url.path == "/v1/orders/ORD01TOTAL/refund"
    assert total_calls[1].headers.get("X-Render-In-Process-Refunds") == "true"
    assert total_calls[1].content == b""

    # 2. Partial refund (transactions body, status in_process accepted)
    partial_calls: list[httpx.Request] = []

    def handler_partial(request: httpx.Request) -> httpx.Response:
        partial_calls.append(request)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "ORD01PART",
                    "total_amount": "170.00",
                    "transactions": {
                        "payments": [{"id": "PAY01PART", "status": "processed"}],
                        "refunds": [],
                    },
                },
            )
        return httpx.Response(
            201,
            json={
                "id": "ORD01PART",
                "status": "partially_refunded",
                "transactions": {
                    "refunds": [{"id": "REF01PART", "status": "in_process"}],
                },
            },
        )

    provider_p = MercadoPagoProvider(_mp_settings(), transport=httpx.MockTransport(handler_partial))
    res_part = provider_p.refund_payment("ORD01PART", Decimal("85.00"))
    assert res_part.status == "approved"
    assert res_part.provider_refund_id == "REF01PART"
    assert partial_calls[1].headers.get("X-Render-In-Process-Refunds") == "true"
    part_body = json.loads(partial_calls[1].content.decode("utf-8"))
    assert part_body == {"transactions": [{"id": "PAY01PART", "amount": "85.00"}]}

    # 3. Refund HTTP failure 400 and 500
    for err_code in (400, 500):

        def handler_err(request: httpx.Request, code: int = err_code) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "id": "ORD01ERR",
                        "total_amount": "170.00",
                        "transactions": {
                            "payments": [{"id": "PAY01ERR", "status": "processed"}],
                            "refunds": [],
                        },
                    },
                )
            return httpx.Response(code, json={"message": "error"})

        provider_err = MercadoPagoProvider(
            _mp_settings(), transport=httpx.MockTransport(handler_err)
        )
        res_err = provider_err.refund_payment("ORD01ERR", Decimal("85.00"))
        assert res_err.status == "failed"
        assert res_err.provider_refund_id == ""


def test_legacy_payments_api_mode() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "POST" and request.url.path == "/v1/payments":
            return httpx.Response(
                201,
                json={
                    "id": 123456789,
                    "status": "pending",
                    "point_of_interaction": {
                        "transaction_data": {
                            "qr_code": "000201LEGACY",
                            "qr_code_base64": "LEGACYB64",
                        }
                    },
                },
            )
        if request.method == "GET" and request.url.path == "/v1/payments/123456789":
            return httpx.Response(200, json={"id": 123456789, "status": "approved"})
        if request.method == "POST" and request.url.path == "/v1/payments/123456789/refunds":
            return httpx.Response(201, json={"id": "999111", "status": "approved"})
        return httpx.Response(404)

    provider = MercadoPagoProvider(
        _mp_settings(mp_api_mode="payments"),
        transport=httpx.MockTransport(handler),
    )

    charge = provider.create_pix_charge(_sample_charge_req())
    assert charge.provider_payment_id == "123456789"
    assert charge.qr_code_data_uri == "data:image/png;base64,LEGACYB64"
    post_body = json.loads(calls[0].content.decode("utf-8"))
    assert post_body["payment_method_id"] == "pix"
    assert "-03:00" in post_body["date_of_expiration"]

    status = provider.get_payment_status("123456789")
    assert status.status == "approved"

    refund = provider.refund_payment("123456789", Decimal("85.00"))
    assert refund.status == "approved"
    assert refund.provider_refund_id == "999111"
    assert calls[2].headers.get("X-Render-In-Process-Refunds") == "true"


def test_webhook_x_signature_validation_and_unknown_order_200(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "wh-secret-test-999"
    monkeypatch.setenv("PAYMENT_PROVIDER", "mercadopago")
    monkeypatch.setenv("MP_ACCESS_TOKEN", "TEST-token-secret-123")
    monkeypatch.setenv("MP_WEBHOOK_SECRET", secret)
    get_settings.cache_clear()

    # Unit check: ORD uppercase normalized to lowercase in manifest
    provider = MercadoPagoProvider(_mp_settings(mp_webhook_secret=secret))
    ord_id = "ORD01UPPERCASE"
    raw_ord = json.dumps({"data": {"id": ord_id}}).encode("utf-8")
    headers_ord = _sign_mp_webhook(secret, ord_id)
    assert provider.verify_webhook_signature(headers_ord, raw_ord, {"data.id": ord_id}) is True

    # Unit check: numeric ID
    num_id = "987654321"
    raw_num = json.dumps({"data": {"id": num_id}}).encode("utf-8")
    headers_num = _sign_mp_webhook(secret, num_id)
    assert provider.verify_webhook_signature(headers_num, raw_num, {"data.id": num_id}) is True

    # Missing x-signature -> 401
    r_missing = client.post("/webhooks/pagamentos?data.id=ORD01UNKNOWN", content=raw_ord)
    assert r_missing.status_code == 401

    # Invalid signature -> 401
    r_bad = client.post(
        "/webhooks/pagamentos?data.id=ORD01UNKNOWN",
        content=raw_ord,
        headers={"x-signature": "ts=1700000000,v1=deadbeef", "x-request-id": "req-1"},
    )
    assert r_bad.status_code == 401

    # Valid signature for order NOT in DB (e.g. MP "Simular notificação") -> 200 not_found without external call
    called = False

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    monkeypatch.setattr(
        "app.routers.checkout.get_payment_provider",
        lambda _cfg=None: MercadoPagoProvider(
            _mp_settings(mp_webhook_secret=secret),
            transport=httpx.MockTransport(fail_if_called),
        ),
    )
    headers_unk = _sign_mp_webhook(secret, "ORD01UNKNOWN")
    r_unk = client.post(
        "/webhooks/pagamentos?data.id=ORD01UNKNOWN",
        content=json.dumps({"data": {"id": "ORD01UNKNOWN"}}).encode("utf-8"),
        headers=headers_unk,
    )
    assert r_unk.status_code == 200
    assert r_unk.json() == {"ok": True, "payment_id": "ORD01UNKNOWN", "result": "not_found"}
    assert called is False

    # Empty MP_WEBHOOK_SECRET -> 401
    monkeypatch.setattr(
        "app.routers.checkout.get_payment_provider",
        lambda _cfg=None: MercadoPagoProvider(_mp_settings(mp_webhook_secret="")),
    )
    r_empty = client.post(
        "/webhooks/pagamentos?data.id=ORD01UNKNOWN",
        content=raw_ord,
        headers=headers_unk,
    )
    assert r_empty.status_code == 401


def test_full_http_flow_with_mercadopago_provider(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_open_event(db_session_factory)
    secret = "wh-secret-flow"
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("PAYMENT_PROVIDER", "mercadopago")
    monkeypatch.setenv("MP_API_MODE", "orders")
    monkeypatch.setenv("MP_ACCESS_TOKEN", "TEST-flow-token")
    monkeypatch.setenv("MP_WEBHOOK_SECRET", secret)
    get_settings.cache_clear()

    state = {"order_status": "action_required", "tx_status": "action_required"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/orders":
            return httpx.Response(
                201,
                json={
                    "id": "ORD01FLOW",
                    "status": "action_required",
                    "transactions": {
                        "payments": [
                            {
                                "id": "PAY01FLOW",
                                "status": "action_required",
                                "payment_method": {
                                    "id": "pix",
                                    "qr_code": "000201FLOWPIX",
                                    "qr_code_base64": "",
                                },
                            }
                        ]
                    },
                },
            )
        if request.method == "GET" and request.url.path == "/v1/orders/ORD01FLOW":
            return httpx.Response(
                200,
                json={
                    "id": "ORD01FLOW",
                    "status": state["order_status"],
                    "total_amount": "170.00",
                    "transactions": {
                        "payments": [{"id": "PAY01FLOW", "status": state["tx_status"]}],
                        "refunds": [],
                    },
                },
            )
        if request.method == "POST" and request.url.path == "/v1/orders/ORD01FLOW/refund":
            return httpx.Response(
                201,
                json={
                    "id": "ORD01FLOW",
                    "status": "partially_refunded",
                    "transactions": {
                        "refunds": [{"id": "REF01FLOW", "status": "processed"}],
                    },
                },
            )
        return httpx.Response(404)

    mock_provider = MercadoPagoProvider(
        _mp_settings(mp_webhook_secret=secret),
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr("app.routers.checkout.get_payment_provider", lambda _cfg=None: mock_provider)
    monkeypatch.setattr("app.routers.refunds.get_payment_provider", lambda _cfg=None: mock_provider)

    _register_user(client)

    confirm_page = client.get("/comprar?quantidade=2")
    assert confirm_page.status_code == 200
    csrf = extract_csrf(confirm_page.text)

    create_resp = client.post(
        "/comprar",
        data={"csrf_token": csrf, "quantidade": "2"},
        follow_redirects=False,
    )
    assert create_resp.status_code == 303
    pix_url = create_resp.headers["location"]

    # Fake simulator card must NOT appear when PAYMENT_PROVIDER=mercadopago
    pix_page = client.get(pix_url)
    assert pix_page.status_code == 200
    assert "Simulador Pix (somente APP_ENV=dev)" not in pix_page.text
    assert "000201FLOWPIX" in pix_page.text

    # Signed webhook transitions order to paid
    state["order_status"] = "processed"
    state["tx_status"] = "processed"
    wh_body = json.dumps({"data": {"id": "ORD01FLOW"}}).encode("utf-8")
    wh_headers = _sign_mp_webhook(secret, "ORD01FLOW")
    wh_resp = client.post("/webhooks/pagamentos?data.id=ORD01FLOW", content=wh_body, headers=wh_headers)
    assert wh_resp.status_code == 200
    assert wh_resp.json()["result"] == "paid"

    with db_session_factory() as db:
        tickets = db.scalars(select(Ticket).order_by(Ticket.id.asc())).all()
        assert len(tickets) == 2
        assert all(t.status == "paid" for t in tickets)
        t1, t2 = tickets[0], tickets[1]

    # QR works while paid
    assert client.get(f"/t/{t1.token}/qr.png").status_code == 200
    assert client.get(f"/t/{t2.token}/qr.png").status_code == 200

    # Partial refund for ticket 1 via /cancelar
    cancel_page = client.get("/cancelar")
    assert cancel_page.status_code == 200
    cancel_csrf = extract_csrf(cancel_page.text)
    cancel_resp = client.post(
        "/cancelar",
        data={"csrf_token": cancel_csrf, "ticket_ids": [str(t1.id)]},
        follow_redirects=False,
    )
    assert cancel_resp.status_code == 303
    assert cancel_resp.headers["location"].startswith("/cancelar/solicitado?r=")

    # Ticket 1 QR immediately returns 404; Ticket 2 stays valid (200)
    assert client.get(f"/t/{t1.token}/qr.png").status_code == 404
    assert client.get(f"/t/{t2.token}/qr.png").status_code == 200

    with db_session_factory() as db:
        refunds = db.scalars(select(Refund)).all()
        assert len(refunds) == 1
        assert refunds[0].mp_refund_id == "REF01FLOW"
        assert refunds[0].status == "approved"


@pytest.mark.parametrize("status_code", [401, 400])
def test_checkout_rollback_when_mp_orders_fails(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    _configure_open_event(db_session_factory)
    monkeypatch.setenv("PAYMENT_PROVIDER", "mercadopago")
    monkeypatch.setenv("MP_ACCESS_TOKEN", "TEST-bad-token")
    get_settings.cache_clear()

    def fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"message": "unauthorized or invalid"})

    monkeypatch.setattr(
        "app.routers.checkout.get_payment_provider",
        lambda _cfg=None: MercadoPagoProvider(
            _mp_settings(), transport=httpx.MockTransport(fail_handler)
        ),
    )

    _register_user(client)
    confirm_page = client.get("/comprar?quantidade=2")
    csrf = extract_csrf(confirm_page.text)

    resp = client.post(
        "/comprar",
        data={"csrf_token": csrf, "quantidade": "2"},
        follow_redirects=False,
    )
    assert resp.status_code == 502
    assert "Mercado Pago" in resp.text

    with db_session_factory() as db:
        assert db.scalar(select(func.count(Order.id))) == 0
        assert db.scalar(select(func.count(Ticket.id))) == 0
        assert db.scalar(select(func.count(Payment.id))) == 0


def test_production_blocks_dev_routes_fake_provider_and_simular_erro(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_open_event(db_session_factory)
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("PAYMENT_PROVIDER", "fake")
    get_settings.cache_clear()

    # /_estilo -> 404
    assert client.get("/_estilo").status_code == 404

    # /_dev/pagamentos/1/simular -> 404
    assert client.post("/_dev/pagamentos/1/simular", data={"action": "approve"}).status_code == 404

    # FakePixProvider blocked in prod
    with pytest.raises(RuntimeError, match="APP_ENV=prod"):
        FakePixProvider(Settings(app_env="prod", payment_provider="fake"))
    with pytest.raises(RuntimeError, match="APP_ENV=prod"):
        get_payment_provider(Settings(app_env="prod", payment_provider="fake"))

    # simular_erro=1 ignored in prod (refund succeeds via mock provider)
    monkeypatch.setenv("PAYMENT_PROVIDER", "mercadopago")
    monkeypatch.setenv("MP_ACCESS_TOKEN", "TEST-prod-token")
    monkeypatch.setenv("MP_WEBHOOK_SECRET", "prod-wh-secret")
    monkeypatch.setenv("EMAIL_PROVIDER", "resend")
    monkeypatch.setenv("RESEND_API_KEY", "re_test_prod_key_123456")
    monkeypatch.setenv("RECONCILE_INTERVAL_SECONDS", "0")
    get_settings.cache_clear()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "ORD01PROD",
                    "total_amount": "85.00",
                    "transactions": {
                        "payments": [{"id": "PAY01PROD", "status": "processed"}],
                        "refunds": [],
                    },
                },
            )
        return httpx.Response(
            201,
            json={
                "id": "ORD01PROD",
                "status": "refunded",
                "transactions": {"refunds": [{"id": "REF01PROD", "status": "processed"}]},
            },
        )

    mock_provider = MercadoPagoProvider(
        _mp_settings(app_env="prod"),
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr("app.routers.refunds.get_payment_provider", lambda _cfg=None: mock_provider)

    from app.main import app
    from app.models import User

    with TestClient(app, base_url="https://testserver") as https_client:
        _register_user(https_client, email="produser@example.com", cpf="111.444.777-35")
        with db_session_factory() as db:
            user = db.scalar(select(User).where(User.email == "produser@example.com"))
            assert user is not None
            order = Order(
                user_id=user.id,
                quantity=1,
                total_amount=Decimal("85.00"),
                status="paid",
            )
            db.add(order)
            db.flush()
            db.add(
                Payment(
                    order_id=order.id,
                    mp_payment_id="ORD01PROD",
                    status="paid",
                    amount=Decimal("85.00"),
                    updated_at=datetime.now(timezone.utc),
                )
            )
            ticket = Ticket(
                order_id=order.id,
                token="tok_prod_test_1234567890",
                short_code="SK-PROD-0001",
                status="paid",
            )
            db.add(ticket)
            db.commit()
            ticket_id = ticket.id

        cancel_page = https_client.get("/cancelar")
        assert cancel_page.status_code == 200
        assert "simular_erro" not in cancel_page.text
        csrf = extract_csrf(cancel_page.text)

        resp = https_client.post(
            "/cancelar",
            data={"csrf_token": csrf, "ticket_ids": [str(ticket_id)], "simular_erro": "1"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/cancelar/solicitado?r=")


def test_orders_api_retries_with_sandbox_testuser_email() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if len(captured) == 1:
            return httpx.Response(
                400,
                json={
                    "errors": [
                        {
                            "code": "invalid_payer_email",
                            "message": "Email format is invalid for sandbox environment, must contains '@testuser.com'",
                        }
                    ]
                },
            )
        return httpx.Response(
            201,
            json={
                "id": "ORD01SANDBOX1",
                "status": "action_required",
                "transactions": {
                    "payments": [
                        {
                            "id": "PAY01SB1",
                            "status": "action_required",
                            "payment_method": {
                                "id": "pix",
                                "type": "bank_transfer",
                                "qr_code": "000201SANDBOXPIX",
                                "qr_code_base64": "U0FOREJPWA==",
                            },
                        }
                    ]
                },
            },
        )

    provider = MercadoPagoProvider(_mp_settings(), transport=httpx.MockTransport(handler))
    res = provider.create_pix_charge(_sample_charge_req())

    assert len(captured) == 2
    retry_body = json.loads(captured[1].content.decode("utf-8"))
    assert retry_body["payer"] == {
        "email": "test_payer_42@testuser.com",
        "first_name": "APRO",
    }
    assert res.provider_payment_id == "ORD01SANDBOX1"
    assert res.copy_paste_code == "000201SANDBOXPIX"


def test_orders_api_friendly_error_messages_without_leaking_token() -> None:
    secret_token = "TEST-super-secret-token-999"

    # 401 unauthorized
    def handler_401(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": f"invalid token {secret_token}"})

    p401 = MercadoPagoProvider(
        _mp_settings(app_env="dev", mp_access_token=secret_token),
        transport=httpx.MockTransport(handler_401),
    )
    with pytest.raises(PaymentProviderError) as exc401:
        p401.create_pix_charge(_sample_charge_req())
    assert "401/403" in exc401.value.user_message
    assert secret_token not in exc401.value.user_message

    # Same collector/payer CPF or email
    def handler_collector(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"message": "Payer and collector cannot be the same user"},
        )

    p_col = MercadoPagoProvider(
        _mp_settings(app_env="dev", mp_access_token=secret_token),
        transport=httpx.MockTransport(handler_collector),
    )
    with pytest.raises(PaymentProviderError) as exc_col:
        p_col.create_pix_charge(_sample_charge_req())
    assert "mesmo CPF ou e-mail" in exc_col.value.user_message

    # Generic 400 shows sanitized detail in dev, hides in prod
    def handler_generic(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"errors": [{"code": "invalid_amount", "message": f"bad field {secret_token}"}]},
        )

    p_dev = MercadoPagoProvider(
        _mp_settings(app_env="dev", mp_access_token=secret_token),
        transport=httpx.MockTransport(handler_generic),
    )
    with pytest.raises(PaymentProviderError) as exc_dev:
        p_dev.create_pix_charge(_sample_charge_req())
    assert "HTTP 400" in exc_dev.value.user_message
    assert "invalid_amount" in exc_dev.value.user_message
    assert secret_token not in exc_dev.value.user_message

    p_prod = MercadoPagoProvider(
        _mp_settings(app_env="prod", mp_access_token=secret_token),
        transport=httpx.MockTransport(handler_generic),
    )
    with pytest.raises(PaymentProviderError) as exc_prod:
        p_prod.create_pix_charge(_sample_charge_req())
    assert "invalid_amount" not in exc_prod.value.user_message


@pytest.mark.skipif(
    not os.getenv("MP_SANDBOX_LIVE"),
    reason="Live Mercado Pago sandbox test skipped (set MP_SANDBOX_LIVE=1 to run).",
)
def test_live_sandbox_create_and_fetch_order() -> None:
    provider = MercadoPagoProvider(get_settings())
    charge = provider.create_pix_charge(_sample_charge_req(amount="1.00"))
    assert charge.provider_payment_id
    status = provider.get_payment_status(charge.provider_payment_id)
    assert status.status in ("pending", "approved", "expired", "cancelled")
