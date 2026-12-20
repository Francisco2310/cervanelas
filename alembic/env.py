"""Alembic environment configured for SQLAlchemy 2.0, PostgreSQL (psycopg), and SQLite."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from app import models  # noqa: F401 - register all ORM tables on Base.metadata
from app.config import get_settings
from app.db import Base, _ensure_sqlite_dir, normalize_database_url

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Allow explicit sqlalchemy.url override (e.g. tests), otherwise prefer Settings.database_url.
ini_url = config.get_main_option("sqlalchemy.url") or ""
settings_url = get_settings().database_url
raw_db_url = settings_url if (settings_url and ini_url == "sqlite:///./data/app.db") else (ini_url or settings_url)
# Keep normalized URL in Python variable instead of config.set_main_option so '%' in
# URL-encoded passwords is never interpreted by ConfigParser interpolation.
db_url = normalize_database_url(raw_db_url)
is_sqlite = db_url.startswith("sqlite")

_ensure_sqlite_dir(db_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=db_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=is_sqlite,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_engine(db_url, poolclass=pool.NullPool, future=True)
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=is_sqlite,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
