"""Ticket QR code, public status, and /meus-ingressos routes (RF14-RF21)."""

from __future__ import annotations

import hashlib
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import get_db
from app.models import Order, Ticket, User
from app.routers.checkout import remaining_seconds, sync_order_status
from app.services.gate import (
    has_valid_staff_session,
    normalize_ticket_token,
    record_validation,
)
from app.services.orders import BRT_TZ, as_utc, get_latest_payment, is_sales_open
from app.services.qr import QrColor, build_ticket_public_url, get_cached_ticket_qr_png
from app.services.refunds import (
    is_before_cancellation_deadline,
    is_order_within_refund_days,
)
from app.web import build_base_context, render_page

router = APIRouter(tags=["tickets"])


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


@router.get("/meus-ingressos", response_class=HTMLResponse)
def my_tickets_page(
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    """Unified list of active QR carousel, pending orders, and history (RF17-RF19)."""
    ctx = build_base_context(request, db)
    user: User | None = ctx["current_user"]
    if user is None:
        query = urlencode({"next": "/meus-ingressos"})
        return RedirectResponse(url=f"/entrar?{query}", status_code=303)

    settings = ctx["settings"]
    orders = db.scalars(
        select(Order)
        .options(selectinload(Order.payments), selectinload(Order.tickets))
        .where(Order.user_id == user.id)
        .order_by(Order.created_at.desc(), Order.id.desc())
    ).all()

    active_tickets: list[dict[str, object]] = []
    pending_orders: list[dict[str, object]] = []
    history_tickets: list[dict[str, object]] = []
    expired_orders: list[Order] = []

    for order in orders:
        if order.status == "pending":
            order = sync_order_status(db, order)
        if order.status == "pending":
            payment = get_latest_payment(order)
            pending_orders.append(
                {
                    "order": order,
                    "payment": payment,
                    "remaining_seconds": remaining_seconds(payment),
                }
            )
        elif order.status == "expired":
            expired_orders.append(order)

        for ticket in order.tickets:
            if ticket.status == "paid":
                active_tickets.append(
                    {
                        "ticket": ticket,
                        "order": order,
                        "qr_url": f"/t/{ticket.token}/qr.png",
                        "share_url": build_ticket_public_url(request, settings, ticket.token),
                    }
                )
            elif ticket.status in ("used", "refunded"):
                history_tickets.append(
                    {
                        "ticket": ticket,
                        "order": order,
                        "used_at_brt": format_brt_datetime(ticket.used_at),
                        "refunded_at_brt": format_brt_datetime(ticket.refunded_at),
                    }
                )

    event_config = ctx["event_config"]
    deadline_open = is_before_cancellation_deadline(event_config)
    can_cancel_any = deadline_open and any(
        entry["order"].status == "paid"
        and is_order_within_refund_days(entry["order"], event_config)
        for entry in active_tickets
    )

    ctx["active_tickets"] = active_tickets
    ctx["pending_orders"] = pending_orders
    ctx["history_tickets"] = history_tickets
    ctx["expired_orders"] = expired_orders
    ctx["can_cancel_any"] = can_cancel_any
    ctx["sales_open"] = is_sales_open(event_config)
    return render_page(request, "tickets/my_tickets.html", ctx)


@router.get("/t/{token}", response_class=HTMLResponse)
def public_ticket_status_page(
    token: str,
    request: Request,
    publico: str = Query(default=""),
    db: Session = Depends(get_db),
) -> Response:
    """Read-only public status page for bearers, or staff confirmation when authorized (RF20-RF28)."""
    ctx = build_base_context(request, db)
    ticket = get_ticket_by_token(db, token)
    is_staff = (
        publico != "1"
        and has_valid_staff_session(request, ctx["event_config"], settings=ctx["settings"])
    )

    if is_staff:
        device = request.headers.get("user-agent")
        if ticket is None:
            record_validation(
                db,
                ticket_id=None,
                token_or_code=token,
                result="invalid",
                device=device,
            )
            ctx["result"] = "invalid"
            ctx["short_code"] = "—"
            ctx["message"] = "Ingresso não encontrado ou link inválido."
            ctx["timestamp_brt"] = None
            return render_page(request, "gate/result.html", ctx, status_code=404)

        if ticket.status == "paid":
            ctx["ticket"] = ticket
            return render_page(request, "gate/confirm.html", ctx)

        if ticket.status == "used":
            record_validation(
                db,
                ticket_id=ticket.id,
                token_or_code=ticket.short_code,
                result="used",
                device=device,
            )
            ctx["result"] = "used"
            ctx["short_code"] = ticket.short_code
            ctx["message"] = "Este ingresso já foi utilizado anteriormente."
            ctx["timestamp_brt"] = format_brt_datetime(ticket.used_at)
            return render_page(request, "gate/result.html", ctx)

        record_validation(
            db,
            ticket_id=ticket.id,
            token_or_code=ticket.short_code,
            result="invalid",
            device=device,
        )
        ctx["result"] = "invalid"
        ctx["short_code"] = ticket.short_code
        ctx["message"] = "Este ingresso está cancelado, reembolsado ou aguardando pagamento."
        ctx["timestamp_brt"] = None
        return render_page(request, "gate/result.html", ctx)

    if ticket is None:
        return render_page(request, "tickets/invalid_link.html", ctx, status_code=404)

    ctx["ticket"] = ticket
    ctx["used_at_brt"] = format_brt_datetime(ticket.used_at)
    ctx["qr_url"] = f"/t/{ticket.token}/qr.png" if ticket.status == "paid" else None
    return render_page(request, "tickets/public_status.html", ctx)
