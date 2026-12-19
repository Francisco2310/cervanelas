"""Staff gate session tokens, payload normalization, audit logging, and atomic check-in (RF22-RF29)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Request, Response
from itsdangerous import BadSignature, URLSafeSerializer
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models import EventConfig, Ticket, Validation, utcnow

STAFF_SESSION_SALT = "sk-staff-session-v1"
STAFF_COOKIE_MAX_AGE_SECONDS = 31536000  # 1 year; invalidated only by pin_version change (D11)
_SHORT_CODE_ALNUM_RE = re.compile(r"^[A-Z0-9]{8}$")
_TOKEN_PATH_RE = re.compile(r"/t/([^/?#]+)")

GateResultType = Literal["ok", "used", "invalid"]


@dataclass(frozen=True)
class GateValidationOutcome:
    """Result returned by atomic ticket check-in."""

    result: GateResultType
    ticket: Ticket | None
    used_at: datetime | None
    short_code: str
    message: str


def normalize_ticket_token(raw_token: str) -> str | None:
    """Validate public ticket token format and reject short codes (RF14, RF16)."""
    if not raw_token:
        return None
    if "\x00" in raw_token:
        return None
    if len(raw_token) < 20 or len(raw_token) > 128:
        return None
    if raw_token.upper().startswith("SK-"):
        return None
    return raw_token


def _staff_serializer(settings: Settings) -> URLSafeSerializer:
    # Intentionally uses URLSafeSerializer (NO TimestampSigner) per D11 / RF22.
    return URLSafeSerializer(settings.secret_key, salt=STAFF_SESSION_SALT)


def create_staff_session_token(pin_version: int, settings: Settings) -> str:
    """Create a signed staff gate cookie containing only the current pin_version."""
    return _staff_serializer(settings).dumps({"v": int(pin_version)})


def has_valid_staff_session(
    request: Request,
    event_config: EventConfig,
    settings: Settings | None = None,
) -> bool:
    """Return True iff the request has a valid staff cookie matching event_config.pin_version."""
    if not event_config.pin_hash:
        return False
    cfg = settings or get_settings()
    raw_cookie = request.cookies.get(cfg.staff_cookie_name)
    if not raw_cookie:
        return False
    try:
        payload = _staff_serializer(cfg).loads(raw_cookie)
    except BadSignature:
        return False
    if not isinstance(payload, dict):
        return False
    version = payload.get("v")
    return isinstance(version, int) and not isinstance(version, bool) and version == event_config.pin_version


def set_staff_session_cookie(
    response: Response,
    pin_version: int,
    settings: Settings | None = None,
) -> None:
    """Sign and attach the long-lived staff gate session cookie."""
    cfg = settings or get_settings()
    token = create_staff_session_token(pin_version, cfg)
    response.set_cookie(
        key=cfg.staff_cookie_name,
        value=token,
        max_age=STAFF_COOKIE_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=(cfg.app_env == "prod"),
        path="/",
    )


def clear_staff_session_cookie(
    response: Response,
    settings: Settings | None = None,
) -> None:
    """Remove the staff gate session cookie from the device."""
    cfg = settings or get_settings()
    response.delete_cookie(
        key=cfg.staff_cookie_name,
        httponly=True,
        samesite="lax",
        secure=(cfg.app_env == "prod"),
        path="/",
    )


def normalize_short_code_input(raw: str) -> str | None:
    """Normalize SK-ABCD-2345, SKABCD2345, ABCD-2345 or ABCD2345 into SK-XXXX-XXXX."""
    if not raw or "\x00" in raw:
        return None
    cleaned = re.sub(r"[\s\-_]+", "", raw.strip().upper())
    if cleaned.startswith("SK") and len(cleaned) == 10:
        cleaned = cleaned[2:]
    if not _SHORT_CODE_ALNUM_RE.match(cleaned):
        return None
    return f"SK-{cleaned[:4]}-{cleaned[4:]}"


def extract_token_from_qr_payload(raw: str) -> str | None:
    """Extract a valid ticket token from a full URL, /t/{token}, or bare token."""
    if not raw or "\x00" in raw:
        return None
    text = raw.strip()
    if not text:
        return None

    candidate = text
    if "://" in text:
        parsed = urlsplit(text)
        match = _TOKEN_PATH_RE.search(parsed.path or "")
        if not match:
            return None
        candidate = match.group(1)
    elif text.startswith("/t/"):
        match = _TOKEN_PATH_RE.search(text)
        if not match:
            return None
        candidate = match.group(1)

    return normalize_ticket_token(candidate)


def _sanitize_audit_value(value: str, max_len: int = 96) -> str:
    cleaned = (value or "").replace("\x00", "").strip()
    return cleaned[:max_len] if cleaned else "desconhecido"


def _sanitize_device(device: str | None) -> str | None:
    if not device:
        return None
    cleaned = device.replace("\x00", "").strip()
    return cleaned[:160] if cleaned else None


def record_validation(
    db: Session,
    *,
    ticket_id: int | None,
    token_or_code: str,
    result: GateResultType,
    device: str | None = None,
    now: datetime | None = None,
) -> Validation:
    """Insert an audit row into validations (RF28)."""
    entry = Validation(
        ticket_id=ticket_id,
        token_or_code=_sanitize_audit_value(token_or_code),
        result=result,
        created_at=now or utcnow(),
        device=_sanitize_device(device),
    )
    db.add(entry)
    db.commit()
    return entry


def confirm_ticket_entry(
    db: Session,
    raw_token: str,
    device: str | None = None,
) -> GateValidationOutcome:
    """Atomically mark a paid ticket as used and record the audit outcome (RF26, RF28, RF29)."""
    now = utcnow()
    clean_token = normalize_ticket_token(raw_token)
    if clean_token is None:
        record_validation(
            db,
            ticket_id=None,
            token_or_code=raw_token,
            result="invalid",
            device=device,
            now=now,
        )
        return GateValidationOutcome(
            result="invalid",
            ticket=None,
            used_at=None,
            short_code="—",
            message="Ingresso não encontrado ou código inválido.",
        )

    stmt = (
        update(Ticket)
        .where(Ticket.token == clean_token, Ticket.status == "paid")
        .values(status="used", used_at=now)
    )
    res = db.execute(stmt)
    if res.rowcount == 1:
        db.commit()
        ticket = db.scalar(select(Ticket).where(Ticket.token == clean_token))
        short_code = ticket.short_code if ticket is not None else "—"
        record_validation(
            db,
            ticket_id=ticket.id if ticket is not None else None,
            token_or_code=short_code,
            result="ok",
            device=device,
            now=now,
        )
        return GateValidationOutcome(
            result="ok",
            ticket=ticket,
            used_at=ticket.used_at if ticket is not None else now,
            short_code=short_code,
            message="Ingresso validado agora. Confira documento com foto (18+).",
        )

    # Atomic update affected 0 rows: rollback read snapshot and inspect current state.
    db.rollback()
    db.expire_all()
    ticket = db.scalar(select(Ticket).where(Ticket.token == clean_token))
    if ticket is not None and ticket.status == "used":
        record_validation(
            db,
            ticket_id=ticket.id,
            token_or_code=ticket.short_code,
            result="used",
            device=device,
            now=now,
        )
        return GateValidationOutcome(
            result="used",
            ticket=ticket,
            used_at=ticket.used_at,
            short_code=ticket.short_code,
            message="Este ingresso já foi utilizado anteriormente.",
        )

    if ticket is not None:
        audit_code = ticket.short_code
        message = "Este ingresso está cancelado, reembolsado ou aguardando pagamento."
        short_code = ticket.short_code
        ticket_id: int | None = ticket.id
    else:
        audit_code = clean_token
        message = "Ingresso não encontrado, cancelado ou reembolsado."
        short_code = "—"
        ticket_id = None

    record_validation(
        db,
        ticket_id=ticket_id,
        token_or_code=audit_code,
        result="invalid",
        device=device,
        now=now,
    )
    return GateValidationOutcome(
        result="invalid",
        ticket=ticket,
        used_at=None,
        short_code=short_code,
        message=message,
    )
