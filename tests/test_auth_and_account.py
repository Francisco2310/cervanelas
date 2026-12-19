"""Integration tests for registration, login, logout, CSRF, rate limit, and /conta."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models import Order, Ticket, User
from app.services.security import safe_next_url, verify_password
from tests.conftest import extract_csrf


def _register_user(
    client: TestClient,
    *,
    name: str = "Lucas Ferreira",
    email: str = "lucas@exemplo.com",
    cpf: str = "529.982.247-25",
    birth_date: str = "2000-05-10",
    password: str = "SenhaForte123",
    password_confirm: str = "SenhaForte123",
    accept_terms: bool = True,
    next_url: str = "",
):
    get_res = client.get("/criar-conta")
    assert get_res.status_code == 200
    csrf = extract_csrf(get_res.text)
    payload = {
        "name": name,
        "email": email,
        "cpf": cpf,
        "birth_date": birth_date,
        "password": password,
        "password_confirm": password_confirm,
        "csrf_token": csrf,
        "next": next_url,
    }
    if accept_terms:
        payload["accept_terms"] = "1"
    return client.post("/criar-conta", data=payload, follow_redirects=False)


def test_safe_next_url_rejects_external_targets() -> None:
    assert safe_next_url("/checkout?qty=2") == "/checkout?qty=2"
    assert safe_next_url("https://evil.example/phish") == "/conta"
    assert safe_next_url("//evil.example/phish") == "/conta"
    assert safe_next_url("javascript:alert(1)") == "/conta"
    assert safe_next_url("/\\evil") == "/conta"


def test_register_success_stores_argon2_clean_cpf_and_terms(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    res = _register_user(client, next_url="/termos")
    assert res.status_code == 303
    assert res.headers["location"] == "/termos"

    with db_session_factory() as db:
        user = db.scalar(select(User).where(User.email == "lucas@exemplo.com"))
        assert user is not None
        assert user.cpf == "52998224725"
        assert user.password_hash.startswith("$argon2id$")
        assert verify_password(user.password_hash, "SenhaForte123")
        assert user.terms_version == "1.0"
        assert user.terms_accepted_at is not None


def test_register_rejects_external_next_url(client: TestClient) -> None:
    res = _register_user(client, next_url="https://malicioso.example/")
    assert res.status_code == 303
    assert res.headers["location"] == "/conta"


def test_register_validation_errors(client: TestClient) -> None:
    # Under 18
    today_year = date.today().year
    r_minor = _register_user(client, birth_date=f"{today_year - 16}-01-01")
    assert r_minor.status_code == 400
    assert "maiores de 18" in r_minor.text

    # Invalid CPF
    r_cpf = _register_user(client, cpf="111.111.111-11")
    assert r_cpf.status_code == 400
    assert "CPF inválido" in r_cpf.text

    # Short password
    r_short = _register_user(client, password="123", password_confirm="123")
    assert r_short.status_code == 400
    assert "8 caracteres" in r_short.text

    # Mismatched passwords
    r_diff = _register_user(client, password="SenhaForte123", password_confirm="OutraSenha123")
    assert r_diff.status_code == 400
    assert "não conferem" in r_diff.text

    # Terms not accepted
    r_terms = _register_user(client, accept_terms=False)
    assert r_terms.status_code == 400
    assert "Termos de Uso" in r_terms.text


def test_register_duplicate_email_and_cpf(client: TestClient) -> None:
    r1 = _register_user(client)
    assert r1.status_code == 303

    # Log out before trying to register again
    acc = client.get("/conta")
    csrf = extract_csrf(acc.text)
    client.post("/sair", data={"csrf_token": csrf}, follow_redirects=False)

    r_dup_email = _register_user(client, cpf="168.995.350-09")
    assert r_dup_email.status_code == 400
    assert "e-mail já está cadastrado" in r_dup_email.text.lower()

    r_dup_cpf = _register_user(client, email="outro@exemplo.com", cpf="52998224725")
    assert r_dup_cpf.status_code == 400
    assert "cpf já está cadastrado" in r_dup_cpf.text.lower()


def test_login_logout_and_csrf_protection(client: TestClient) -> None:
    _register_user(client)
    # Logout
    acc = client.get("/conta")
    assert acc.status_code == 200
    csrf = extract_csrf(acc.text)
    out = client.post("/sair", data={"csrf_token": csrf}, follow_redirects=False)
    assert out.status_code == 303
    assert out.headers["location"] == "/entrar"

    # Unauthenticated /conta redirects to login
    unauth = client.get("/conta", follow_redirects=False)
    assert unauth.status_code == 303
    assert "/entrar?next=%2Fconta" in unauth.headers["location"]

    # CSRF failure returns 403
    bad_csrf = client.post(
        "/entrar",
        data={"email": "lucas@exemplo.com", "password": "SenhaForte123", "csrf_token": "wrong"},
    )
    assert bad_csrf.status_code == 403

    # Wrong password returns 401
    login_page = client.get("/entrar")
    login_csrf = extract_csrf(login_page.text)
    bad_pw = client.post(
        "/entrar",
        data={"email": "lucas@exemplo.com", "password": "errada", "csrf_token": login_csrf},
    )
    assert bad_pw.status_code == 401
    assert "E-mail ou senha incorretos." in bad_pw.text

    # Correct login redirects to /conta
    ok = client.post(
        "/entrar",
        data={
            "email": "LUCAS@EXEMPLO.COM",
            "password": "SenhaForte123",
            "csrf_token": login_csrf,
        },
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == "/conta"


def test_login_rate_limit_429(client: TestClient) -> None:
    _register_user(client)
    acc = client.get("/conta")
    client.post("/sair", data={"csrf_token": extract_csrf(acc.text)}, follow_redirects=False)

    login_csrf = extract_csrf(client.get("/entrar").text)
    for _ in range(5):
        r = client.post(
            "/entrar",
            data={"email": "lucas@exemplo.com", "password": "wrong", "csrf_token": login_csrf},
        )
        assert r.status_code == 401

    limited = client.post(
        "/entrar",
        data={"email": "lucas@exemplo.com", "password": "SenhaForte123", "csrf_token": login_csrf},
    )
    assert limited.status_code == 429
    assert "Aguarde 5 minutos" in limited.text


def test_account_and_home_show_active_ticket_counts(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    _register_user(client)
    acc_zero = client.get("/conta")
    assert acc_zero.status_code == 200
    assert "***.982.247-**" in acc_zero.text
    assert "10/05/2000" in acc_zero.text
    assert "Nenhum ativo" in acc_zero.text

    home_zero = client.get("/")
    assert home_zero.status_code == 200
    assert "Você ainda não tem ingressos ativos" in home_zero.text

    with db_session_factory() as db:
        user = db.scalar(select(User).where(User.email == "lucas@exemplo.com"))
        assert user is not None
        order = Order(user_id=user.id, quantity=3, total_amount=Decimal("255.00"), status="paid")
        db.add(order)
        db.flush()
        db.add_all(
            [
                Ticket(order_id=order.id, token="tok-active-1", short_code="SK-AAAA-1111", status="paid"),
                Ticket(order_id=order.id, token="tok-active-2", short_code="SK-BBBB-2222", status="paid"),
                Ticket(order_id=order.id, token="tok-used-3", short_code="SK-CCCC-3333", status="used"),
            ]
        )
        db.commit()

    acc_two = client.get("/conta")
    assert acc_two.status_code == 200
    assert "2 ativos" in acc_two.text
    assert "2 ingressos ativos" in acc_two.text

    home_two = client.get("/")
    assert home_two.status_code == 200
    assert "Você tem 2 ingressos ativos" in home_two.text
