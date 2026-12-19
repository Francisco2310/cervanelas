"""Alembic environment configured for SQLAlchemy 2.0 and SQLite batch mode."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app import models  # noqa: F401 - register all ORM tables on Base.metadata
from app.config import get_settings
from app.db import Base, _ensure_sqlite_dir

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Allow env var DATABASE_URL / .env to override alembic.ini
settings = get_settings()
db_url = config.get_main_option("sqlalchemy.url") or settings.database_url
if settings.database_url and db_url == "sqlite:///./data/app.db":
    db_url = settings.database_url
    config.set_main_option("sqlalchemy.url", db_url)

_ensure_sqlite_dir(db_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
