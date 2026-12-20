"""Admin session authentication, dashboard metrics, ticket search, and photo uploads."""

from __future__ import annotations

import hashlib
import io
import re
import secrets
from decimal import Decimal
from typing import Any

from fastapi import Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from PIL import Image, UnidentifiedImageError
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.config import Settings, get_settings
from app.models import EventConfig, Order, Refund, Ticket, User, Validation
from app.services.gate import normalize_short_code_input
from app.services.orders import format_brl

ADMIN_SESSION_SALT = "sk-admin-session-v1"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
ALLOWED_UPLOAD_SLOTS = frozenset({"hero", "stage", "bar"})
ALLOWED_IMAGE_FORMATS: dict[str, str] = {
    "JPEG": "jpg",
    "PNG": "png",
    "WEBP": "webp",
}
SAFE_UPLOAD_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _admin_serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt=ADMIN_SESSION_SALT)


def _password_fingerprint(password_hash: str) -> str:
    return hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()[:16]


def create_admin_session_token(event_config: EventConfig, settings: Settings) -> str:
    """Create a signed admin cookie token bound to username and current password hash."""
    payload = {
        "u": event_config.admin_user,
        "ph": _password_fingerprint(event_config.admin_password_hash),
    }
    return _admin_serializer(settings).dumps(payload)


def has_valid_admin_session(
    request: Request,
    event_config: EventConfig,
    settings: Settings | None = None,
) -> bool:
    """Return True iff the request has a valid non-expired admin session matching current password."""
    if not event_config.admin_password_hash:
        return False
    cfg = settings or get_settings()
    raw_cookie = request.cookies.get(cfg.admin_cookie_name)
    if not raw_cookie:
        return False
    try:
        payload = _admin_serializer(cfg).loads(
            raw_cookie,
            max_age=cfg.admin_session_max_age_seconds,
        )
    except (BadSignature, SignatureExpired):
        return False
    if not isinstance(payload, dict):
        return False
    expected_user = (event_config.admin_user or "").strip()
    expected_ph = _password_fingerprint(event_config.admin_password_hash)
    return (
        secrets.compare_digest(str(payload.get("u", "")), expected_user)
        and secrets.compare_digest(str(payload.get("ph", "")), expected_ph)
    )


def set_admin_session_cookie(
    response: Response,
    event_config: EventConfig,
    settings: Settings | None = None,
) -> None:
    """Sign and attach the admin session cookie."""
    cfg = settings or get_settings()
    token = create_admin_session_token(event_config, cfg)
    response.set_cookie(
        key=cfg.admin_cookie_name,
        value=token,
        max_age=cfg.admin_session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=(cfg.app_env == "prod"),
        path="/",
    )


def clear_admin_session_cookie(
    response: Response,
    settings: Settings | None = None,
) -> None:
    """Remove the admin session cookie."""
    cfg = settings or get_settings()
    response.delete_cookie(
        key=cfg.admin_cookie_name,
        httponly=True,
        samesite="lax",
        secure=(cfg.app_env == "prod"),
        path="/",
    )


def get_dashboard_metrics(db: Session) -> dict[str, Any]:
    """Compute live sales, revenue, refund, pending, and gate check-in metrics (RF39)."""
    status_rows = db.execute(
        select(Ticket.status, func.count(Ticket.id)).group_by(Ticket.status)
    ).all()
    ticket_counts = {str(status): int(count) for status, count in status_rows}

    active_paid_tickets_count = ticket_counts.get("paid", 0)
    used_tickets_count = ticket_counts.get("used", 0)
    sold_tickets_count = active_paid_tickets_count + used_tickets_count
    refunded_tickets_count = ticket_counts.get("refunded", 0)
    pending_tickets_count = ticket_counts.get("pending", 0)

    checkin_rate_pct = (
        round((used_tickets_count / sold_tickets_count) * 100, 1)
        if sold_tickets_count > 0
        else 0.0
    )

    pending_orders_count = int(
        db.scalar(select(func.count(Order.id)).where(Order.status == "pending")) or 0
    )

    gross_raw = db.scalar(
        select(func.coalesce(func.sum(Order.total_amount), 0)).where(Order.status == "paid")
    )
    refunded_raw = db.scalar(
        select(func.coalesce(func.sum(Refund.amount), 0)).where(Refund.status == "approved")
    )
    gross_paid_amount = Decimal(str(gross_raw or 0)).quantize(Decimal("0.01"))
    refunded_amount = Decimal(str(refunded_raw or 0)).quantize(Decimal("0.01"))
    net_revenue_amount = (gross_paid_amount - refunded_amount).quantize(Decimal("0.01"))

    val_rows = db.execute(
        select(Validation.result, func.count(Validation.id)).group_by(Validation.result)
    ).all()
    val_counts = {str(res): int(cnt) for res, cnt in val_rows}

    return {
        "sold_tickets_count": sold_tickets_count,
        "active_paid_tickets_count": active_paid_tickets_count,
        "used_tickets_count": used_tickets_count,
        "checkin_rate_pct": checkin_rate_pct,
        "refunded_tickets_count": refunded_tickets_count,
        "pending_tickets_count": pending_tickets_count,
        "pending_orders_count": pending_orders_count,
        "gross_paid_amount": gross_paid_amount,
        "gross_paid_brl": format_brl(gross_paid_amount),
        "refunded_amount": refunded_amount,
        "refunded_brl": format_brl(refunded_amount),
        "net_revenue_amount": net_revenue_amount,
        "net_revenue_brl": format_brl(net_revenue_amount),
        "validations_ok": val_counts.get("ok", 0),
        "validations_used": val_counts.get("used", 0),
        "validations_invalid": val_counts.get("invalid", 0),
    }


def search_admin_tickets(
    db: Session,
    q: str = "",
    status: str = "",
    *,
    limit: int = 200,
) -> list[Ticket]:
    """Search and filter tickets by status, buyer name/email/CPF, short code, or order ID."""
    stmt = (
        select(Ticket)
        .join(Order, Order.id == Ticket.order_id)
        .join(User, User.id == Order.user_id)
        .options(
            selectinload(Ticket.order).selectinload(Order.user),
            selectinload(Ticket.order).selectinload(Order.payments),
            selectinload(Ticket.refunds),
        )
    )

    clean_status = (status or "").strip().lower()
    if clean_status in ("paid", "used", "refunded", "pending", "expired"):
        stmt = stmt.where(Ticket.status == clean_status)

    query_text = (q or "").strip()
    if query_text:
        pattern = f"%{query_text}%"
        conditions = [
            User.name.ilike(pattern),
            User.email.ilike(pattern),
            User.cpf.ilike(pattern),
            Ticket.short_code.ilike(pattern),
        ]

        digits_only = re.sub(r"\D", "", query_text)
        if digits_only:
            conditions.append(User.cpf.ilike(f"%{digits_only}%"))

        normalized_code = normalize_short_code_input(query_text)
        if normalized_code:
            conditions.append(Ticket.short_code == normalized_code)

        order_id_text = query_text[1:] if query_text.startswith("#") else query_text
        if order_id_text.isdigit():
            conditions.append(Order.id == int(order_id_text))

        stmt = stmt.where(or_(*conditions))

    stmt = stmt.order_by(Ticket.created_at.desc(), Ticket.id.desc()).limit(limit)
    return list(db.scalars(stmt).all())


def save_uploaded_photo(raw_bytes: bytes, slot: str, settings: Settings) -> str:
    """Validate and save an uploaded event photo (JPEG/PNG/WEBP <= 5 MB).

    Returns the public relative URL path ``/uploads/{filename}``.
    """
    clean_slot = (slot or "").strip().lower()
    if clean_slot not in ALLOWED_UPLOAD_SLOTS:
        raise ValueError("Slot de foto inválido.")
    if not raw_bytes:
        raise ValueError("Selecione um arquivo de imagem para enviar.")
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise ValueError("A imagem excede o limite máximo de 5 MB.")

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.verify()
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img_format = (img.format or "").upper()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError(
            "Arquivo inválido. Envie apenas imagens reais nos formatos JPG, PNG ou WEBP."
        ) from exc

    ext = ALLOWED_IMAGE_FORMATS.get(img_format)
    if ext is None:
        raise ValueError("Formato não permitido. Use apenas JPG, PNG ou WEBP.")

    uploads_dir = settings.resolved_uploads_dir
    uploads_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{clean_slot}_{secrets.token_hex(8)}.{ext}"
    target = uploads_dir / filename
    target.write_bytes(raw_bytes)
    return f"/uploads/{filename}"
