"""Idempotent database migration and seed script for deploy and local setup."""

from __future__ import annotations

import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.orm import sessionmaker

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import get_settings  # noqa: E402
from app.db import create_db_engine, normalize_database_url  # noqa: E402
from app.seed import ensure_seed_data  # noqa: E402

INITIAL_SCHEMA_TABLES = frozenset(
    {
        "users",
        "content",
        "event_config",
        "password_reset_tokens",
        "orders",
        "payments",
        "tickets",
        "validations",
        "refunds",
    }
)


def _describe_dialect(normalized_url: str) -> str:
    if normalized_url.startswith("sqlite"):
        return "sqlite"
    if normalized_url.startswith("postgresql"):
        return "postgresql"
    return normalized_url.split(":", 1)[0] or "unknown"


def run_migrate_and_seed(database_url: str | None = None) -> dict[str, object]:
    """Run Alembic migrations (stamping legacy pre-Alembic DBs) and idempotent seed."""
    settings = get_settings()
    raw_url = database_url or settings.database_url
    normalized_url = normalize_database_url(raw_url)
    alembic_cfg = Config(str(ROOT_DIR / "alembic.ini"))
    if database_url:
        # Safe only for test/custom URLs without '%' interpolation issues;
        # env.py also prefers Settings.database_url when ini_url is the default.
        alembic_cfg.set_main_option("sqlalchemy.url", normalized_url.replace("%", "%%"))

    engine = create_db_engine(normalized_url)
    stamped = False
    try:
        inspector = inspect(engine)
        existing_tables = set(inspector.get_table_names())
        has_alembic_version = "alembic_version" in existing_tables
        has_all_initial_tables = INITIAL_SCHEMA_TABLES.issubset(existing_tables)

        if not has_alembic_version and has_all_initial_tables:
            command.stamp(alembic_cfg, "head")
            stamped = True

        command.upgrade(alembic_cfg, "head")

        session_factory = sessionmaker(
            bind=engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
        with session_factory() as db:
            cfg = ensure_seed_data(db)
            event_name = cfg.event_name
    finally:
        engine.dispose()

    return {
        "dialect": _describe_dialect(normalized_url),
        "stamped": stamped,
        "event_name": event_name,
    }


def main() -> int:
    result = run_migrate_and_seed()
    stamp_msg = " (stamp head aplicado em banco pré-existente)" if result["stamped"] else ""
    print(
        f"[migrate_and_seed] OK | banco={result['dialect']}{stamp_msg} | "
        f"evento={result['event_name']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
