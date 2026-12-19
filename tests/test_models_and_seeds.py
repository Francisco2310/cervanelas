"""Tests for the 9-table database schema, Alembic migration, and placeholder seeds."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from app.models import ContentEntry, EventConfig
from app.seed import ensure_seed_data

EXPECTED_TABLES = {
    "users",
    "password_reset_tokens",
    "orders",
    "payments",
    "tickets",
    "refunds",
    "validations",
    "event_config",
    "content",
}


def test_alembic_upgrade_creates_all_9_tables(tmp_path: Path) -> None:
    db_file = tmp_path / "migration_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    alembic_cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")

    engine = create_engine(db_url)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    missing = EXPECTED_TABLES - tables
    assert not missing, f"Missing tables after migration: {missing}"


def test_seed_is_idempotent_and_uses_placeholders(tmp_path: Path) -> None:
    db_file = tmp_path / "seed_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    alembic_cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")

    engine = create_engine(db_url)
    session_factory = sessionmaker(bind=engine)

    with session_factory() as db:
        ensure_seed_data(db)
        ensure_seed_data(db)  # second run must be idempotent

        assert db.query(EventConfig).count() == 1
        cfg = db.get(EventConfig, 1)
        assert cfg is not None
        assert cfg.event_date == "{{data_evento}}"
        assert cfg.start_time == "{{hora_inicio}}"
        assert cfg.venue == "{{local}}"
        assert cfg.address == "{{endereco}}"
        assert cfg.map_url == "{{link_mapa}}"
        assert cfg.price_label == "{{preco_ingresso}}"
        assert cfg.cancellation_deadline == "{{limite_cancelamento}}"
        assert cfg.sales_end == "{{fim_das_vendas}}"
        assert cfg.refund_eta == "{{prazo_estorno}}"
        assert cfg.support_contact == "{{contato_suporte}}"
        assert cfg.instagram == "{{instagram}}"

        keys = {row.key for row in db.query(ContentEntry).all()}
        assert {"home", "lineup", "photos", "brand"}.issubset(keys)

        lineup = db.get(ContentEntry, "lineup")
        photos = db.get(ContentEntry, "photos")
        brand = db.get(ContentEntry, "brand")
        assert lineup is not None and lineup.value["placeholder"] == "{{lineup}}"
        assert photos is not None and photos.value["hero"] == "{{foto_hero}}"
        assert brand is not None and brand.value["logo"] == "{{logo}}"
