"""Shared pytest fixtures using an isolated SQLite database per test."""

from __future__ import annotations

import re
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.db import Base, get_db
from app.main import app
from app.seed import ensure_seed_data
from app.services.rate_limit import (
    admin_login_rate_limiter,
    login_rate_limiter,
    password_reset_rate_limiter,
    staff_pin_rate_limiter,
)

CSRF_RE = re.compile(r'name="csrf_token"\s+value="([^"]+)"')


def extract_csrf(html: str) -> str:
    """Extract the hidden csrf_token input value from rendered HTML."""
    match = CSRF_RE.search(html)
    assert match, "Could not find csrf_token input in HTML response"
    return match.group(1)


@pytest.fixture()
def db_session_factory(tmp_path: Path) -> Generator[sessionmaker[Session], None, None]:
    db_file = tmp_path / "test_app.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with factory() as db:
        ensure_seed_data(db)
    yield factory
    engine.dispose()


@pytest.fixture()
def client(
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Generator[TestClient, None, None]:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("EMAIL_PROVIDER", "console")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-for-pytest-only-123456")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("RECONCILE_INTERVAL_SECONDS", "0")
    get_settings.cache_clear()
    login_rate_limiter.reset()
    password_reset_rate_limiter.reset()
    staff_pin_rate_limiter.reset()
    admin_login_rate_limiter.reset()

    def _override_get_db() -> Generator[Session, None, None]:
        db = db_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(app) as tc:
            yield tc
    finally:
        app.dependency_overrides.clear()
        login_rate_limiter.reset()
        password_reset_rate_limiter.reset()
        staff_pin_rate_limiter.reset()
        admin_login_rate_limiter.reset()
        get_settings.cache_clear()
