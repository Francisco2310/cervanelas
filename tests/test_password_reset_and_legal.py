"""Tests for password reset flow, ConsoleEmailSender safety, and legal pages."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models import PasswordResetToken, User, utcnow
from app.services.email import ConsoleEmailSender
from tests.conftest import extract_csrf

RESET_LINK_RE = re.compile(r"/redefinir-senha/([A-Za-z0-9_\-]+)")


def _create_user_and_logout(client: TestClient) -> None:
    csrf = extract_csrf(client.get("/criar-conta").text)
    r = client.post(
        "/criar-conta",
        data={
            "name": "Marina Silva",
            "email": "marina@exemplo.com",
            "cpf": "529.982.247-25",
            "birth_date": "1998-03-15",
            "password": "OldPassword123",
            "password_confirm": "OldPassword123",
            "accept_terms": "1",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    acc_csrf = extract_csrf(client.get("/conta").text)
    client.post("/sair", data={"csrf_token": acc_csrf}, follow_redirects=False)


def test_console_email_sender_blocked_in_prod() -> None:
    with pytest.raises(RuntimeError, match="produção"):
        ConsoleEmailSender(app_env="prod")


def test_password_reset_full_flow_and_single_use(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _create_user_and_logout(client)
    sender = ConsoleEmailSender(app_env="test")
    monkeypatch.setattr("app.routers.auth.get_email_sender", lambda _settings: sender)

    # Request reset
    forgot_csrf = extract_csrf(client.get("/recuperar-senha").text)
    r = client.post(
        "/recuperar-senha",
        data={"email": "marina@exemplo.com", "csrf_token": forgot_csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/verifique-email"

    # Extract token from captured email
    assert len(sender.sent_messages) == 1
    msg = sender.sent_messages[0]
    assert msg.to == "marina@exemplo.com"
    match = RESET_LINK_RE.search(msg.text_body)
    assert match is not None
    token = match.group(1)

    # Nonexistent email still redirects to /verifique-email (no account enumeration)
    r_unknown = client.post(
        "/recuperar-senha",
        data={"email": "naoexiste@exemplo.com", "csrf_token": forgot_csrf},
        follow_redirects=False,
    )
    assert r_unknown.status_code == 303
    assert r_unknown.headers["location"] == "/verifique-email"
    assert len(sender.sent_messages) == 1

    # Open reset page and set new password
    reset_page = client.get(f"/redefinir-senha/{token}")
    assert reset_page.status_code == 200
    reset_csrf = extract_csrf(reset_page.text)

    done = client.post(
        f"/redefinir-senha/{token}",
        data={
            "password": "NewPassword456",
            "password_confirm": "NewPassword456",
            "csrf_token": reset_csrf,
        },
        follow_redirects=False,
    )
    assert done.status_code == 303
    assert done.headers["location"] == "/senha-alterada"

    # Token cannot be reused
    reused = client.get(f"/redefinir-senha/{token}")
    assert reused.status_code == 400
    assert "inválido ou expirado" in reused.text.lower()

    # Old password fails, new password works
    login_csrf = extract_csrf(client.get("/entrar").text)
    fail_old = client.post(
        "/entrar",
        data={"email": "marina@exemplo.com", "password": "OldPassword123", "csrf_token": login_csrf},
    )
    assert fail_old.status_code == 401

    ok_new = client.post(
        "/entrar",
        data={"email": "marina@exemplo.com", "password": "NewPassword456", "csrf_token": login_csrf},
        follow_redirects=False,
    )
    assert ok_new.status_code == 303
    assert ok_new.headers["location"] == "/conta"


def test_password_reset_expired_and_invalid_tokens(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _create_user_and_logout(client)
    sender = ConsoleEmailSender(app_env="test")
    monkeypatch.setattr("app.routers.auth.get_email_sender", lambda _settings: sender)

    # Nonexistent token -> 400
    assert client.get("/redefinir-senha/token-inexistente-qualquer-123456").status_code == 400

    # Generate valid token then force expiry in DB
    forgot_csrf = extract_csrf(client.get("/recuperar-senha").text)
    client.post(
        "/recuperar-senha",
        data={"email": "marina@exemplo.com", "csrf_token": forgot_csrf},
        follow_redirects=False,
    )
    token = RESET_LINK_RE.search(sender.sent_messages[0].text_body).group(1)  # type: ignore[union-attr]

    with db_session_factory() as db:
        row = db.scalar(select(PasswordResetToken))
        assert row is not None
        row.expires_at = utcnow() - timedelta(minutes=5)
        db.commit()

    expired = client.get(f"/redefinir-senha/{token}")
    assert expired.status_code == 400
    assert "inválido ou expirado" in expired.text.lower()


def test_password_reset_rate_limit_429(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sender = ConsoleEmailSender(app_env="test")
    monkeypatch.setattr("app.routers.auth.get_email_sender", lambda _settings: sender)

    csrf = extract_csrf(client.get("/recuperar-senha").text)
    for _ in range(3):
        r = client.post(
            "/recuperar-senha",
            data={"email": "qualquer@exemplo.com", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r.status_code == 303

    limited = client.post(
        "/recuperar-senha",
        data={"email": "qualquer@exemplo.com", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert limited.status_code == 429
    assert "Aguarde 10 minutos" in limited.text


def test_legal_pages_and_links(client: TestClient) -> None:
    home = client.get("/")
    assert home.status_code == 200
    for path in ("/termos", "/privacidade", "/reembolso"):
        assert f'href="{path}"' in home.text

    reg = client.get("/criar-conta")
    assert reg.status_code == 200
    for path in ("/termos", "/privacidade", "/reembolso"):
        assert f'href="{path}"' in reg.text

    terms = client.get("/termos")
    assert terms.status_code == 200
    assert "Cervanelas" in terms.text
    assert "{{data_evento}}" in terms.text
    assert "{{preco_ingresso}}" in terms.text

    privacy = client.get("/privacidade")
    assert privacy.status_code == 200
    assert "LGPD" in privacy.text
    assert "{{contato_suporte}}" in privacy.text

    refund = client.get("/reembolso")
    assert refund.status_code == 200
    assert "{{limite_cancelamento}}" in refund.text
    assert "{{prazo_estorno}}" in refund.text
