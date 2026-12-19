"""Ticket QR code, public status, and /meus-ingressos routes (RF14-RF21)."""

from __future__ import annotations

import hashlib
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import Ticket
from app.services.orders import BRT_TZ, as_utc
from app.services.qr import QrColor, build_ticket_public_url, get_cached_ticket_qr_png

router = APIRouter(tags=["tickets"])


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


def get_ticket_by_token(db: Session, raw_token: str) -> Ticket | None:
    """Look up a ticket by its long cryptographic token, never by short code."""
    token = normalize_ticket_token(raw_token)
    if token is None:
        return None
    return db.scalar(select(Ticket).where(Ticket.token == token))


def format_brt_datetime(dt: datetime | None) -> str | None:
    """Format a UTC timestamp as DD/MM/AAAA às HH:MM in UTC-3 (BRT)."""
    if dt is None:
        return None
    local_dt = as_utc(dt).astimezone(BRT_TZ)
    return local_dt.strftime("%d/%m/%Y às %H:%M")


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    for raw_tag in if_none_match.split(","):
        tag = raw_tag.strip()
        if tag == "*" or tag == etag or tag == f"W/{etag}":
            return True
    return False


@router.get("/t/{token}/qr.png")
def ticket_qr_png(
    token: str,
    request: Request,
    color: QrColor = Query(default="burgundy"),
    download: int = Query(default=0),
    db: Session = Depends(get_db),
) -> Response:
    """Serve the cached QR code PNG for an active (paid) ticket only (RF14, RF15)."""
    ticket = get_ticket_by_token(db, token)
    if ticket is None or ticket.status != "paid":
        return Response(status_code=404)

    settings = get_settings()
    public_url = build_ticket_public_url(request, settings, ticket.token)
    digest = hashlib.sha256(f"{public_url}:{color}".encode("utf-8")).hexdigest()[:16]
    etag = f'"{digest}"'

    headers = {
        "ETag": etag,
        "Cache-Control": "private, max-age=3600",
    }
    if download == 1:
        headers["Content-Disposition"] = f'attachment; filename="ingresso-{ticket.short_code}.png"'

    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)

    png_bytes = get_cached_ticket_qr_png(public_url, color=color)
    return Response(content=png_bytes, media_type="image/png", headers=headers)
