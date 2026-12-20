"""Tests for Fase 4: QR code endpoint, public status /t/{token}, and /meus-ingressos."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import cv2
import numpy as np
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.models import Order, Payment, Ticket, User, utcnow
from app.services.orders import generate_short_code, generate_ticket_token
from app.services.security import hash_password
from tests.conftest import extract_csrf


def _create_user(
    db: Session,
    *,
    email: str = "cliente@exemplo.com",
    cpf: str = "52998224725",
    name: str = "Ana Oliveira",
    password: str = "SenhaForte@123",
) -> User:
    user = User(
        name=name,
        email=email,
        cpf=cpf,
        birth_date=date(1998, 5, 10),
        password_hash=hash_password(password),
        terms_version="1.0",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _login(client: TestClient, email: str, password: str = "SenhaForte@123") -> None:
    page = client.get("/entrar")
    assert page.status_code == 200
    csrf = extract_csrf(page.text)
    resp = client.post(
        "/entrar",
        data={"email": email, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 303


def _create_order_with_ticket(
    db: Session,
    user: User,
    *,
    order_status: str = "paid",
    ticket_status: str = "paid",
    used_at: datetime | None = None,
    refunded_at: datetime | None = None,
    quantity: int = 1,
) -> tuple[Order, list[Ticket]]:
    order = Order(
        user_id=user.id,
        quantity=quantity,
        total_amount=Decimal("85.00") * quantity,
        status=order_status,
    )
    db.add(order)
    db.flush()

    if order_status == "pending":
        db.add(
            Payment(
                order_id=order.id,
                mp_payment_id=f"fake-pay-{order.id}-{generate_short_code()}",
                status="pending",
                amount=order.total_amount,
                pix_copy_paste="000201FAKE",
                expires_at=utcnow() + timedelta(minutes=15),
            )
        )

    tickets: list[Ticket] = []
    for _ in range(quantity):
        ticket = Ticket(
            order_id=order.id,
            token=generate_ticket_token(),
            short_code=generate_short_code(),
            status=ticket_status,
            used_at=used_at,
            refunded_at=refunded_at,
        )
        db.add(ticket)
        tickets.append(ticket)

    db.commit()
    for t in tickets:
        db.refresh(t)
    db.refresh(order)
    return order, tickets


def _decode_qr(png_bytes: bytes) -> str:
    arr = np.frombuffer(png_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    assert img is not None, "Failed to decode QR PNG bytes"
    decoded, _points, _straight = cv2.QRCodeDetector().detectAndDecode(img)
    return decoded


def test_qr_png_active_decodes_etag_and_download(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as db:
        user = _create_user(db)
        _order, [ticket] = _create_order_with_ticket(db, user, order_status="paid", ticket_status="paid")

    resp = client.get(f"/t/{ticket.token}/qr.png")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert "ETag" in resp.headers
    assert "private" in resp.headers.get("cache-control", "")

    expected_url = f"{get_settings().base_url.rstrip('/')}/t/{ticket.token}"
    assert _decode_qr(resp.content) == expected_url

    # ETag conditional request returns 304 Not Modified.
    etag = resp.headers["ETag"]
    not_modified = client.get(f"/t/{ticket.token}/qr.png", headers={"If-None-Match": etag})
    assert not_modified.status_code == 304

    # Optional download=1 sets attachment Content-Disposition.
    dl = client.get(f"/t/{ticket.token}/qr.png?download=1")
    assert dl.status_code == 200
    assert dl.headers.get("content-disposition") == f'attachment; filename="ingresso-{ticket.short_code}.png"'


def test_qr_png_returns_404_for_non_paid_invalid_or_short_code(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as db:
        user = _create_user(db)
        _o1, [pending] = _create_order_with_ticket(db, user, order_status="pending", ticket_status="pending")
        _o2, [used] = _create_order_with_ticket(
            db, user, order_status="paid", ticket_status="used", used_at=utcnow()
        )
        _o3, [refunded] = _create_order_with_ticket(
            db, user, order_status="paid", ticket_status="refunded", refunded_at=utcnow()
        )
        _o4, [expired] = _create_order_with_ticket(db, user, order_status="expired", ticket_status="expired")

    for bad_token in (
        pending.token,
        used.token,
        refunded.token,
        expired.token,
        pending.short_code,
        "SK-ABCD-2345",
        "short-token",
        "x" * 129,
        "a" * 32 + "missing",
    ):
        resp = client.get(f"/t/{bad_token}/qr.png")
        assert resp.status_code == 404, f"Expected 404 for {bad_token!r}, got {resp.status_code}"


def test_public_status_page_all_states_without_login(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    used_utc = datetime(2026, 12, 20, 2, 15, 0, tzinfo=timezone.utc)  # 19/12/2026 às 23:15 in UTC-3
    with db_session_factory() as db:
        user = _create_user(db)
        _o1, [paid] = _create_order_with_ticket(db, user, order_status="paid", ticket_status="paid")
        _o2, [used] = _create_order_with_ticket(
            db, user, order_status="paid", ticket_status="used", used_at=used_utc
        )
        _o3, [refunded] = _create_order_with_ticket(
            db, user, order_status="paid", ticket_status="refunded", refunded_at=utcnow()
        )
        _o4, [expired] = _create_order_with_ticket(db, user, order_status="expired", ticket_status="expired")
        _o5, [pending] = _create_order_with_ticket(db, user, order_status="pending", ticket_status="pending")

    # Paid: public, valid, QR code, download, 18+, read-only (no gate action button)
    r_paid = client.get(f"/t/{paid.token}")
    assert r_paid.status_code == 200
    assert "Ingresso Válido" in r_paid.text
    assert paid.short_code in r_paid.text
    assert f"/t/{paid.token}/qr.png" in r_paid.text
    assert "18+" in r_paid.text
    assert "Confirmar entrada" not in r_paid.text
    assert "Liberar entrada" not in r_paid.text
    assert "Titular" not in r_paid.text

    # Used: shows timestamp in UTC-3 and no QR code image
    r_used = client.get(f"/t/{used.token}")
    assert r_used.status_code == 200
    assert "Ingresso Utilizado" in r_used.text
    assert "19/12/2026 às 23:15" in r_used.text
    assert used.short_code in r_used.text
    assert "/qr.png" not in r_used.text

    # Refunded, expired, pending: invalid/cancelled, no QR code image
    for t in (refunded, expired, pending):
        r = client.get(f"/t/{t.token}")
        assert r.status_code == 200
        assert "Inválido" in r.text or "Cancelado" in r.text
        assert t.short_code in r.text
        assert "/qr.png" not in r.text

    # Short code and malformed/missing/oversized tokens return friendly 404 HTML
    for bad in (paid.short_code, "SK-ZZZZ-9999", "curto", "z" * 150, "t" * 35):
        r_bad = client.get(f"/t/{bad}")
        assert r_bad.status_code == 404
        assert "text/html" in r_bad.headers.get("content-type", "")
        assert "Link inválido" in r_bad.text


def test_my_tickets_requires_login_and_empty_state(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    anon = client.get("/meus-ingressos", follow_redirects=False)
    assert anon.status_code == 303
    assert "/entrar?next=%2Fmeus-ingressos" in anon.headers["location"]

    with db_session_factory() as db:
        user = _create_user(db, email="sem@exemplo.com")

    _login(client, user.email)
    resp = client.get("/meus-ingressos")
    assert resp.status_code == 200
    assert "Você ainda não tem ingresso" in resp.text
    assert "Comprar ingresso" in resp.text
    assert "Próxima Festa" in resp.text
    assert "0 ATIVOS" in resp.text


def test_my_tickets_unified_carousel_history_and_user_isolation(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    used_utc = datetime(2026, 12, 20, 1, 30, 0, tzinfo=timezone.utc)  # 19/12/2026 às 22:30 in UTC-3
    with db_session_factory() as db:
        alice = _create_user(db, email="alice@exemplo.com", cpf="52998224725", name="Alice Silva")
        bob = _create_user(db, email="bob@exemplo.com", cpf="11144477735", name="Bob Costa")

        _a_paid, alice_active = _create_order_with_ticket(
            db, alice, order_status="paid", ticket_status="paid", quantity=3
        )
        _a_used, [alice_used] = _create_order_with_ticket(
            db, alice, order_status="paid", ticket_status="used", used_at=used_utc
        )
        _a_ref, [alice_refunded] = _create_order_with_ticket(
            db, alice, order_status="paid", ticket_status="refunded", refunded_at=utcnow()
        )
        a_pending, _a_pending_t = _create_order_with_ticket(
            db, alice, order_status="pending", ticket_status="pending", quantity=1
        )
        _b_paid, [bob_ticket] = _create_order_with_ticket(
            db, bob, order_status="paid", ticket_status="paid", quantity=1
        )

    _login(client, alice.email)
    resp = client.get("/meus-ingressos")
    assert resp.status_code == 200
    html = resp.text

    # Carousel with 3 active tickets, zero "Titular"
    assert "Ingresso 1 de 3" in html
    assert "Enviar ingresso" in html
    assert "Copiar link" in html
    assert "Titular" not in html
    for t in alice_active:
        assert t.short_code in html
        assert f"/t/{t.token}/qr.png" in html

    # Pending order
    assert f"Pedido #{a_pending.id}" in html
    assert f"/pagamento/{a_pending.id}" in html

    # Unified history: used (with BRT timestamp) and refunded
    assert alice_used.short_code in html
    assert "19/12/2026 às 22:30" in html
    assert alice_refunded.short_code in html
    assert "Reembolsado em " in html
    assert "QR Code desativado" in html

    # Strict isolation: Bob's ticket never appears for Alice
    assert bob_ticket.short_code not in html
    assert bob_ticket.token not in html
