"""Idempotent seed data for event_config and content using PRD §14 placeholders."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.models import ContentEntry, EventConfig

DEFAULT_CONTENT_ENTRIES: dict[str, dict[str, Any]] = {
    "home": {
        "eyebrow": "Edição oficial • Desde 2024",
        "headline": "Cervanelas",
        "subheadline": "A festa oficial da República Só Kanelas. Pix sem taxa, ingresso no celular e entrada liberada com documento 18+.",
        "cta_label": "Comprar ingresso",
        "notice_age": "Proibido para menores de 18 anos. Apresente documento com foto.",
        "notice_drink": "Beba com moderação.",
    },
    "lineup": {
        "placeholder": "{{lineup}}",
        "items": [],
    },
    "photos": {
        "hero": "{{foto_hero}}",
        "stage": "{{foto_palco}}",
        "bar": "{{foto_bar}}",
    },
    "brand": {
        "logo": "{{logo}}",
    },
}


def ensure_seed_data(session: Session) -> EventConfig:
    """Ensure singleton event_config and default content entries exist."""
    config = session.get(EventConfig, 1)
    if config is None:
        config = EventConfig(
            id=1,
            event_name="Cervanelas",
            republic_name="República Só Kanelas",
            event_date="{{data_evento}}",
            start_time="{{hora_inicio}}",
            venue="{{local}}",
            address="{{endereco}}",
            map_url="{{link_mapa}}",
            price_amount=Decimal("85.00"),
            price_label="{{preco_ingresso}}",
            refund_days=7,
            cancellation_deadline="{{limite_cancelamento}}",
            sales_end="{{fim_das_vendas}}",
            refund_eta="{{prazo_estorno}}",
            pix_expiration_minutes=15,
            pin_hash="",
            pin_version=1,
            admin_user="admin",
            admin_password_hash="",
            support_contact="{{contato_suporte}}",
            instagram="{{instagram}}",
        )
        session.add(config)

    for key, value in DEFAULT_CONTENT_ENTRIES.items():
        if session.get(ContentEntry, key) is None:
            session.add(ContentEntry(key=key, value=value))

    session.commit()
    return config


def load_content_map(session: Session) -> dict[str, dict[str, Any]]:
    """Load all content entries as a dict keyed by entry key."""
    rows = session.query(ContentEntry).all()
    return {row.key: row.value for row in rows}
