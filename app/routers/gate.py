"""Staff gate routes: PIN login, QR scanner, short-code lookup, and atomic check-in (RF22-RF29)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Ticket
from app.routers.tickets import format_brt_datetime
from app.services.gate import (
    clear_staff_session_cookie,
    confirm_ticket_entry,
    extract_token_from_qr_payload,
    has_valid_staff_session,
    normalize_short_code_input,
    record_validation,
    set_staff_session_cookie,
)
from app.services.rate_limit import staff_pin_rate_limiter
from app.services.security import verify_csrf_token, verify_password
from app.web import build_base_context, get_client_ip, render_page

router = APIRouter(prefix="/equipe", tags=["gate"])


def _require_csrf(request: Request, csrf_token: str, cookie_name: str) -> None:
    if not verify_csrf_token(request.cookies.get(cookie_name), csrf_token):
        raise HTTPException(
            status_code=403,
            detail="Sessão de formulário expirada ou inválida. Recarregue a página e tente novamente.",
        )


def _device_label(request: Request) -> str | None:
    return request.headers.get("user-agent")


@router.get("", response_class=HTMLResponse)
def gate_pin_page(request: Request, db: Session = Depends(get_db)) -> Response:
    """Render the staff PIN entry page, or jump to the scanner if already authorized."""
    ctx = build_base_context(request, db)
    if has_valid_staff_session(request, ctx["event_config"], settings=ctx["settings"]):
        return RedirectResponse(url="/equipe/leitor", status_code=303)
    ctx["error_message"] = None
    ctx["is_blocked"] = staff_pin_rate_limiter.is_limited(get_client_ip(request))
    return render_page(request, "gate/pin.html", ctx)


@router.post("", response_class=HTMLResponse)
@router.post("/entrar", response_class=HTMLResponse)
def gate_pin_submit(
    request: Request,
    pin: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    """Authenticate a staff device with the event PIN (RF22, RF23)."""
    ctx = build_base_context(request, db)
    settings = ctx["settings"]
    event_config = ctx["event_config"]
    _require_csrf(request, csrf_token, settings.csrf_cookie_name)

    client_ip = get_client_ip(request)
    if staff_pin_rate_limiter.is_limited(client_ip):
        ctx["error_message"] = "Muitas tentativas incorretas. Aguarde 5 minutos para tentar novamente."
        ctx["is_blocked"] = True
        return render_page(request, "gate/pin.html", ctx, status_code=429)

    clean_pin = (pin or "").strip()
    if not event_config.pin_hash or not verify_password(event_config.pin_hash, clean_pin):
        attempts = staff_pin_rate_limiter.record(client_ip)
        is_blocked = attempts >= staff_pin_rate_limiter.max_attempts
        ctx["is_blocked"] = is_blocked
        if is_blocked:
            ctx["error_message"] = "Muitas tentativas incorretas. Aguarde 5 minutos para tentar novamente."
            return render_page(request, "gate/pin.html", ctx, status_code=429)
        remaining = staff_pin_rate_limiter.max_attempts - attempts
        ctx["error_message"] = f"PIN incorreto. Restam {remaining} tentativa(s) antes do bloqueio de 5 minutos."
        return render_page(request, "gate/pin.html", ctx, status_code=401)

    staff_pin_rate_limiter.reset(client_ip)
    response = RedirectResponse(url="/equipe/leitor", status_code=303)
    set_staff_session_cookie(response, event_config.pin_version, settings=settings)
    return response


@router.post("/sair")
def gate_logout(
    request: Request,
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    """Lock the current staff device by removing the staff session cookie."""
    ctx = build_base_context(request, db)
    settings = ctx["settings"]
    _require_csrf(request, csrf_token, settings.csrf_cookie_name)

    response = RedirectResponse(url="/equipe", status_code=303)
    clear_staff_session_cookie(response, settings=settings)
    return response


@router.get("/leitor", response_class=HTMLResponse)
def gate_scanner_page(request: Request, db: Session = Depends(get_db)) -> Response:
    """Render the in-browser QR scanner and manual short-code lookup (RF24)."""
    ctx = build_base_context(request, db)
    if not has_valid_staff_session(request, ctx["event_config"], settings=ctx["settings"]):
        return RedirectResponse(url="/equipe", status_code=303)
    ctx["error_message"] = None
    ctx["code_value"] = ""
    return render_page(request, "gate/scanner.html", ctx)


@router.post("/buscar", response_class=HTMLResponse)
def gate_search_ticket(
    request: Request,
    code: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    """Find a ticket by short code (SK-XXXX-XXXX) or scanned token/URL (RF24, RF28)."""
    ctx = build_base_context(request, db)
    settings = ctx["settings"]
    _require_csrf(request, csrf_token, settings.csrf_cookie_name)

    if not has_valid_staff_session(request, ctx["event_config"], settings=settings):
        return RedirectResponse(url="/equipe", status_code=303)

    raw_input = (code or "").strip()
    short_code = normalize_short_code_input(raw_input)
    ticket: Ticket | None = None
    audit_value = short_code or raw_input

    if short_code is not None:
        ticket = db.scalar(select(Ticket).where(Ticket.short_code == short_code))
    else:
        token = extract_token_from_qr_payload(raw_input)
        if token is not None:
            ticket = db.scalar(select(Ticket).where(Ticket.token == token))
            audit_value = token

    if ticket is None:
        record_validation(
            db,
            ticket_id=None,
            token_or_code=audit_value,
            result="invalid",
            device=_device_label(request),
        )
        ctx["result"] = "invalid"
        ctx["short_code"] = short_code or (raw_input[:24] if raw_input else "—")
        ctx["message"] = "Código não encontrado. Confira os caracteres e tente novamente."
        ctx["timestamp_brt"] = None
        return render_page(request, "gate/result.html", ctx, status_code=404)

    return RedirectResponse(url=f"/t/{ticket.token}", status_code=303)


@router.post("/confirmar/{token}", response_class=HTMLResponse)
def gate_confirm_ticket(
    token: str,
    request: Request,
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    """Atomically confirm ticket entry and render the gate outcome (RF26-RF29)."""
    ctx = build_base_context(request, db)
    settings = ctx["settings"]
    _require_csrf(request, csrf_token, settings.csrf_cookie_name)

    if not has_valid_staff_session(request, ctx["event_config"], settings=settings):
        return RedirectResponse(url="/equipe", status_code=303)

    outcome = confirm_ticket_entry(db, token, device=_device_label(request))
    ctx["result"] = outcome.result
    ctx["short_code"] = outcome.short_code
    ctx["message"] = outcome.message
    ctx["timestamp_brt"] = format_brt_datetime(outcome.used_at)
    status_code = 200 if outcome.result in ("ok", "used") else 404 if outcome.ticket is None else 200
    return render_page(request, "gate/result.html", ctx, status_code=status_code)
