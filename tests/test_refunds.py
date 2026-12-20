"""Tests for customer cancellation eligibility, partial refunds, provider failures, and QR invalidation (RF30-RF37)."""

from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.models import EventConfig, Order, Payment, Refund, Ticket, User
from app.services.orders import BRT_TZ
from app.services.payments import FakePixProvider, get_payment_provider, reset_fake_provider
from app.services.refunds import (
    compute_ticket_refund_amount,
    is_before_cancellation_deadline,
    is_order_within_refund_days,
)
from app.services.security import hash_password
from tests.conftest import extract_csrf


def _create_user(db: Session, *, email: str | None = None, name: str = "Cliente Teste") -> User:
    suffix = secrets.token_hex(4)
    user = User(
        name=name,
        email=email or f"refund-{suffix}@example.com",
        cpf=f"{secrets.randbelow(900) + 100}.{secrets.randbelow(900) + 100}.{secrets.randbelow(900) + 100}-00",
        birth_date=date(1997, 3, 15),
        password_hash=hash_password("SenhaForte123"),
        terms_version="1.0",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _create_order_with_tickets(
    db: Session,
    user: User,
    *,
    quantity: int = 1,
    unit_price: Decimal = Decimal("85.00"),
    order_status: str = "paid",
    ticket_statuses: list[str] | None = None,
    paid_at: datetime | None = None,
) -> tuple[Order, Payment, list[Ticket]]:
    now = datetime.now(timezone.utc)
    confirmed_at = paid_at or (now - timedelta(hours=2))
    total = (unit_price * quantity).quantize(Decimal("0.01"))
    order = Order(
        user_id=user.id,
        quantity=quantity,
        total_amount=total,
        status=order_status,
        created_at=confirmed_at,
    )
    db.add(order)
    db.flush()

    payment = Payment(
        order_id=order.id,
        mp_payment_id=f"fake_pix_{secrets.token_hex(8)}",
        status="paid" if order_status == "paid" else order_status,
        amount=total,
        created_at=confirmed_at,
        updated_at=confirmed_at,
    )
    db.add(payment)
    db.flush()

    statuses = ticket_statuses or ([order_status] * quantity)
    tickets: list[Ticket] = []
    for st in statuses:
        t = Ticket(
            order_id=order.id,
            token=secrets.token_urlsafe(32),
            short_code=f"SK-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}",
            status=st,
            used_at=now - timedelta(minutes=30) if st == "used" else None,
            refunded_at=now - timedelta(minutes=30) if st == "refunded" else None,
        )
        db.add(t)
        tickets.append(t)

    db.commit()
    for t in tickets:
        db.refresh(t)
    db.refresh(order)
    db.refresh(payment)
    return order, payment, tickets


def _login_user(client: TestClient, email: str, password: str = "SenhaForte123") -> None:
    get_res = client.get("/entrar", follow_redirects=False)
    assert get_res.status_code == 200
    csrf = extract_csrf(get_res.text)
    post_res = client.post(
        "/entrar",
        data={"email": email, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert post_res.status_code == 303


def _login_staff(client: TestClient, pin: str = "123456") -> str:
    pin_page = client.get("/equipe", follow_redirects=False)
    assert pin_page.status_code == 200
    csrf = extract_csrf(pin_page.text)
    post_res = client.post("/equipe", data={"pin": pin, "csrf_token": csrf}, follow_redirects=False)
    assert post_res.status_code == 303
    scanner = client.get("/equipe/leitor")
    return extract_csrf(scanner.text)


def test_deadline_combinations_and_refund_days() -> None:
    now_utc = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)  # 12:00 BRT

    # Placeholder leaves cancellation deadline open.
    cfg_placeholder = EventConfig(
        id=1, refund_days=7, cancellation_deadline="{{limite_cancelamento}}"
    )
    assert is_before_cancellation_deadline(cfg_placeholder, now=now_utc) is True

    # ISO YYYY-MM-DD allows until 23:59:59 BRT.
    cfg_date = EventConfig(id=1, refund_days=7, cancellation_deadline="2026-12-20")
    assert is_before_cancellation_deadline(
        cfg_date, now=datetime(2026, 12, 20, 23, 0, tzinfo=BRT_TZ)
    ) is True
    assert is_before_cancellation_deadline(
        cfg_date, now=datetime(2026, 12, 21, 0, 0, 1, tzinfo=BRT_TZ)
    ) is False

    # ISO datetime with explicit UTC-3 offset.
    cfg_dt = EventConfig(id=1, refund_days=7, cancellation_deadline="2026-12-20T18:00:00-03:00")
    assert is_before_cancellation_deadline(cfg_dt, now=now_utc) is True
    assert is_before_cancellation_deadline(
        cfg_dt, now=datetime(2026, 12, 20, 21, 1, tzinfo=timezone.utc)
    ) is False

    # Outside refund_days even if before cancellation_deadline.
    old_paid_at = now_utc - timedelta(days=8)
    order = Order(id=1, user_id=1, quantity=2, total_amount=Decimal("170.00"), status="paid", created_at=old_paid_at)
    order.payments = [
        Payment(
            id=1,
            order_id=1,
            mp_payment_id="fake_1",
            status="paid",
            amount=Decimal("170.00"),
            created_at=old_paid_at,
            updated_at=old_paid_at,
        )
    ]
    cfg_future_deadline = EventConfig(id=1, refund_days=7, cancellation_deadline="2027-01-10")
    assert is_before_cancellation_deadline(cfg_future_deadline, now=now_utc) is True
    assert is_order_within_refund_days(order, cfg_future_deadline, now=now_utc) is False

    # Inside refund_days but past cancellation_deadline.
    recent_paid_at = now_utc - timedelta(days=2)
    order_recent = Order(
        id=2, user_id=1, quantity=1, total_amount=Decimal("85.00"), status="paid", created_at=recent_paid_at
    )
    order_recent.payments = [
        Payment(
            id=2,
            order_id=2,
            mp_payment_id="fake_2",
            status="paid",
            amount=Decimal("85.00"),
            created_at=recent_paid_at,
            updated_at=recent_paid_at,
        )
    ]
    cfg_past_deadline = EventConfig(id=1, refund_days=7, cancellation_deadline="2026-12-19")
    assert is_order_within_refund_days(order_recent, cfg_past_deadline, now=now_utc) is True
    assert is_before_cancellation_deadline(cfg_past_deadline, now=now_utc) is False

    # Unit refund amount comes from original order total, not current config.
    assert compute_ticket_refund_amount(order) == Decimal("85.00")


def test_partial_refund_uses_original_order_price_and_invalidates_qr_immediately(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    reset_fake_provider()
    with db_session_factory() as db:
        user = _create_user(db)
        order, payment, tickets = _create_order_with_tickets(
            db, user, quantity=3, unit_price=Decimal("85.00")
        )
        # Change current event price to verify refund uses original order amount (R$ 85,00).
        cfg = db.get(EventConfig, 1)
        assert cfg is not None
        cfg.price_amount = Decimal("120.00")
        cfg.refund_days = 10
        cfg.cancellation_deadline = "31/12/2030"
        cfg.refund_eta = "7 dias úteis"
        db.commit()

        target = tickets[0]
        others = [tickets[1], tickets[2]]

    _login_user(client, user.email)

    # My tickets shows cancel CTA when eligible.
    my_page = client.get("/meus-ingressos")
    assert my_page.status_code == 200
    assert "Cancelar ingresso" in my_page.text
    assert "31/12/2030" in my_page.text

    # Select screen shows dynamic placeholders and supports ?codigo= pre-selection.
    sel = client.get(f"/cancelar?codigo={target.short_code}")
    assert sel.status_code == 200
    assert "O QR Code deixa de valer na hora e esta ação não pode ser desfeita." in sel.text
    assert "10 dias" in sel.text
    assert "31/12/2030" in sel.text
    assert "7 dias úteis" in sel.text
    assert "R$ 85,00" in sel.text
    assert "R$ 120,00" not in sel.text
    csrf = extract_csrf(sel.text)

    # Submit refund for 1 of 3 tickets (PRG -> /cancelar/solicitado).
    submit = client.post(
        "/cancelar",
        data={"csrf_token": csrf, "ticket_ids": [str(target.id)]},
        follow_redirects=False,
    )
    assert submit.status_code == 303
    location = submit.headers["location"]
    assert location.startswith("/cancelar/solicitado?r=")

    success = client.get(location)
    assert success.status_code == 200
    assert "Reembolso solicitado" in success.text
    assert target.short_code in success.text
    assert "R$ 85,00" in success.text
    assert "pode levar até" in success.text
    assert "7 dias úteis" in success.text
    assert "em instantes" not in success.text.lower()

    # Check DB state: target refunded, Refund row approved, payment updated_at preserved, others paid.
    with db_session_factory() as db:
        t_ref = db.get(Ticket, target.id)
        assert t_ref is not None
        assert t_ref.status == "refunded"
        assert t_ref.refunded_at is not None

        refund_row = db.scalar(select(Refund).where(Refund.ticket_id == target.id))
        assert refund_row is not None
        assert refund_row.source == "cliente"
        assert refund_row.status == "approved"
        assert refund_row.amount == Decimal("85.00")
        assert refund_row.mp_refund_id is not None

        pay_ref = db.get(Payment, payment.id)
        assert pay_ref is not None
        assert pay_ref.status == "paid"

        for other in others:
            o_ref = db.get(Ticket, other.id)
            assert o_ref is not None
            assert o_ref.status == "paid"

    # Immediate QR invalidation for refunded ticket; others remain valid (200).
    assert client.get(f"/t/{target.token}/qr.png").status_code == 404
    pub_refunded = client.get(f"/t/{target.token}")
    assert pub_refunded.status_code == 200
    assert "Cancelado" in pub_refunded.text or "Inválido" in pub_refunded.text or "reembolsado" in pub_refunded.text.lower()

    for other in others:
        assert client.get(f"/t/{other.token}/qr.png").status_code == 200

    # Gate blocks the refunded ticket.
    staff_csrf = _login_staff(client)
    gate_res = client.post(f"/equipe/confirmar/{target.token}", data={"csrf_token": staff_csrf})
    assert gate_res.status_code == 200
    assert "Ingresso inválido" in gate_res.text


def test_ineligible_tickets_disabled_and_rejected(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    reset_fake_provider()
    with db_session_factory() as db:
        user = _create_user(db)
        _, _, tickets_mixed = _create_order_with_tickets(
            db,
            user,
            quantity=3,
            order_status="paid",
            ticket_statuses=["paid", "used", "refunded"],
        )
        paid_t, used_t, refunded_t = tickets_mixed
        _, _, pending_tickets = _create_order_with_tickets(
            db, user, quantity=1, order_status="pending", ticket_statuses=["pending"]
        )
        _, _, expired_tickets = _create_order_with_tickets(
            db, user, quantity=1, order_status="expired", ticket_statuses=["expired"]
        )
        pending_t = pending_tickets[0]
        expired_t = expired_tickets[0]

    _login_user(client, user.email)
    sel = client.get("/cancelar")
    assert sel.status_code == 200
    assert paid_t.short_code in sel.text
    assert used_t.short_code in sel.text
    assert refunded_t.short_code in sel.text
    assert "Já utilizado" in sel.text
    assert "Já reembolsado" in sel.text
    assert "disabled" in sel.text
    csrf = extract_csrf(sel.text)

    for bad_ticket in (used_t, refunded_t, pending_t, expired_t):
        res = client.post(
            "/cancelar",
            data={"csrf_token": csrf, "ticket_ids": [str(bad_ticket.id)]},
        )
        assert res.status_code == 400


def test_provider_failure_exception_and_dev_flag(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_fake_provider()
    with db_session_factory() as db:
        user = _create_user(db)
        _, _, tickets = _create_order_with_tickets(db, user, quantity=1)
        ticket = tickets[0]

    _login_user(client, user.email)
    sel = client.get("/cancelar")
    csrf = extract_csrf(sel.text)

    provider = get_payment_provider()
    assert isinstance(provider, FakePixProvider)

    # 1) Provider returns status="failed"
    provider.set_fail_refunds(True)
    fail_res = client.post(
        "/cancelar",
        data={"csrf_token": csrf, "ticket_ids": [str(ticket.id)]},
    )
    assert fail_res.status_code == 502
    assert "Erro no reembolso" in fail_res.text
    assert ticket.short_code in fail_res.text
    provider.set_fail_refunds(False)

    # 2) Provider raises an exception
    def _boom(_pid: str, _amt: Decimal):
        raise RuntimeError("MP timeout")

    with monkeypatch.context() as mp:
        mp.setattr(provider, "refund_payment", _boom)
        exc_res = client.post(
            "/cancelar",
            data={"csrf_token": csrf, "ticket_ids": [str(ticket.id)]},
        )
    assert exc_res.status_code == 502
    assert "Erro no reembolso" in exc_res.text

    # Ticket stays paid and QR stays 200; failed Refund rows recorded.
    with db_session_factory() as db:
        refreshed = db.get(Ticket, ticket.id)
        assert refreshed is not None
        assert refreshed.status == "paid"
        failed_rows = db.scalars(
            select(Refund).where(Refund.ticket_id == ticket.id, Refund.status == "failed")
        ).all()
        assert len(failed_rows) == 2

    assert client.get(f"/t/{ticket.token}/qr.png").status_code == 200

    # 3) simular_erro=1 is IGNORED when APP_ENV != dev (test env here).
    sim_ignored = client.post(
        "/cancelar",
        data={"csrf_token": csrf, "ticket_ids": [str(ticket.id)], "simular_erro": "1"},
        follow_redirects=False,
    )
    assert sim_ignored.status_code == 303
    assert sim_ignored.headers["location"].startswith("/cancelar/solicitado?r=")

    # 4) simular_erro=1 IS honored when APP_ENV == dev.
    with db_session_factory() as db:
        _, _, dev_tickets = _create_order_with_tickets(db, user, quantity=1)
        dev_ticket = dev_tickets[0]
    monkeypatch.setenv("APP_ENV", "dev")
    get_settings.cache_clear()
    dev_sel = client.get("/cancelar")
    assert "MODO DEV" in dev_sel.text
    dev_csrf = extract_csrf(dev_sel.text)
    dev_fail = client.post(
        "/cancelar",
        data={"csrf_token": dev_csrf, "ticket_ids": [str(dev_ticket.id)], "simular_erro": "1"},
    )
    assert dev_fail.status_code == 502
    assert "Erro no reembolso" in dev_fail.text


def test_refund_security_csrf_isolation_and_malformed_inputs(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    reset_fake_provider()

    # Anonymous user redirected to login.
    anon = client.get("/cancelar", follow_redirects=False)
    assert anon.status_code == 303
    assert anon.headers["location"] == "/entrar?next=%2Fcancelar"

    with db_session_factory() as db:
        user_a = _create_user(db, name="Alice")
        user_b = _create_user(db, name="Bob")
        _, _, tickets_a = _create_order_with_tickets(db, user_a, quantity=1)
        _, _, tickets_b = _create_order_with_tickets(db, user_b, quantity=1)
        t_a = tickets_a[0]
        t_b = tickets_b[0]

    _login_user(client, user_a.email)
    sel = client.get("/cancelar")
    csrf = extract_csrf(sel.text)

    # Invalid CSRF -> 403 HTML
    bad_csrf = client.post(
        "/cancelar",
        data={"csrf_token": "invalid", "ticket_ids": [str(t_a.id)]},
    )
    assert bad_csrf.status_code == 403
    assert "text/html" in bad_csrf.headers.get("content-type", "")

    # Cannot cancel another user's ticket.
    other_res = client.post(
        "/cancelar",
        data={"csrf_token": csrf, "ticket_ids": [str(t_b.id)]},
    )
    assert other_res.status_code == 404

    # Empty and malformed ticket_ids never 500.
    empty_res = client.post("/cancelar", data={"csrf_token": csrf})
    assert empty_res.status_code == 400

    for bad_id in ("abc", "-1", "0", "99999999999999999999"):
        mal_res = client.post(
            "/cancelar",
            data={"csrf_token": csrf, "ticket_ids": [bad_id]},
        )
        assert mal_res.status_code == 400

    # Duplicate valid ID is deduplicated and succeeds once.
    dup_res = client.post(
        "/cancelar",
        data={"csrf_token": csrf, "ticket_ids": [str(t_a.id), str(t_a.id)]},
        follow_redirects=False,
    )
    assert dup_res.status_code == 303
    success_loc = dup_res.headers["location"]

    # Invalid ?r= redirects safely to /meus-ingressos.
    for bad_r in ("", "abc", "-5", "99999999999999999999"):
        r_res = client.get(f"/cancelar/solicitado?r={bad_r}", follow_redirects=False)
        assert r_res.status_code == 303
        assert r_res.headers["location"] == "/meus-ingressos"

    # User B cannot view User A's refund success page.
    client.cookies.clear()
    _login_user(client, user_b.email)
    steal_res = client.get(success_loc, follow_redirects=False)
    assert steal_res.status_code == 303
    assert steal_res.headers["location"] == "/meus-ingressos"
