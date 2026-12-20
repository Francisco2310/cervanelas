"""Tests for the Admin panel (RF38-RF45), live config, PIN rotation, exports, and uploads."""

from __future__ import annotations

import io
from datetime import date, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models import EventConfig, Order, Payment, Refund, Ticket, User, Validation, utcnow
from app.services.security import hash_password
from tests.conftest import extract_csrf


def _seed_sample_user_and_paid_order(
    db_session_factory: sessionmaker[Session],
    *,
    name: str = "Maria Oliveira",
    email: str = "maria@exemplo.com",
    cpf: str = "52998224725",
    quantity: int = 2,
    unit_price: Decimal = Decimal("85.00"),
) -> tuple[int, int, list[int]]:
    with db_session_factory() as db:
        user = User(
            name=name,
            email=email,
            cpf=cpf,
            birth_date=date(1998, 5, 10),
            password_hash=hash_password("senha1234"),
            terms_version="1.0",
            terms_accepted_at=utcnow(),
        )
        db.add(user)
        db.flush()

        total = unit_price * quantity
        order = Order(
            user_id=user.id,
            quantity=quantity,
            total_amount=total,
            status="paid",
        )
        db.add(order)
        db.flush()

        payment = Payment(
            order_id=order.id,
            mp_payment_id=f"fake-pay-{order.id}",
            status="paid",
            amount=total,
        )
        db.add(payment)

        ticket_ids: list[int] = []
        for idx in range(quantity):
            t = Ticket(
                order_id=order.id,
                token=f"tok_{order.id}_{idx}_" + "a" * 32,
                short_code=f"SK-AB{order.id}C-{idx}234",
                status="paid",
            )
            db.add(t)
            db.flush()
            ticket_ids.append(t.id)

        db.commit()
        return user.id, order.id, ticket_ids


def _login_admin(client: TestClient, username: str = "admin", password: str = "admin123456") -> str:
    resp = client.get("/admin/entrar")
    assert resp.status_code == 200
    csrf = extract_csrf(resp.text)
    post = client.post(
        "/admin/entrar",
        data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert post.status_code == 303
    assert post.headers["location"] == "/admin"
    return csrf


def _make_png_bytes(color: tuple[int, int, int] = (127, 14, 29)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (64, 64), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_admin_auth_redirect_rate_limit_csrf_and_password_invalidation(
    client: TestClient,
) -> None:
    # Unauthenticated HTML redirects to login; JSON metrics returns 401.
    r_html = client.get("/admin", follow_redirects=False)
    assert r_html.status_code == 303
    assert r_html.headers["location"] == "/admin/entrar"

    r_json = client.get("/admin/metricas")
    assert r_json.status_code == 401

    # CSRF check
    login_page = client.get("/admin/entrar")
    csrf = extract_csrf(login_page.text)
    bad_csrf = client.post(
        "/admin/entrar",
        data={"username": "admin", "password": "admin123456", "csrf_token": "invalid"},
    )
    assert bad_csrf.status_code == 403

    # 5 failed logins -> 429 on 6th attempt
    for _ in range(5):
        fail = client.post(
            "/admin/entrar",
            data={"username": "admin", "password": "wrong", "csrf_token": csrf},
        )
        assert fail.status_code == 401

    limited = client.post(
        "/admin/entrar",
        data={"username": "admin", "password": "admin123456", "csrf_token": csrf},
    )
    assert limited.status_code == 429


def test_admin_password_change_invalidates_old_cookie(client: TestClient) -> None:
    _login_admin(client)
    old_cookie = client.cookies.get("sk_admin")
    assert old_cookie

    pw_page = client.get("/admin/senha")
    assert pw_page.status_code == 200
    csrf = extract_csrf(pw_page.text)

    change = client.post(
        "/admin/senha",
        data={
            "current_password": "admin123456",
            "new_password": "NovaSenhaForte!99",
            "confirm_password": "NovaSenhaForte!99",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert change.status_code == 303

    # Replaying old cookie must fail.
    client.cookies.set("sk_admin", old_cookie)
    assert client.get("/admin/metricas").status_code == 401

    # New password works.
    client.cookies.clear()
    _login_admin(client, password="NovaSenhaForte!99")
    assert client.get("/admin/metricas").status_code == 200


def test_admin_dashboard_metrics_and_ticket_search(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    _, order_id, ticket_ids = _seed_sample_user_and_paid_order(
        db_session_factory,
        name="Lucas Pereira",
        email="lucas@teste.com",
        cpf="52998224725",
        quantity=2,
    )
    with db_session_factory() as db:
        t_used = db.get(Ticket, ticket_ids[0])
        assert t_used is not None
        t_used.status = "used"
        t_used.used_at = utcnow()
        db.add(Validation(ticket_id=t_used.id, token_or_code=t_used.short_code, result="ok", device="pytest-agent"))
        db.add(
            Refund(
                ticket_id=ticket_ids[1],
                mp_refund_id="rf-1",
                amount=Decimal("25.00"),
                source="admin",
                status="approved",
            )
        )
        db.commit()

    _login_admin(client)
    dash = client.get("/admin")
    assert dash.status_code == 200
    assert "Lucas Pereira" in dash.text

    metrics = client.get("/admin/metricas").json()
    assert metrics["sold_tickets_count"] == 2
    assert metrics["active_paid_tickets_count"] == 1
    assert metrics["used_tickets_count"] == 1
    assert metrics["gross_paid_amount"] == "170.00"
    assert metrics["refunded_amount"] == "25.00"
    assert metrics["net_revenue_amount"] == "145.00"
    assert metrics["validations_ok"] == 1

    # Search by name, email, formatted/raw CPF, short code, and order ID.
    for query in ("Lucas", "lucas@teste.com", "529.982.247-25", "52998224725", f"#{order_id}"):
        r = client.get(f"/admin/ingressos?q={query}")
        assert r.status_code == 200
        assert "Lucas Pereira" in r.text

    r_used = client.get("/admin/ingressos?status=used")
    assert r_used.status_code == 200
    assert "Utilizado" in r_used.text


def test_admin_manual_refund_bypasses_deadline_and_blocks_used(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    _, order_id, ticket_ids = _seed_sample_user_and_paid_order(db_session_factory, quantity=2)
    with db_session_factory() as db:
        cfg = db.get(EventConfig, 1)
        assert cfg is not None
        # Force deadline into the past so client refund would be blocked.
        cfg.cancellation_deadline = (date.today() - timedelta(days=2)).isoformat()
        t_used = db.get(Ticket, ticket_ids[1])
        assert t_used is not None
        t_used.status = "used"
        t_used.used_at = utcnow()
        t_paid_token = db.get(Ticket, ticket_ids[0]).token  # type: ignore[union-attr]
        db.commit()

    _login_admin(client)
    detail = client.get(f"/admin/pedidos/{order_id}")
    assert detail.status_code == 200
    csrf = extract_csrf(detail.text)

    # Without confirm_manual=1, ticket stays paid.
    no_confirm = client.post(
        f"/admin/ingressos/{ticket_ids[0]}/reembolsar",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert no_confirm.status_code == 303
    assert "confirm" in no_confirm.headers["location"].lower()

    # With confirm_manual=1, refunds even past deadline.
    ok_resp = client.post(
        f"/admin/ingressos/{ticket_ids[0]}/reembolsar",
        data={"confirm_manual": "1", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert ok_resp.status_code == 303
    assert "ok=" in ok_resp.headers["location"]

    with db_session_factory() as db:
        t0 = db.get(Ticket, ticket_ids[0])
        assert t0 is not None and t0.status == "refunded"
        ref = db.scalar(select(Refund).where(Refund.ticket_id == ticket_ids[0]))
        assert ref is not None and ref.source == "admin" and ref.status == "approved"

    # QR endpoint is invalidated immediately.
    qr_resp = client.get(f"/t/{t_paid_token}/qr.png")
    assert qr_resp.status_code == 404

    # Used ticket cannot be refunded manually.
    used_resp = client.post(
        f"/admin/ingressos/{ticket_ids[1]}/reembolsar",
        data={"confirm_manual": "1", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert used_resp.status_code == 303
    assert "error=" in used_resp.headers["location"]


def test_admin_export_csv_and_pdf_with_accents_and_emoji(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    _, _, ticket_ids = _seed_sample_user_and_paid_order(
        db_session_factory,
        name="João Conceição 🎉",
        quantity=2,
    )
    with db_session_factory() as db:
        t_refunded = db.get(Ticket, ticket_ids[1])
        assert t_refunded is not None
        t_refunded.status = "refunded"
        t_paid = db.get(Ticket, ticket_ids[0])
        assert t_paid is not None
        paid_code = t_paid.short_code
        refunded_code = t_refunded.short_code
        db.commit()

    _login_admin(client)

    csv_resp = client.get("/admin/exportar/validos.csv")
    assert csv_resp.status_code == 200
    assert csv_resp.content.startswith(b"\xef\xbb\xbf")
    csv_text = csv_resp.content.decode("utf-8-sig")
    assert paid_code in csv_text
    assert refunded_code not in csv_text
    assert "João Conceição" in csv_text

    pdf_resp = client.get("/admin/exportar/validos.pdf")
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"] == "application/pdf"
    assert pdf_resp.content.startswith(b"%PDF-1.")
    assert len(pdf_resp.content) > 1024


def test_admin_live_config_and_pin_rotation_disconnects_staff(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    # Staff logs in with initial PIN (123456).
    pin_page = client.get("/equipe")
    pin_csrf = extract_csrf(pin_page.text)
    staff_login = client.post(
        "/equipe",
        data={"pin": "123456", "csrf_token": pin_csrf},
        follow_redirects=False,
    )
    assert staff_login.status_code == 303
    assert client.get("/equipe/leitor").status_code == 200

    # Admin updates event config and rotates PIN.
    _login_admin(client)
    cfg_page = client.get("/admin/configuracoes")
    csrf = extract_csrf(cfg_page.text)

    save_cfg = client.post(
        "/admin/configuracoes",
        data={
            "event_name": "Cervanelas",
            "republic_name": "República Só Kanelas",
            "event_date": "15/05/2027",
            "start_time": "22:00",
            "venue": "Chácara Imperial",
            "address": "Estrada Velha, 100",
            "map_url": "https://maps.example.com",
            "price_amount": "120,00",
            "price_label": "2º Lote",
            "pix_expiration_minutes": "20",
            "sales_end": "14/05/2027 23:59",
            "cancellation_deadline": "10/05/2027",
            "refund_days": "7",
            "refund_eta": "até 5 dias úteis",
            "support_contact": "suporte@kanelas.com",
            "instagram": "@sokanelas",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert save_cfg.status_code == 303

    home = client.get("/")
    assert "15/05/2027" in home.text
    assert "Chácara Imperial" in home.text
    assert "R$ 120,00" in home.text

    rotate_pin = client.post(
        "/admin/configuracoes/pin",
        data={"new_pin": "654321", "confirm_pin": "654321", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert rotate_pin.status_code == 303

    # Old staff session cookie is immediately invalidated.
    leitor_after = client.get("/equipe/leitor", follow_redirects=False)
    assert leitor_after.status_code == 303
    assert leitor_after.headers["location"] == "/equipe"


def test_admin_content_lineup_photo_upload_and_validations_log(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    _, _, ticket_ids = _seed_sample_user_and_paid_order(db_session_factory, quantity=1)
    with db_session_factory() as db:
        db.add(Validation(ticket_id=ticket_ids[0], token_or_code="SK-TEST-0001", result="ok", device="gate-1"))
        db.add(Validation(ticket_id=ticket_ids[0], token_or_code="SK-TEST-0001", result="used", device="gate-1"))
        db.add(Validation(ticket_id=None, token_or_code="SK-BAD0-9999", result="invalid", device="gate-2"))
        db.commit()

    _login_admin(client)
    content_page = client.get("/admin/conteudo")
    assert content_page.status_code == 200
    csrf = extract_csrf(content_page.text)

    # Update home texts.
    r_txt = client.post(
        "/admin/conteudo/textos",
        data={
            "eyebrow": "Edição Especial 2027",
            "cta_label": "Garantir ingresso agora",
            "subheadline": "A maior festa universitária do ano.",
            "ticket_card_description": "Entrada única com QR code.",
            "ticket_fee_badge": "Sem taxa",
            "sales_closed_title": "Esgotado",
            "support_contact": "contato@kanelas.com",
            "instagram": "@kanelasoficial",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert r_txt.status_code == 303
    assert "Edição Especial 2027" in client.get("/").text

    # Add and verify lineup item.
    r_add = client.post(
        "/admin/conteudo/lineup/adicionar",
        data={
            "name": "DJ Kanelas",
            "time": "23:30",
            "genre": "Eletrônica",
            "description": "Set especial",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert r_add.status_code == 303
    assert "DJ Kanelas" in client.get("/lineup").text

    # Upload valid PNG photo and serve it from /uploads/{filename}.
    png_bytes = _make_png_bytes()
    r_up = client.post(
        "/admin/conteudo/fotos",
        data={"slot": "hero", "csrf_token": csrf},
        files={"photo": ("hero.png", png_bytes, "image/png")},
        follow_redirects=False,
    )
    assert r_up.status_code == 303
    home_html = client.get("/").text
    assert "/uploads/hero_" in home_html
    start = home_html.index("/uploads/hero_")
    end = home_html.index('"', start)
    uploaded_url = home_html[start:end]
    served = client.get(uploaded_url)
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/png"

    # Reject SVG/HTML masquerading as upload.
    r_svg = client.post(
        "/admin/conteudo/fotos",
        data={"slot": "hero", "csrf_token": csrf},
        files={"photo": ("evil.svg", b"<svg onload=alert(1)></svg>", "image/svg+xml")},
        follow_redirects=False,
    )
    assert r_svg.status_code == 303
    assert "error=" in r_svg.headers["location"]

    # Restore placeholder.
    r_reset = client.post(
        "/admin/conteudo/fotos",
        data={"slot": "hero", "reset": "1", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_reset.status_code == 303
    assert "{{foto_hero}}" in client.get("/").text

    # Validations log filters.
    r_log = client.get("/admin/entradas?result=invalid")
    assert r_log.status_code == 200
    assert "gate-2" in r_log.text
