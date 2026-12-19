"""Tests for HTML vs JSON error pages, SQL integer bounds, quantity limits, and auth bounds."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models import Order, Payment
from app.services.payments import FakePixProvider, get_payment_provider, reset_fake_provider
from tests.conftest import extract_csrf


def _register_user(
    client: TestClient,
    *,
    name: str = "Beatriz Costa",
    email: str = "bia@exemplo.com",
    cpf: str = "529.982.247-25",
    birth_date: str = "1999-08-20",
    password: str = "SenhaForte123",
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
        },
        follow_redirects=False,
    )


def _create_order(client: TestClient, qty: int = 1) -> int:
    page = client.get(f"/comprar?quantidade={qty}")
    assert page.status_code == 200
    csrf = extract_csrf(page.text)
    res = client.post(
        "/comprar",
        data={"quantidade": str(qty), "csrf_token": csrf},
        follow_redirects=False,
    )
    assert res.status_code == 303
    return int(res.headers["location"].rsplit("/", 1)[-1])


@pytest.mark.parametrize(
    "path",
    [
        "/pagamento/0",
        "/pagamento/-5",
        "/pagamento/999999",
        "/pagamento/99999999999999999999",
        "/pagamento/abc",
        "/pagamento/0/confirmado",
        "/pagamento/abc/expirado",
        "/rota-que-nao-existe",
    ],
)
def test_html_404_error_pages_never_return_raw_json(client: TestClient, path: str) -> None:
    _register_user(client)
    res = client.get(path, headers={"Accept": "text/html"})
    assert res.status_code == 404
    assert "text/html" in res.headers.get("content-type", "")
    assert "ERRO 404" in res.text
    assert "Voltar para o início" in res.text
    assert "Meus ingressos" in res.text
    assert '{"detail"' not in res.text


@pytest.mark.parametrize(
    "path",
    [
        "/pagamento/0/status",
        "/pagamento/99999999999999999999/status",
    ],
)
def test_status_endpoint_still_returns_json_404(client: TestClient, path: str) -> None:
    _register_user(client)
    res = client.get(path, headers={"Accept": "application/json"})
    assert res.status_code == 404
    assert "application/json" in res.headers.get("content-type", "")
    assert res.json()["detail"] == "Pedido não encontrado."


@pytest.mark.parametrize("path", ["/sair", "/pedidos/1/novo-pix"])
def test_html_405_method_not_allowed_page(client: TestClient, path: str) -> None:
    res = client.get(path, headers={"Accept": "text/html"})
    assert res.status_code == 405
    assert "text/html" in res.headers.get("content-type", "")
    assert "ERRO 405" in res.text
    assert "Ação inválida por este endereço" in res.text


def test_comprar_extreme_and_invalid_quantities(client: TestClient) -> None:
    _register_user(client)

    for raw_qty in ("0", "-10", "abc"):
        r = client.get(f"/comprar?quantidade={raw_qty}")
        assert r.status_code == 200
        assert 'value="1"' in r.text

    r_high = client.get("/comprar?quantidade=99999999")
    assert r_high.status_code == 200
    assert 'value="100"' in r_high.text
    assert "máximo 100 ingressos" in r_high.text

    csrf = extract_csrf(r_high.text)
    for bad_qty, expected_val in (
        ("0", 'value="1"'),
        ("-3", 'value="1"'),
        ("abc", 'value="1"'),
        ("101", 'value="100"'),
        ("99999999", 'value="100"'),
    ):
        post_res = client.post(
            "/comprar",
            data={"quantidade": bad_qty, "csrf_token": csrf},
        )
        assert post_res.status_code == 400
        assert expected_val in post_res.text


def test_novo_pix_does_not_duplicate_pending_or_paid_order(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
) -> None:
    reset_fake_provider()
    _register_user(client)
    order_id = _create_order(client, qty=2)
    csrf = extract_csrf(client.get("/conta").text)

    # Pending order -> redirects back to /pagamento/{id} without creating a new order.
    r_pending = client.post(
        f"/pedidos/{order_id}/novo-pix",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_pending.status_code == 303
    assert r_pending.headers["location"] == f"/pagamento/{order_id}"

    # Mark approved in provider -> novo-pix redirects to /confirmado without creating a new order.
    with db_session_factory() as db:
        payment = db.scalar(select(Payment).where(Payment.order_id == order_id))
        assert payment is not None and payment.mp_payment_id is not None
        mp_id = payment.mp_payment_id
    provider = get_payment_provider()
    assert isinstance(provider, FakePixProvider)
    provider.set_simulated_status(mp_id, "approved")

    r_paid = client.post(
        f"/pedidos/{order_id}/novo-pix",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_paid.status_code == 303
    assert r_paid.headers["location"] == f"/pagamento/{order_id}/confirmado"

    with db_session_factory() as db:
        count = db.scalar(select(func.count(Order.id)))
        assert count == 1


def test_auth_rejects_oversized_and_null_byte_inputs(client: TestClient) -> None:
    reg_csrf = extract_csrf(client.get("/criar-conta").text)

    # Name > 160 chars
    r_name = client.post(
        "/criar-conta",
        data={
            "name": "A" * 161,
            "email": "ok@exemplo.com",
            "cpf": "529.982.247-25",
            "birth_date": "1999-08-20",
            "password": "SenhaForte123",
            "password_confirm": "SenhaForte123",
            "accept_terms": "1",
            "csrf_token": reg_csrf,
        },
    )
    assert r_name.status_code == 400
    assert "entre 2 e 160 caracteres" in r_name.text

    # Password > 128 chars
    long_pw = "S" * 129
    r_pw = client.post(
        "/criar-conta",
        data={
            "name": "Maria Silva",
            "email": "ok2@exemplo.com",
            "cpf": "529.982.247-25",
            "birth_date": "1999-08-20",
            "password": long_pw,
            "password_confirm": long_pw,
            "accept_terms": "1",
            "csrf_token": reg_csrf,
        },
    )
    assert r_pw.status_code == 400
    assert "máximo 128 caracteres" in r_pw.text

    # Null byte in registration fields
    r_null = client.post(
        "/criar-conta",
        data={
            "name": "Maria\x00Silva",
            "email": "ok3\x00@exemplo.com",
            "cpf": "529.982.247-25\x00",
            "birth_date": "1999-08-20",
            "password": "SenhaForte123\x00",
            "password_confirm": "SenhaForte123\x00",
            "accept_terms": "1",
            "csrf_token": reg_csrf,
        },
    )
    assert r_null.status_code == 400

    # Login with oversized password and null bytes -> 401 friendly
    login_csrf = extract_csrf(client.get("/entrar").text)
    r_login_long = client.post(
        "/entrar",
        data={
            "email": "naoexiste@exemplo.com",
            "password": "X" * 200,
            "csrf_token": login_csrf,
        },
    )
    assert r_login_long.status_code == 401
    assert "E-mail ou senha incorretos." in r_login_long.text

    r_login_null = client.post(
        "/entrar",
        data={
            "email": "nao\x00@exemplo.com",
            "password": "SenhaForte123\x00",
            "csrf_token": login_csrf,
        },
    )
    assert r_login_null.status_code == 401
    assert "E-mail ou senha incorretos." in r_login_null.text
