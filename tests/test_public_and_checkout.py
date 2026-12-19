"""Integration and business-rule tests for public pages and simulated Pix checkout (RF06-RF13)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.models import ContentEntry, EventConfig, Order, Payment, Ticket
from app.services.orders import is_sales_open, reconcile_pending_payments
from app.services.payments import (
    FAKE_SIGNATURE_HEADER,
    FakePixProvider,
    get_payment_provider,
    reset_fake_provider,
    sign_fake_webhook_payload,
)
from tests.conftest import extract_csrf

SHORT_CODE_RE = re.compile(r"^SK-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")


def _register_and_login(
    client: TestClient,
    *,
    name: str = "Ana Souza",
    email: str = "ana@exemplo.com",
    cpf: str = "529.982.247-25",
    birth_date: str = "2000-03-15",
    password: str = "SenhaForte123",
    next_url: str = "",
):
    get_res = client.get("/criar-conta")
    assert get_res.status_code == 200
    csrf = extract_csrf(get_res.text)
    return client.post(
        "/criar-conta",
        data={
            "name": name,
            "email": email,
            "cpf": cpf,
            "birth_date": birth_date,
            "password": password,
            "password_confirm": password,
            "accept_terms": "1",
            "csrf_token": csrf,
            "next": next_url,
        },
        follow_redirects=False,
    )


def _logout(client: TestClient) -> None:
    acc = client.get("/conta")
    csrf = extract_csrf(acc.text)
    client.post("/sair", data={"csrf_token": csrf}, follow_redirects=False)


def _create_order(client: TestClient, qty: int = 2) -> int:
    page = client.get(f"/comprar?quantidade={qty}")
    assert page.status_code == 200
    csrf = extract_csrf(page.text)
    res = client.post(
        "/comprar",
        data={"quantidade": str(qty), "csrf_token": csrf},
        follow_redirects=False,
    )
    assert res.status_code == 303
    location = res.headers["location"]
    assert location.startswith("/pagamento/")
    return int(location.rsplit("/", 1)[-1])


def test_public_home_and_lineup_render_placeholders(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    home = client.get("/")
    assert home.status_code == 200
    assert "Cervanelas" in home.text
    assert "Chubasa" not in home.text
    assert "República Só Kanelas" in home.text
    assert "{{data_evento}}" in home.text
    assert "{{hora_inicio}}" in home.text
    assert "{{local}}" in home.text
    assert "{{preco_ingresso}}" in home.text
    assert "{{foto_hero}}" in home.text
    assert "{{foto_palco}}" in home.text
    assert "{{foto_bar}}" in home.text
    assert "Proibido para menores de 18 anos" in home.text
    assert "Taxa zero no Pix" in home.text

    lineup = client.get("/lineup")
    assert lineup.status_code == 200
    assert "Line-up" in lineup.text
    assert "{{lineup}}" in lineup.text
    assert "{{foto_palco}}" in lineup.text
    assert "{{foto_bar}}" in lineup.text
    assert "Chubasa" not in lineup.text

    # Adding structured lineup items renders them dynamically from DB content.
    with db_session_factory() as db:
        entry = db.get(ContentEntry, "lineup")
        assert entry is not None
        updated = dict(entry.value)
        updated["items"] = [
            {"name": "Atração Teste", "time": "23:00", "genre": "Eletrônica", "featured": True}
        ]
        entry.value = updated
        db.commit()

    lineup_filled = client.get("/lineup")
    assert lineup_filled.status_code == 200
    assert "Atração Teste" in lineup_filled.text
    assert "23:00" in lineup_filled.text
    assert "Destaque" in lineup_filled.text


def test_sales_end_closes_home_and_blocks_checkout(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    # Default placeholder keeps sales open.
    with db_session_factory() as db:
        cfg = db.get(EventConfig, 1)
        assert cfg is not None
        assert is_sales_open(cfg) is True

        # Past date closes sales.
        cfg.sales_end = "2020-01-01"
        db.commit()
        assert is_sales_open(cfg) is False

    home = client.get("/")
    assert home.status_code == 200
    assert "Vendas encerradas" in home.text
    assert 'action="/comprar"' not in home.text

    # Register & try to buy -> blocked with 400.
    r_reg = _register_and_login(client)
    assert r_reg.status_code == 303

    get_buy = client.get("/comprar?quantidade=2")
    assert get_buy.status_code == 400
    assert "Vendas encerradas" in get_buy.text

    csrf = extract_csrf(client.get("/conta").text)
    post_buy = client.post("/comprar", data={"quantidade": "2", "csrf_token": csrf})
    assert post_buy.status_code == 400
    assert "Vendas encerradas" in post_buy.text

    # Future date re-opens sales.
    with db_session_factory() as db:
        cfg = db.get(EventConfig, 1)
        assert cfg is not None
        cfg.sales_end = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%d")
        db.commit()
        assert is_sales_open(cfg) is True

    home_open = client.get("/")
    assert home_open.status_code == 200
    assert 'action="/comprar"' in home_open.text


def test_quantity_preserved_through_register_and_login_and_ticket_codes(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    reset_fake_provider()

    # Unauthenticated visitor choosing qty=3 is redirected to login preserving next.
    redir = client.get("/comprar?quantidade=3", follow_redirects=False)
    assert redir.status_code == 303
    assert redir.headers["location"] == "/entrar?next=%2Fcomprar%3Fquantidade%3D3"

    # Register preserving next -> lands back on /comprar?quantidade=3.
    reg = _register_and_login(client, next_url="/comprar?quantidade=3")
    assert reg.status_code == 303
    assert reg.headers["location"] == "/comprar?quantidade=3"

    confirm = client.get("/comprar?quantidade=3")
    assert confirm.status_code == 200
    assert 'value="3"' in confirm.text

    # Logout and login preserving next -> also lands back on /comprar?quantidade=3.
    _logout(client)
    login_page = client.get("/entrar?next=%2Fcomprar%3Fquantidade%3D3")
    assert login_page.status_code == 200
    login_csrf = extract_csrf(login_page.text)
    login_res = client.post(
        "/entrar",
        data={
            "email": "ana@exemplo.com",
            "password": "SenhaForte123",
            "next": "/comprar?quantidade=3",
            "csrf_token": login_csrf,
        },
        follow_redirects=False,
    )
    assert login_res.status_code == 303
    assert login_res.headers["location"] == "/comprar?quantidade=3"

    # Create order for 3 tickets.
    order_id = _create_order(client, qty=3)

    with db_session_factory() as db:
        order = db.get(Order, order_id)
        assert order is not None
        assert order.quantity == 3
        assert order.total_amount == Decimal("255.00")
        assert order.status == "pending"

        tickets = db.scalars(select(Ticket).where(Ticket.order_id == order_id)).all()
        assert len(tickets) == 3
        tokens = set()
        codes = set()
        for t in tickets:
            assert t.status == "pending"
            assert len(t.token) >= 40
            assert SHORT_CODE_RE.match(t.short_code), f"Unexpected short_code: {t.short_code}"
            tokens.add(t.token)
            codes.add(t.short_code)
        assert len(tokens) == 3
        assert len(codes) == 3

        payment = db.scalar(select(Payment).where(Payment.order_id == order_id))
        assert payment is not None
        assert payment.status == "pending"
        assert payment.pix_qr_code and payment.pix_qr_code.startswith("data:image/png;base64,")
        assert payment.pix_copy_paste and payment.pix_copy_paste.startswith("000201")


def test_direct_access_to_confirmado_does_not_confirm_pending_order(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    reset_fake_provider()
    _register_and_login(client)
    order_id = _create_order(client, qty=2)

    res = client.get(f"/pagamento/{order_id}/confirmado", follow_redirects=False)
    assert res.status_code == 303
    assert res.headers["location"] == f"/pagamento/{order_id}"

    with db_session_factory() as db:
        order = db.get(Order, order_id)
        assert order is not None and order.status == "pending"
        pending_count = db.scalar(
            select(func.count(Ticket.id)).where(Ticket.order_id == order_id, Ticket.status == "pending")
        )
        assert pending_count == 2

    # /meus-ingressos shows Aguardando pagamento state.
    my_tickets = client.get("/meus-ingressos")
    assert my_tickets.status_code == 200
    assert "Aguardando pagamento" in my_tickets.text
    assert "Voltar ao pagamento" in my_tickets.text


def test_webhook_signature_and_idempotency(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    reset_fake_provider()
    _register_and_login(client)
    order_id = _create_order(client, qty=2)

    with db_session_factory() as db:
        payment = db.scalar(select(Payment).where(Payment.order_id == order_id))
        assert payment is not None and payment.mp_payment_id is not None
        mp_id = payment.mp_payment_id

    raw_body = json.dumps({"data": {"id": mp_id}}).encode("utf-8")

    # Invalid signature -> 401.
    bad = client.post(
        "/webhooks/pagamentos",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            FAKE_SIGNATURE_HEADER: "sha256=invalid",
        },
    )
    assert bad.status_code == 401

    # Simulate approval in provider and deliver signed webhook 3 times.
    provider = get_payment_provider()
    assert isinstance(provider, FakePixProvider)
    provider.set_simulated_status(mp_id, "approved")
    valid_sig = sign_fake_webhook_payload(raw_body, get_settings().webhook_secret)

    results = []
    for _ in range(3):
        resp = client.post(
            "/webhooks/pagamentos",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                FAKE_SIGNATURE_HEADER: valid_sig,
            },
        )
        assert resp.status_code == 200
        results.append(resp.json()["result"])

    assert results == ["paid", "already_paid", "already_paid"]

    with db_session_factory() as db:
        order = db.get(Order, order_id)
        assert order is not None and order.status == "paid"
        ticket_count = db.scalar(select(func.count(Ticket.id)).where(Ticket.order_id == order_id))
        paid_count = db.scalar(
            select(func.count(Ticket.id)).where(Ticket.order_id == order_id, Ticket.status == "paid")
        )
        assert ticket_count == 2
        assert paid_count == 2

    success_page = client.get(f"/pagamento/{order_id}/confirmado")
    assert success_page.status_code == 200
    assert "Pagamento confirmado" in success_page.text


def test_active_polling_fallback_reconciles_missed_webhook(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    reset_fake_provider()
    _register_and_login(client)
    order_id = _create_order(client, qty=1)

    with db_session_factory() as db:
        payment = db.scalar(select(Payment).where(Payment.order_id == order_id))
        assert payment is not None and payment.mp_payment_id is not None
        mp_id = payment.mp_payment_id

    provider = get_payment_provider()
    assert isinstance(provider, FakePixProvider)
    provider.set_simulated_status(mp_id, "approved")

    # Reconcile via background fallback helper without webhook.
    with db_session_factory() as db:
        updated = reconcile_pending_payments(db, provider)
        assert updated == 1
        order = db.get(Order, order_id)
        assert order is not None and order.status == "paid"

    # Also verify /status endpoint returns paid + redirect_url.
    status_res = client.get(f"/pagamento/{order_id}/status")
    assert status_res.status_code == 200
    payload = status_res.json()
    assert payload["status"] == "paid"
    assert payload["redirect_url"] == f"/pagamento/{order_id}/confirmado"


def test_expired_pix_and_generate_new_pix_same_quantity(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    reset_fake_provider()
    _register_and_login(client)
    order_id = _create_order(client, qty=4)

    # Backdate expires_at to simulate timeout.
    with db_session_factory() as db:
        payment = db.scalar(select(Payment).where(Payment.order_id == order_id))
        assert payment is not None
        payment.expires_at = datetime.now(timezone.utc) - timedelta(minutes=2)
        db.commit()

    # Visiting /pagamento/{id} reconciles and redirects to /expirado.
    pix_res = client.get(f"/pagamento/{order_id}", follow_redirects=False)
    assert pix_res.status_code == 303
    assert pix_res.headers["location"] == f"/pagamento/{order_id}/expirado"

    expired_page = client.get(f"/pagamento/{order_id}/expirado")
    assert expired_page.status_code == 200
    assert "Pix expirado" in expired_page.text
    csrf = extract_csrf(expired_page.text)

    # Generate new Pix preserves quantity=4.
    renew_res = client.post(
        f"/pedidos/{order_id}/novo-pix",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert renew_res.status_code == 303
    new_order_id = int(renew_res.headers["location"].rsplit("/", 1)[-1])
    assert new_order_id != order_id

    with db_session_factory() as db:
        old_order = db.get(Order, order_id)
        new_order = db.get(Order, new_order_id)
        assert old_order is not None and old_order.status == "expired"
        assert new_order is not None and new_order.status == "pending"
        assert new_order.quantity == 4
        assert new_order.total_amount == Decimal("340.00")


def test_order_isolation_and_prod_guards(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_fake_provider()
    # User A creates an order.
    _register_and_login(client, email="usera@exemplo.com", cpf="529.982.247-25")
    order_id = _create_order(client, qty=1)
    with db_session_factory() as db:
        payment = db.scalar(select(Payment).where(Payment.order_id == order_id))
        assert payment is not None
        payment_id = payment.id

    # Simulator endpoint must return 404 outside APP_ENV=dev (fixture uses test).
    csrf_a = extract_csrf(client.get("/conta").text)
    sim_test = client.post(
        f"/_dev/pagamentos/{payment_id}/simular",
        data={"action": "approve", "csrf_token": csrf_a},
    )
    assert sim_test.status_code == 404

    # Logout and register User B.
    _logout(client)
    _register_and_login(client, name="Carlos Lima", email="userb@exemplo.com", cpf="168.995.350-09")

    assert client.get(f"/pagamento/{order_id}").status_code == 404
    assert client.get(f"/pagamento/{order_id}/status").status_code == 404
    assert client.get(f"/pagamento/{order_id}/confirmado").status_code == 404
    assert client.get(f"/pagamento/{order_id}/expirado").status_code == 404

    # FakePixProvider strictly refuses to run in APP_ENV=prod.
    monkeypatch.setenv("APP_ENV", "prod")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="APP_ENV=prod"):
            FakePixProvider(get_settings())
        with pytest.raises(RuntimeError, match="APP_ENV=prod"):
            get_payment_provider(get_settings())
    finally:
        get_settings.cache_clear()
