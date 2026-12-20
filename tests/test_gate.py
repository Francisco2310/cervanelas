"""Tests for staff gate session, rate limiting, short-code lookup, and atomic check-in (RF22-RF29)."""

from __future__ import annotations

import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models import EventConfig, Order, Ticket, User, Validation
from app.services.gate import (
    confirm_ticket_entry,
    extract_token_from_qr_payload,
    normalize_short_code_input,
)
from app.services.orders import BRT_TZ
from app.services.security import hash_password
from tests.conftest import extract_csrf


def _create_ticket(
    db: Session,
    *,
    status: str = "paid",
    short_code: str | None = None,
    used_at: datetime | None = None,
    email_suffix: str | None = None,
) -> Ticket:
    suffix = email_suffix or secrets.token_hex(4)
    user = User(
        name="Comprador Teste",
        email=f"gate-{suffix}@example.com",
        cpf=f"{secrets.randbelow(900) + 100}.{secrets.randbelow(900) + 100}.{secrets.randbelow(900) + 100}-00",
        birth_date=date(1998, 5, 10),
        password_hash=hash_password("SenhaForte123"),
        terms_version="1.0",
    )
    db.add(user)
    db.flush()

    order = Order(
        user_id=user.id,
        quantity=1,
        total_amount=Decimal("85.00"),
        status="paid" if status in ("paid", "used", "refunded") else status,
    )
    db.add(order)
    db.flush()

    code = short_code or f"SK-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
    ticket = Ticket(
        order_id=order.id,
        token=secrets.token_urlsafe(32),
        short_code=code,
        status=status,
        used_at=used_at,
    )
    db.add(ticket)
    db.commit()
    db.refresh(ticket)
    return ticket


def _login_staff(client: TestClient, pin: str = "123456") -> None:
    get_res = client.get("/equipe", follow_redirects=False)
    assert get_res.status_code == 200
    csrf = extract_csrf(get_res.text)
    post_res = client.post(
        "/equipe",
        data={"pin": pin, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert post_res.status_code == 303
    assert post_res.headers["location"] == "/equipe/leitor"


def test_short_code_and_qr_payload_normalization() -> None:
    assert normalize_short_code_input("SK-ABCD-2345") == "SK-ABCD-2345"
    assert normalize_short_code_input("skabcd2345") == "SK-ABCD-2345"
    assert normalize_short_code_input("abcd-2345") == "SK-ABCD-2345"
    assert normalize_short_code_input("  ABCD 2345  ") == "SK-ABCD-2345"
    assert normalize_short_code_input("SHORT") is None
    assert normalize_short_code_input("SK-ABCD-2345\x00") is None

    tok = secrets.token_urlsafe(32)
    assert extract_token_from_qr_payload(f"https://example.com/t/{tok}") == tok
    assert extract_token_from_qr_payload(f"/t/{tok}?x=1") == tok
    assert extract_token_from_qr_payload(tok) == tok
    assert extract_token_from_qr_payload("SK-ABCD-2345") is None
    assert extract_token_from_qr_payload(f"https://example.com/t/{tok}\x00") is None


def test_gate_auth_redirect_wrong_pin_and_rate_limit(client: TestClient) -> None:
    res = client.get("/equipe/leitor", follow_redirects=False)
    assert res.status_code == 303
    assert res.headers["location"] == "/equipe"

    pin_page = client.get("/equipe")
    assert pin_page.status_code == 200
    csrf = extract_csrf(pin_page.text)

    # First 4 wrong attempts return 401; 5th locks with 429.
    for attempt in range(1, 5):
        bad = client.post("/equipe", data={"pin": "000000", "csrf_token": csrf})
        assert bad.status_code == 401, f"attempt {attempt} expected 401"
        assert "PIN incorreto" in bad.text

    locked = client.post("/equipe", data={"pin": "000000", "csrf_token": csrf})
    assert locked.status_code == 429
    assert "5 minutos" in locked.text

    # Even the correct PIN is rejected while rate-limited.
    still_locked = client.post("/equipe", data={"pin": "123456", "csrf_token": csrf})
    assert still_locked.status_code == 429


def test_gate_valid_pin_and_pin_version_invalidation(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as db:
        ticket = _create_ticket(db, status="paid")

    _login_staff(client, "123456")

    scanner = client.get("/equipe/leitor")
    assert scanner.status_code == 200
    assert "html5-qrcode.min.js" in scanner.text
    csrf = extract_csrf(scanner.text)

    # Bump pin_version as admin would when rotating the PIN.
    with db_session_factory() as db:
        cfg = db.get(EventConfig, 1)
        assert cfg is not None
        cfg.pin_version += 1
        db.commit()

    # Existing cookie must be invalidated immediately on both reader and confirm routes.
    scanner_after = client.get("/equipe/leitor", follow_redirects=False)
    assert scanner_after.status_code == 303
    assert scanner_after.headers["location"] == "/equipe"

    confirm_after = client.post(
        f"/equipe/confirmar/{ticket.token}",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert confirm_after.status_code == 303
    assert confirm_after.headers["location"] == "/equipe"


def test_ticket_page_public_vs_staff_and_cancel_link(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as db:
        ticket = _create_ticket(db, status="paid")

    # Without staff session: read-only public status page.
    pub = client.get(f"/t/{ticket.token}")
    assert pub.status_code == 200
    assert "Deseja utilizar o ingresso?" not in pub.text
    assert ticket.short_code in pub.text

    # With staff session: confirmation screen.
    _login_staff(client, "123456")
    staff_view = client.get(f"/t/{ticket.token}")
    assert staff_view.status_code == 200
    assert "Deseja utilizar o ingresso?" in staff_view.text
    assert 'href="/equipe/leitor"' in staff_view.text
    assert "18+" in staff_view.text
    assert "Comprador Teste" not in staff_view.text

    # ?publico=1 lets staff preview the public read-only view.
    preview = client.get(f"/t/{ticket.token}?publico=1")
    assert preview.status_code == 200
    assert "Deseja utilizar o ingresso?" not in preview.text


def test_manual_short_code_search_and_audit(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as db:
        ticket = _create_ticket(db, status="paid", short_code="SK-AB12-CD34")

    _login_staff(client, "123456")
    scanner = client.get("/equipe/leitor")
    csrf = extract_csrf(scanner.text)

    # Full format
    res_full = client.post(
        "/equipe/buscar",
        data={"code": "SK-AB12-CD34", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert res_full.status_code == 303
    assert res_full.headers["location"] == f"/t/{ticket.token}"

    # Lowercase without hyphens or SK prefix
    res_compact = client.post(
        "/equipe/buscar",
        data={"code": "ab12cd34", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert res_compact.status_code == 303
    assert res_compact.headers["location"] == f"/t/{ticket.token}"

    # Non-existent code shows invalid result and records validation audit row.
    res_missing = client.post(
        "/equipe/buscar",
        data={"code": "SK-ZZZZ-9999", "csrf_token": csrf},
    )
    assert res_missing.status_code == 404
    assert "Ingresso inválido" in res_missing.text
    assert 'href="/equipe/leitor"' in res_missing.text

    with db_session_factory() as db:
        rows = db.scalars(
            select(Validation).where(Validation.token_or_code == "SK-ZZZZ-9999")
        ).all()
        assert len(rows) == 1
        assert rows[0].result == "invalid"


def test_confirm_entry_outcomes_and_brt_timestamp(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as db:
        paid = _create_ticket(db, status="paid")
        pending = _create_ticket(db, status="pending")
        refunded = _create_ticket(db, status="refunded")
        expired = _create_ticket(db, status="expired")

    _login_staff(client, "123456")
    csrf = extract_csrf(client.get("/equipe/leitor").text)

    # 1) paid -> ok
    ok_res = client.post(f"/equipe/confirmar/{paid.token}", data={"csrf_token": csrf})
    assert ok_res.status_code == 200
    assert "Entrada liberada" in ok_res.text
    assert 'href="/equipe/leitor"' in ok_res.text

    with db_session_factory() as db:
        refreshed = db.get(Ticket, paid.id)
        assert refreshed is not None
        assert refreshed.status == "used"
        assert refreshed.used_at is not None
        used_brt = refreshed.used_at.replace(tzinfo=timezone.utc).astimezone(BRT_TZ)
        expected_ts = used_brt.strftime("%d/%m/%Y às %H:%M")

    # 2) second use -> used with BRT timestamp
    used_res = client.post(f"/equipe/confirmar/{paid.token}", data={"csrf_token": csrf})
    assert used_res.status_code == 200
    assert "Já utilizado" in used_res.text
    assert expected_ts in used_res.text

    # 3) pending / refunded / expired / missing -> invalid
    for invalid_ticket in (pending, refunded, expired):
        inv_res = client.post(
            f"/equipe/confirmar/{invalid_ticket.token}",
            data={"csrf_token": csrf},
        )
        assert inv_res.status_code == 200
        assert "Ingresso inválido" in inv_res.text

    missing_token = secrets.token_urlsafe(32)
    miss_res = client.post(f"/equipe/confirmar/{missing_token}", data={"csrf_token": csrf})
    assert miss_res.status_code == 404
    assert "Ingresso inválido" in miss_res.text


def test_concurrent_confirm_ticket_entry_only_one_wins(
    db_session_factory: sessionmaker[Session],
) -> None:
    """Real concurrency test: 5 threads hit confirm_ticket_entry simultaneously (RF26, RF29)."""
    with db_session_factory() as db:
        ticket = _create_ticket(db, status="paid")
        ticket_token = ticket.token
        ticket_id = ticket.id

    barrier = threading.Barrier(5)

    def _worker(idx: int) -> str:
        barrier.wait(timeout=10)
        with db_session_factory() as worker_db:
            outcome = confirm_ticket_entry(worker_db, ticket_token, device=f"thread-{idx}")
            return outcome.result

    with ThreadPoolExecutor(max_workers=5) as executor:
        results = list(executor.map(_worker, range(5)))

    assert results.count("ok") == 1
    assert results.count("used") == 4

    with db_session_factory() as db:
        rows = db.scalars(select(Validation).where(Validation.ticket_id == ticket_id)).all()
        audit_results = [r.result for r in rows]
        assert audit_results.count("ok") == 1
        assert audit_results.count("used") == 4


def test_gate_csrf_and_malformed_tokens_do_not_500(client: TestClient) -> None:
    # Missing CSRF on PIN submit -> 403 HTML
    bad_csrf = client.post("/equipe", data={"pin": "123456", "csrf_token": "wrong"})
    assert bad_csrf.status_code == 403
    assert "text/html" in bad_csrf.headers.get("content-type", "")

    _login_staff(client, "123456")
    csrf = extract_csrf(client.get("/equipe/leitor").text)

    # Missing CSRF on confirm -> 403 HTML
    bad_confirm_csrf = client.post(
        f"/equipe/confirmar/{secrets.token_urlsafe(32)}",
        data={"csrf_token": "wrong"},
    )
    assert bad_confirm_csrf.status_code == 403
    assert "text/html" in bad_confirm_csrf.headers.get("content-type", "")

    # Huge token and null byte must never cause HTTP 500
    huge_token = "a" * 500
    res_huge = client.post(f"/equipe/confirmar/{huge_token}", data={"csrf_token": csrf})
    assert res_huge.status_code == 404
    assert "Ingresso inválido" in res_huge.text

    res_null = client.post("/equipe/confirmar/abc%00def", data={"csrf_token": csrf})
    assert res_null.status_code in (400, 404)
    assert res_null.status_code != 500

    # Logout clears staff cookie
    logout_res = client.post("/equipe/sair", data={"csrf_token": csrf}, follow_redirects=False)
    assert logout_res.status_code == 303
    assert logout_res.headers["location"] == "/equipe"
    assert client.get("/equipe/leitor", follow_redirects=False).status_code == 303


def test_gate_header_and_pin_navigate_to_home(client: TestClient) -> None:
    pin_page = client.get("/equipe", follow_redirects=False)
    assert pin_page.status_code == 200
    assert 'href="/"' in pin_page.text
    assert 'aria-label="Ir para a página inicial"' in pin_page.text
    assert "Voltar para a página inicial" in pin_page.text

    _login_staff(client, "123456")
    scanner_page = client.get("/equipe/leitor", follow_redirects=False)
    assert scanner_page.status_code == 200
    assert 'href="/"' in scanner_page.text
    assert 'aria-label="Ir para a página inicial"' in scanner_page.text

    home_res = client.get("/", follow_redirects=False)
    assert home_res.status_code == 200
