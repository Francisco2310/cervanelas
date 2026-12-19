"""Smoke tests for core routes, environment gating, and palette compliance."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import app


def test_health_endpoint() -> None:
    with TestClient(app) as client:
        res = client.get("/health")
    assert res.status_code == 200
    payload = res.json()
    assert payload["status"] == "ok"


def test_home_stub_renders() -> None:
    with TestClient(app) as client:
        res = client.get("/")
    assert res.status_code == 200
    body = res.text
    assert "Cervanelas" in body
    assert "Chubasa" not in body
    assert "República Só Kanelas" in body
    assert "{{data_evento}}" in body
    assert "{{preco_ingresso}}" in body
    assert "Proibido para menores de 18 anos" in body


def test_styleguide_enabled_in_dev(monkeypatch) -> None:
    get_settings.cache_clear()
    monkeypatch.setenv("APP_ENV", "dev")
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            res = client.get("/_estilo")
            qr_res = client.get("/_estilo/qr-preview.png?color=burgundy")
        assert res.status_code == 200
        assert "Guia visual e componentes" in res.text
        assert "CERVANELAS" in res.text
        assert "Chubasa" not in res.text
        assert "Válido para 1 entrada" in res.text
        assert "Presidente Dimmy" not in res.text
        assert "Titular" not in res.text
        assert qr_res.status_code == 200
        assert qr_res.headers["content-type"] == "image/png"
    finally:
        get_settings.cache_clear()


def test_styleguide_disabled_in_prod(monkeypatch) -> None:
    get_settings.cache_clear()
    monkeypatch.setenv("APP_ENV", "prod")
    get_settings.cache_clear()
    try:
        assert not Settings().is_dev
        with TestClient(app) as client:
            res_style = client.get("/_estilo")
            res_qr = client.get("/_estilo/qr-preview.png")
        assert res_style.status_code == 404
        assert res_qr.status_code == 404
    finally:
        get_settings.cache_clear()


def test_no_forbidden_teal_colors_in_app() -> None:
    forbidden = ("#002d3c", "#00445a", "#9acee8")
    app_dir = Path(__file__).resolve().parents[1] / "app"
    text_exts = {".py", ".html", ".css", ".js", ".svg"}

    offenders: list[str] = []
    for path in app_dir.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in text_exts:
            continue
        content = path.read_text(encoding="utf-8", errors="ignore").lower()
        for hex_color in forbidden:
            if hex_color in content:
                offenders.append(f"{path}: {hex_color}")

    assert not offenders, f"Forbidden teal hex colors found: {offenders}"


def test_compiled_css_and_icons_have_explicit_dimensions() -> None:
    root = Path(__file__).resolve().parents[1]
    css_path = root / "app" / "static" / "css" / "app.css"
    error_svg_path = root / "app" / "templates" / "icons" / "error.svg"

    css_text = css_path.read_text(encoding="utf-8")
    assert ".sk-icon" in css_text

    error_svg = error_svg_path.read_text(encoding="utf-8")
    assert 'width="1em"' in error_svg
    assert 'height="1em"' in error_svg

    with TestClient(app) as client:
        res = client.get("/")
    assert res.status_code == 200
    assert 'width="1em" height="1em"' in res.text
