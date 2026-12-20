"""Shared web helpers: Jinja templates, request context, session and CSRF cookies."""

from __future__ import annotations

from typing import Any

from fastapi import Request, Response
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, TEMPLATES_DIR, get_settings
from app.models import Order, Ticket, User
from app.seed import ensure_seed_data, load_content_map
from app.services.orders import BRT_TZ, as_utc, format_brl
from app.services.validators import format_cpf
from app.services.security import (
    create_session_token,
    generate_csrf_token,
    read_session_token,
)


def format_brt(dt: Any) -> str:
    """Format a datetime as DD/MM/YYYY HH:MM in UTC-3 (BRT)."""
    if dt is None:
        return "—"
    return as_utc(dt).astimezone(BRT_TZ).strftime("%d/%m/%Y %H:%M")


templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["brl"] = format_brl
templates.env.filters["cpf"] = format_cpf
templates.env.filters["brt"] = format_brt


def get_client_ip(request: Request) -> str:
    """Return best-effort client IP address for rate limiting."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def get_current_user(request: Request, db: Session, settings: Settings | None = None) -> User | None:
    """Load the authenticated user from the signed session cookie, or None."""
    cfg = settings or get_settings()
    token = request.cookies.get(cfg.session_cookie_name)
    user_id = read_session_token(token, cfg)
    if user_id is None:
        return None
    return db.get(User, user_id)


def get_user_ticket_counts(db: Session, user_id: int) -> tuple[int, int]:
    """Return (active_tickets_count, total_purchased_tickets_count) for a user (RF03)."""
    active_count = db.scalar(
        select(func.count(Ticket.id))
        .join(Order, Ticket.order_id == Order.id)
        .where(Order.user_id == user_id, Ticket.status == "paid")
    ) or 0
    total_purchased = db.scalar(
        select(func.count(Ticket.id))
        .join(Order, Ticket.order_id == Order.id)
        .where(Order.user_id == user_id, Ticket.status.in_(("paid", "used")))
    ) or 0
    return int(active_count), int(total_purchased)


def get_or_create_csrf_token(request: Request, settings: Settings | None = None) -> str:
    """Reuse existing CSRF cookie token or generate a new cryptographically random one."""
    cfg = settings or get_settings()
    existing = request.cookies.get(cfg.csrf_cookie_name)
    if existing and len(existing) >= 32:
        return existing
    return generate_csrf_token()


def set_csrf_cookie(response: Response, csrf_token: str, settings: Settings | None = None) -> None:
    """Attach the CSRF cookie to an outgoing response."""
    cfg = settings or get_settings()
    response.set_cookie(
        key=cfg.csrf_cookie_name,
        value=csrf_token,
        httponly=True,
        samesite="lax",
        secure=(cfg.app_env == "prod"),
        path="/",
    )


def set_session_cookie(response: Response, user_id: int, settings: Settings | None = None) -> None:
    """Sign and attach the user session cookie to an outgoing response."""
    cfg = settings or get_settings()
    token = create_session_token(user_id, cfg)
    response.set_cookie(
        key=cfg.session_cookie_name,
        value=token,
        max_age=cfg.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=(cfg.app_env == "prod"),
        path="/",
    )


def clear_session_cookie(response: Response, settings: Settings | None = None) -> None:
    """Remove the user session cookie."""
    cfg = settings or get_settings()
    response.delete_cookie(
        key=cfg.session_cookie_name,
        httponly=True,
        samesite="lax",
        secure=(cfg.app_env == "prod"),
        path="/",
    )


def build_base_context(request: Request, db: Session) -> dict[str, Any]:
    """Build the common Jinja context used by every HTML route."""
    settings = get_settings()
    event_config = ensure_seed_data(db)
    content = load_content_map(db)
    current_user = get_current_user(request, db, settings=settings)
    if current_user is not None:
        active_tickets_count, total_purchased_tickets_count = get_user_ticket_counts(
            db, current_user.id
        )
    else:
        active_tickets_count, total_purchased_tickets_count = 0, 0
    csrf_token = get_or_create_csrf_token(request, settings=settings)
    return {
        "request": request,
        "settings": settings,
        "event_config": event_config,
        "content": content,
        "current_user": current_user,
        "active_tickets_count": active_tickets_count,
        "total_purchased_tickets_count": total_purchased_tickets_count,
        "csrf_token": csrf_token,
    }


def render_page(
    request: Request,
    template_name: str,
    context: dict[str, Any],
    status_code: int = 200,
) -> HTMLResponse:
    """Render a Jinja template and ensure the CSRF cookie is present."""
    response = templates.TemplateResponse(
        request,
        template_name,
        context,
        status_code=status_code,
    )
    settings = context.get("settings") or get_settings()
    csrf_token = context.get("csrf_token")
    if csrf_token and request.cookies.get(settings.csrf_cookie_name) != csrf_token:
        set_csrf_cookie(response, csrf_token, settings=settings)
    return response
