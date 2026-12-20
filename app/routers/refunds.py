"""Customer ticket cancellation and refund routes (RF30-RF37)."""

from __future__ import annotations

from decimal import Decimal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.db import get_db
from app.models import Order, Refund, Ticket, User
from app.services.payments import get_payment_provider
from app.services.refunds import (
    is_before_cancellation_deadline,
    is_order_within_refund_days,
    list_user_cancellable_items,
    request_tickets_refund,
)
from app.services.security import verify_csrf_token
from app.web import build_base_context, render_page

router = APIRouter(tags=["refunds"])

MAX_SQL_INT = 2_147_483_647


def _parse_int_id(raw: str) -> int | None:
    text = (raw or "").strip()
    if not text or not text.isdigit():
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    if value <= 0 or value > MAX_SQL_INT:
        return None
    return value


def _parse_id_list(raw_values: list[str]) -> tuple[list[int], bool]:
    """Parse and deduplicate positive 32-bit integer IDs.

    Returns (parsed_ids, had_invalid_entry).
    """
    parsed: list[int] = []
    seen: set[int] = set()
    had_invalid = False
    for raw in raw_values:
        val = _parse_int_id(raw)
        if val is None:
            had_invalid = True
            continue
        if val not in seen:
            seen.add(val)
            parsed.append(val)
    return parsed, had_invalid


def _login_redirect(next_path: str) -> RedirectResponse:
    query = urlencode({"next": next_path})
    return RedirectResponse(url=f"/entrar?{query}", status_code=303)


def _render_select(
    request: Request,
    ctx: dict[str, object],
    *,
    overview,
    selected_ids: set[int],
    error_message: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    initial_total = sum(
        (item.unit_amount for item in overview.eligible_items if item.ticket.id in selected_ids),
        Decimal("0.00"),
    )
    ctx["eligible_items"] = overview.eligible_items
    ctx["all_paid_order_items"] = overview.all_paid_order_items
    ctx["selected_ids"] = selected_ids
    ctx["initial_total"] = initial_total
    ctx["error_message"] = error_message
    return render_page(request, "refunds/select.html", ctx, status_code=status_code)


@router.get("/cancelar", response_class=HTMLResponse)
def cancel_select_page(
    request: Request,
    codigo: str = Query(default=""),
    db: Session = Depends(get_db),
) -> Response:
    """Display eligible tickets for cancellation or unavailable state (RF30-RF35)."""
    ctx = build_base_context(request, db)
    user: User | None = ctx["current_user"]
    if user is None:
        return _login_redirect("/cancelar")

    overview = list_user_cancellable_items(db, user.id, ctx["event_config"])
    if not overview.eligible_items:
        ctx["unavailable_reason"] = overview.unavailable_reason
        return render_page(request, "refunds/unavailable.html", ctx)

    selected_ids: set[int] = set()
    code_filter = (codigo or "").strip().upper()
    if code_filter:
        for item in overview.eligible_items:
            if item.ticket.short_code.upper() == code_filter:
                selected_ids.add(item.ticket.id)
                break
    elif len(overview.eligible_items) == 1:
        selected_ids.add(overview.eligible_items[0].ticket.id)

    return _render_select(request, ctx, overview=overview, selected_ids=selected_ids)


@router.post("/cancelar", response_class=HTMLResponse)
def cancel_submit(
    request: Request,
    csrf_token: str = Form(default=""),
    ticket_ids: list[str] = Form(default=[]),
    simular_erro: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    """Process cancellation and refund for selected tickets (RF30-RF37)."""
    ctx = build_base_context(request, db)
    user: User | None = ctx["current_user"]
    if user is None:
        return _login_redirect("/cancelar")

    settings = ctx["settings"]
    if not verify_csrf_token(request.cookies.get(settings.csrf_cookie_name), csrf_token):
        ctx["error_title"] = "Sessão de formulário inválida"
        ctx["error_message"] = "Por segurança, recarregue a página e tente novamente."
        ctx["back_href"] = "/cancelar"
        ctx["back_label"] = "Voltar para cancelamento"
        return render_page(request, "auth/error.html", ctx, status_code=403)

    event_config = ctx["event_config"]
    overview = list_user_cancellable_items(db, user.id, event_config)
    parsed_ids, had_invalid = _parse_id_list(ticket_ids)

    if had_invalid or not parsed_ids:
        if not overview.eligible_items:
            ctx["unavailable_reason"] = overview.unavailable_reason
            return render_page(request, "refunds/unavailable.html", ctx, status_code=400)
        msg = (
            "Os ingressos selecionados são inválidos. Escolha novamente na lista abaixo."
            if had_invalid
            else "Selecione ao menos um ingresso para cancelar."
        )
        return _render_select(
            request,
            ctx,
            overview=overview,
            selected_ids=set(parsed_ids),
            error_message=msg,
            status_code=400,
        )

    # Check ownership and state without leaking information about other users' tickets.
    tickets = db.scalars(
        select(Ticket)
        .options(selectinload(Ticket.order).selectinload(Order.payments))
        .where(Ticket.id.in_(parsed_ids))
    ).all()

    if len(tickets) != len(parsed_ids) or any(t.order.user_id != user.id for t in tickets):
        if not overview.eligible_items:
            ctx["unavailable_reason"] = "Ingresso não encontrado na sua conta."
            return render_page(request, "refunds/unavailable.html", ctx, status_code=404)
        return _render_select(
            request,
            ctx,
            overview=overview,
            selected_ids=set(),
            error_message="Um ou mais ingressos selecionados não foram encontrados na sua conta.",
            status_code=404,
        )

    if not is_before_cancellation_deadline(event_config):
        ctx["unavailable_reason"] = (
            f"O prazo limite de cancelamento do evento ({event_config.cancellation_deadline}) "
            "já foi encerrado."
        )
        return render_page(request, "refunds/unavailable.html", ctx, status_code=400)

    for ticket in tickets:
        order = ticket.order
        if order.status != "paid" or ticket.status != "paid":
            msg = f"O ingresso {ticket.short_code} não está elegível para reembolso."
            if ticket.status == "used":
                msg = (
                    f"O ingresso {ticket.short_code} já foi utilizado na portaria e "
                    "não pode ser reembolsado."
                )
            elif ticket.status == "refunded":
                msg = f"O ingresso {ticket.short_code} já foi reembolsado."
            if not overview.eligible_items:
                ctx["unavailable_reason"] = msg
                return render_page(request, "refunds/unavailable.html", ctx, status_code=400)
            return _render_select(
                request,
                ctx,
                overview=overview,
                selected_ids=set(
                    t.id for t in tickets if t.status == "paid" and t.order.status == "paid"
                ),
                error_message=msg,
                status_code=400,
            )
        if not is_order_within_refund_days(order, event_config):
            msg = (
                f"O prazo de {event_config.refund_days} dias após a confirmação do pagamento "
                f"já expirou para o ingresso {ticket.short_code}."
            )
            if not overview.eligible_items:
                ctx["unavailable_reason"] = msg
                return render_page(request, "refunds/unavailable.html", ctx, status_code=400)
            return _render_select(
                request,
                ctx,
                overview=overview,
                selected_ids=set(),
                error_message=msg,
                status_code=400,
            )

    provider = get_payment_provider(settings)
    force_fail = bool(settings.is_dev and simular_erro == "1")
    batch = request_tickets_refund(
        db=db,
        user=user,
        ticket_ids=parsed_ids,
        event_config=event_config,
        provider=provider,
        force_fail=force_fail,
    )

    if batch.failed_tickets or batch.conflict_tickets or not batch.approved_refunds:
        ctx["error_message"] = batch.error_message
        ctx["failed_tickets"] = batch.failed_tickets + batch.conflict_tickets
        ctx["approved_tickets"] = batch.refunded_tickets
        return render_page(request, "refunds/error.html", ctx, status_code=502)

    refund_ids_param = ",".join(str(r.id) for r in batch.approved_refunds)
    return RedirectResponse(url=f"/cancelar/solicitado?r={refund_ids_param}", status_code=303)


@router.get("/cancelar/solicitado", response_class=HTMLResponse)
def cancel_success_page(
    request: Request,
    r: str = Query(default=""),
    db: Session = Depends(get_db),
) -> Response:
    """Display refund confirmation page after PRG redirect (RF34, RF37)."""
    ctx = build_base_context(request, db)
    user: User | None = ctx["current_user"]
    if user is None:
        return _login_redirect("/meus-ingressos")

    raw_parts = [part.strip() for part in (r or "").split(",") if part.strip()]
    refund_ids, _ = _parse_id_list(raw_parts)
    if not refund_ids:
        return RedirectResponse(url="/meus-ingressos", status_code=303)

    refunds = db.scalars(
        select(Refund)
        .join(Ticket, Ticket.id == Refund.ticket_id)
        .join(Order, Order.id == Ticket.order_id)
        .options(selectinload(Refund.ticket))
        .where(
            Refund.id.in_(refund_ids),
            Refund.status == "approved",
            Order.user_id == user.id,
        )
        .order_by(Refund.id.asc())
    ).all()

    if not refunds:
        return RedirectResponse(url="/meus-ingressos", status_code=303)

    ctx["refunded_entries"] = [{"refund": ref, "ticket": ref.ticket} for ref in refunds]
    ctx["total_refunded"] = sum((Decimal(str(ref.amount)) for ref in refunds), Decimal("0.00"))
    return render_page(request, "refunds/success.html", ctx)


@router.get("/cancelar/indisponivel", response_class=HTMLResponse)
def cancel_unavailable_page(
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    """Explicit unavailable cancellation page explaining deadlines and rules (RF35)."""
    ctx = build_base_context(request, db)
    user: User | None = ctx["current_user"]
    if user is None:
        return _login_redirect("/cancelar/indisponivel")

    overview = list_user_cancellable_items(db, user.id, ctx["event_config"])
    ctx["unavailable_reason"] = (
        overview.unavailable_reason
        or "Consulte abaixo as regras e prazos de cancelamento do evento."
    )
    return render_page(request, "refunds/unavailable.html", ctx)
