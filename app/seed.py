"""Idempotent seed data for event_config and content using PRD §14 placeholders."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import ContentEntry, EventConfig
from app.services.security import hash_password

DEFAULT_CONTENT_ENTRIES: dict[str, dict[str, Any]] = {
    "home": {
        "eyebrow": "Edição oficial • Desde 2024",
        "headline": "Cervanelas",
        "subheadline": "A festa oficial da República Só Kanelas. Pix sem taxa, ingresso no celular e entrada liberada com documento 18+.",
        "cta_label": "Comprar ingresso",
        "notice_age": "Proibido para menores de 18 anos. Apresente documento com foto.",
        "notice_drink": "Beba com moderação.",
        "ticket_section_eyebrow": "Garanta seu lugar",
        "ticket_section_title": "Seu Ingresso",
        "ticket_card_title": "Ingresso Individual",
        "ticket_card_description": "Acesso individual via QR code. Válido para 1 entrada mediante documento com foto (18+).",
        "ticket_fee_badge": "Taxa zero no Pix",
        "sales_closed_title": "Vendas encerradas",
        "sales_closed_description": "O prazo online para compra de ingressos deste evento foi encerrado.",
        "highlights_eyebrow": "A festa",
        "highlights_title": "Line-up & Experiência",
        "highlights": [
            {
                "title": "Palco principal",
                "description": "Atrações e horários em {{lineup}}.",
                "photo": "{{foto_palco}}",
                "caption": "Foto do palco (a definir)",
                "icon": "music_note",
            },
            {
                "title": "Estrutura & Bar",
                "description": "Ambiente preparado para curtir a noite toda com segurança e energia universitária.",
                "photo": "{{foto_bar}}",
                "caption": "Foto do bar (a definir)",
                "icon": "local_bar",
            },
        ],
    },
    "lineup": {
        "title": "Line-up",
        "subtitle": "Confira a programação oficial e prepare-se para a festa.",
        "placeholder": "{{lineup}}",
        "empty_title": "Atrações em breve",
        "empty_description": "A programação completa e os horários oficiais serão divulgados em breve.",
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


def _merge_missing_keys(target: dict[str, Any], defaults: dict[str, Any]) -> bool:
    """Recursively insert keys present in defaults but missing in target."""
    changed = False
    for k, v in defaults.items():
        if k not in target:
            target[k] = v
            changed = True
        elif isinstance(target[k], dict) and isinstance(v, dict):
            if _merge_missing_keys(target[k], v):
                changed = True
    return changed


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
        existing = session.get(ContentEntry, key)
        if existing is None:
            session.add(ContentEntry(key=key, value=dict(value)))
        elif isinstance(existing.value, dict):
            merged = dict(existing.value)
            changed = _merge_missing_keys(merged, value)
            old_desc = (
                "Acesso ao evento com QR code ao portador. "
                "Válido para 1 entrada mediante documento com foto (18+)."
            )
            if key == "home" and merged.get("ticket_card_description") == old_desc:
                merged["ticket_card_description"] = value["ticket_card_description"]
                changed = True
            if changed:
                existing.value = merged

    settings = get_settings()
    initial_pin = settings.staff_initial_pin.strip()
    if not config.pin_hash and initial_pin:
        if settings.app_env != "prod" or initial_pin != "123456":
            config.pin_hash = hash_password(initial_pin)

    if not (config.admin_user or "").strip():
        config.admin_user = settings.admin_initial_user.strip() or "admin"

    if not config.admin_password_hash:
        env_hash = settings.admin_password_hash.strip()
        initial_password = settings.admin_initial_password.strip()
        if env_hash:
            config.admin_password_hash = env_hash
        elif initial_password and (settings.app_env != "prod" or initial_password != "admin123456"):
            config.admin_password_hash = hash_password(initial_password)

    session.commit()
    return config


def load_content_map(session: Session) -> dict[str, dict[str, Any]]:
    """Load all content entries as a dict keyed by entry key."""
    rows = session.query(ContentEntry).all()
    return {row.key: row.value for row in rows}
