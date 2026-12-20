"""Cancellation eligibility rules and per-ticket refund service (RF30-RF37)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from app.models import EventConfig, Order, Payment, Refund, Ticket, User, utcnow
from app.services.orders import BRT_TZ, as_utc
from app.services.payments import PaymentProvider

logger = logging.getLogger(__name__)

IneligibleReason = Literal["used", "refunded", "deadline", "invalid_status"]


def get_order_paid_payment(order: Order) -> Payment | None:
    """Return the most recently updated paid payment for an order, if any."""
    paid_payments = [p for p in order.payments if p.status == "paid"]
    if not paid_payments:
        return None
    return max(paid_payments, key=lambda p: (as_utc(p.updated_at), p.id))


def get_order_paid_at(order: Order) -> datetime:
    """Return UTC timestamp of when the order's Pix payment was confirmed."""
    paid_payment = get_order_paid_payment(order)
    if paid_payment is not None:
        return as_utc(paid_payment.updated_at)
    return as_utc(order.created_at)


def _parse_cancellation_deadline(raw: str) -> datetime | None:
    """Parse event_config.cancellation_deadline into a UTC datetime cutoff.

    Returns None when empty, placeholder ({{...}}), or unparseable (open deadline).
    """
    value = (raw or "").strip()
    if not value or value.startswith("{{"):
        return None

    # ISO date only (YYYY-MM-DD) -> 23:59:59 BRT
    if len(value) == 10 and value[4] == "-" and value[7] == "-":
        try:
            d = date.fromisoformat(value)
        except ValueError:
            return None
        return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=BRT_TZ).astimezone(timezone.utc)

    # Brazilian date only (DD/MM/YYYY) -> 23:59:59 BRT
    if len(value) == 10 and value[2] == "/" and value[5] == "/":
        try:
            d = datetime.strptime(value, "%d/%m/%Y").date()
        except ValueError:
            return None
        return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=BRT_TZ).astimezone(timezone.utc)

    # Brazilian date + time (DD/MM/YYYY HH:MM) -> BRT
    if len(value) == 16 and value[2] == "/" and value[5] == "/" and value[10] == " " and value[13] == ":":
        try:
            parsed_br = datetime.strptime(value, "%d/%m/%Y %H:%M")
        except ValueError:
            return None
        return parsed_br.replace(tzinfo=BRT_TZ).astimezone(timezone.utc)

    # Full ISO datetime (supports trailing Z)
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed_iso = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed_iso.tzinfo is None:
        parsed_iso = parsed_iso.replace(tzinfo=BRT_TZ)
    return parsed_iso.astimezone(timezone.utc)


def is_before_cancellation_deadline(
    event_config: EventConfig,
    now: datetime | None = None,
) -> bool:
    """Return True if current time is before or at event_config.cancellation_deadline."""
    cutoff = _parse_cancellation_deadline(event_config.cancellation_deadline)
    if cutoff is None:
        return True
    current = as_utc(now) if now is not None else utcnow()
    return current <= cutoff


def is_order_within_refund_days(
    order: Order,
    event_config: EventConfig,
    now: datetime | None = None,
) -> bool:
    """Return True if current time is within event_config.refund_days of Pix confirmation."""
    days = int(event_config.refund_days)
    if days <= 0:
        return False
    current = as_utc(now) if now is not None else utcnow()
    paid_at = get_order_paid_at(order)
    return current <= paid_at + timedelta(days=days)


def compute_ticket_refund_amount(order: Order) -> Decimal:
    """Compute per-ticket refund amount strictly from the original paid order total."""
    qty = max(1, int(order.quantity))
    total = Decimal(str(order.total_amount))
    return (total / Decimal(qty)).quantize(Decimal("0.01"))


@dataclass(frozen=True)
class TicketCancelItem:
    ticket: Ticket
    order: Order
    unit_amount: Decimal
    paid_at: datetime
    within_refund_days: bool
    eligible: bool
    ineligible_reason: IneligibleReason | None


@dataclass(frozen=True)
class CancellationOverview:
    eligible_items: list[TicketCancelItem]
    all_paid_order_items: list[TicketCancelItem]
    has_any_paid_ticket: bool
    deadline_open: bool
    unavailable_reason: str | None


def list_user_cancellable_items(
    db: Session,
    user_id: int,
    event_config: EventConfig,
    now: datetime | None = None,
) -> CancellationOverview:
    """Load paid orders for a user and classify each ticket for cancellation eligibility."""
    current = as_utc(now) if now is not None else utcnow()
    deadline_open = is_before_cancellation_deadline(event_config, now=current)

    orders = db.scalars(
        select(Order)
        .options(
            selectinload(Order.payments),
            selectinload(Order.tickets).selectinload(Ticket.refunds),
        )
        .where(Order.user_id == user_id, Order.status == "paid")
        .order_by(Order.created_at.desc(), Order.id.desc())
    ).all()

    eligible_items: list[TicketCancelItem] = []
    all_paid_order_items: list[TicketCancelItem] = []
    has_any_paid_ticket = False
    has_used_ticket = False
    has_refunded_ticket = False
    has_expired_window_paid_ticket = False

    for order in orders:
        unit_amount = compute_ticket_refund_amount(order)
        paid_at = get_order_paid_at(order)
        within_days = is_order_within_refund_days(order, event_config, now=current)

        for ticket in sorted(order.tickets, key=lambda t: t.id):
            if ticket.status == "paid":
                has_any_paid_ticket = True
                if deadline_open and within_days:
                    item = TicketCancelItem(
                        ticket=ticket,
                        order=order,
                        unit_amount=unit_amount,
                        paid_at=paid_at,
                        within_refund_days=within_days,
                        eligible=True,
                        ineligible_reason=None,
                    )
                    eligible_items.append(item)
                else:
                    has_expired_window_paid_ticket = True
                    item = TicketCancelItem(
                        ticket=ticket,
                        order=order,
                        unit_amount=unit_amount,
                        paid_at=paid_at,
                        within_refund_days=within_days,
                        eligible=False,
                        ineligible_reason="deadline",
                    )
                all_paid_order_items.append(item)
            elif ticket.status == "used":
                has_used_ticket = True
                all_paid_order_items.append(
                    TicketCancelItem(
                        ticket=ticket,
                        order=order,
                        unit_amount=unit_amount,
                        paid_at=paid_at,
                        within_refund_days=within_days,
                        eligible=False,
                        ineligible_reason="used",
                    )
                )
            elif ticket.status == "refunded":
                has_refunded_ticket = True
                all_paid_order_items.append(
                    TicketCancelItem(
                        ticket=ticket,
                        order=order,
                        unit_amount=unit_amount,
                        paid_at=paid_at,
                        within_refund_days=within_days,
                        eligible=False,
                        ineligible_reason="refunded",
                    )
                )

    unavailable_reason: str | None = None
    if not eligible_items:
        if not deadline_open and has_any_paid_ticket:
            unavailable_reason = (
                f"O prazo limite de cancelamento do evento ({event_config.cancellation_deadline}) "
                "já foi encerrado."
            )
        elif has_expired_window_paid_ticket:
            unavailable_reason = (
                f"O prazo de {event_config.refund_days} dias após a confirmação do pagamento "
                "para cancelamento já expirou."
            )
        elif has_used_ticket and not has_any_paid_ticket:
            unavailable_reason = (
                "Seus ingressos já foram utilizados na portaria e não podem mais ser reembolsados."
            )
        elif has_refunded_ticket and not has_any_paid_ticket:
            unavailable_reason = "Todos os seus ingressos pagos já foram cancelados e reembolsados."
        else:
            unavailable_reason = "Você não possui ingressos ativos elegíveis para cancelamento."

    return CancellationOverview(
        eligible_items=eligible_items,
        all_paid_order_items=all_paid_order_items,
        has_any_paid_ticket=has_any_paid_ticket,
        deadline_open=deadline_open,
        unavailable_reason=unavailable_reason,
    )


@dataclass
class RefundBatchResult:
    approved_refunds: list[Refund] = field(default_factory=list)
    refunded_tickets: list[Ticket] = field(default_factory=list)
    failed_tickets: list[Ticket] = field(default_factory=list)
    conflict_tickets: list[Ticket] = field(default_factory=list)
    error_message: str | None = None

    @property
    def total_refunded_amount(self) -> Decimal:
        return sum((Decimal(str(r.amount)) for r in self.approved_refunds), Decimal("0.00"))


def _order_approved_refunds_sum(db: Session, order_id: int) -> Decimal:
    total = db.scalar(
        select(func.coalesce(func.sum(Refund.amount), 0))
        .join(Ticket, Ticket.id == Refund.ticket_id)
        .where(Ticket.order_id == order_id, Refund.status == "approved")
    )
    return Decimal(str(total or 0)).quantize(Decimal("0.01"))


def request_tickets_refund(
    db: Session,
    user: User,
    ticket_ids: list[int],
    event_config: EventConfig,
    provider: PaymentProvider,
    *,
    force_fail: bool = False,
    now: datetime | None = None,
) -> RefundBatchResult:
    """Validate and process individual refunds for the selected tickets (RF30-RF36)."""
    current = as_utc(now) if now is not None else utcnow()
    result = RefundBatchResult()

    if not ticket_ids:
        result.error_message = "Selecione ao menos um ingresso para cancelar."
        return result

    unique_ids = list(dict.fromkeys(ticket_ids))
    tickets = db.scalars(
        select(Ticket)
        .options(
            selectinload(Ticket.order).selectinload(Order.payments),
            selectinload(Ticket.refunds),
        )
        .where(Ticket.id.in_(unique_ids))
        .order_by(Ticket.id.asc())
    ).all()

    if len(tickets) != len(unique_ids):
        result.error_message = "Um ou mais ingressos selecionados não foram encontrados."
        return result

    deadline_open = is_before_cancellation_deadline(event_config, now=current)

    for ticket in tickets:
        order = ticket.order
        if order.user_id != user.id:
            result.error_message = "Um ou mais ingressos não pertencem à sua conta."
            return result
        if order.status != "paid":
            result.error_message = "Somente ingressos de pedidos pagos podem ser reembolsados."
            return result
        if ticket.status == "used":
            result.error_message = (
                f"O ingresso {ticket.short_code} já foi utilizado e não pode ser reembolsado."
            )
            return result
        if ticket.status == "refunded":
            result.error_message = f"O ingresso {ticket.short_code} já foi reembolsado."
            return result
        if ticket.status != "paid":
            result.error_message = (
                f"O ingresso {ticket.short_code} não está ativo para cancelamento."
            )
            return result
        if not deadline_open:
            result.error_message = (
                f"O prazo limite de cancelamento ({event_config.cancellation_deadline}) "
                "já foi encerrado."
            )
            return result
        if not is_order_within_refund_days(order, event_config, now=current):
            result.error_message = (
                f"O prazo de {event_config.refund_days} dias após o pagamento já expirou "
                f"para o ingresso {ticket.short_code}."
            )
            return result

    for ticket in tickets:
        order = ticket.order
        paid_payment = get_order_paid_payment(order)
        if paid_payment is None or not paid_payment.mp_payment_id:
            unit_amount = compute_ticket_refund_amount(order)
            failed_row = Refund(
                ticket_id=ticket.id,
                mp_refund_id=None,
                amount=unit_amount,
                source="cliente",
                status="failed",
            )
            db.add(failed_row)
            db.commit()
            result.failed_tickets.append(ticket)
            result.error_message = (
                "Não encontramos o pagamento Pix confirmado para processar o reembolso."
            )
            continue

        unit_amount = compute_ticket_refund_amount(order)
        already_refunded = _order_approved_refunds_sum(db, order.id)
        order_total = Decimal(str(order.total_amount)).quantize(Decimal("0.01"))
        remaining_cap = order_total - already_refunded
        if remaining_cap <= Decimal("0.00"):
            result.conflict_tickets.append(ticket)
            result.error_message = (
                "O limite total de reembolso deste pedido já foi atingido."
            )
            continue
        if unit_amount > remaining_cap:
            unit_amount = remaining_cap

        provider_refund_id: str | None = None
        approved_amount = unit_amount
        provider_ok = False

        if not force_fail:
            try:
                refund_res = provider.refund_payment(paid_payment.mp_payment_id, unit_amount)
                if refund_res.status == "approved":
                    provider_ok = True
                    provider_refund_id = refund_res.provider_refund_id or None
                    approved_amount = Decimal(str(refund_res.amount)).quantize(Decimal("0.01"))
                    if approved_amount > remaining_cap:
                        approved_amount = remaining_cap
            except Exception:
                logger.exception(
                    "Refund provider error for ticket_id=%s order_id=%s",
                    ticket.id,
                    order.id,
                )
                provider_ok = False

        if not provider_ok:
            failed_row = Refund(
                ticket_id=ticket.id,
                mp_refund_id=None,
                amount=unit_amount,
                source="cliente",
                status="failed",
            )
            db.add(failed_row)
            db.commit()
            result.failed_tickets.append(ticket)
            continue

        # Atomic state transition prevents refunding a ticket validated concurrently at the gate.
        update_stmt = (
            update(Ticket)
            .where(Ticket.id == ticket.id, Ticket.status == "paid")
            .values(status="refunded", refunded_at=current)
        )
        upd_res = db.execute(update_stmt)
        if upd_res.rowcount == 1:
            approved_row = Refund(
                ticket_id=ticket.id,
                mp_refund_id=provider_refund_id,
                amount=approved_amount,
                source="cliente",
                status="approved",
            )
            db.add(approved_row)
            db.commit()
            db.refresh(ticket)
            db.refresh(approved_row)
            result.approved_refunds.append(approved_row)
            result.refunded_tickets.append(ticket)
        else:
            db.rollback()
            db.refresh(ticket)
            result.conflict_tickets.append(ticket)
            logger.warning(
                "Refund conflict for ticket_id=%s (current status=%s)",
                ticket.id,
                ticket.status,
            )

    if result.failed_tickets and not result.error_message:
        result.error_message = (
            "Não foi possível concluir o reembolso no provedor de pagamento."
        )
    elif result.conflict_tickets and not result.error_message:
        result.error_message = (
            "Um ou mais ingressos mudaram de status durante o cancelamento "
            "(ex.: validados na portaria)."
        )

    return result


@dataclass(frozen=True)
class AdminManualRefundResult:
    ok: bool
    refund: Refund | None
    ticket: Ticket | None
    error_message: str | None = None


def admin_manual_ticket_refund(
    db: Session,
    ticket_id: int,
    provider: PaymentProvider,
    *,
    force_fail: bool = False,
    now: datetime | None = None,
) -> AdminManualRefundResult:
    """Process an exceptional manual refund from /admin bypassing deadline rules (RF40)."""
    current = as_utc(now) if now is not None else utcnow()
    ticket = db.scalar(
        select(Ticket)
        .options(
            selectinload(Ticket.order).selectinload(Order.payments),
            selectinload(Ticket.refunds),
        )
        .where(Ticket.id == ticket_id)
    )
    if ticket is None:
        return AdminManualRefundResult(
            ok=False,
            refund=None,
            ticket=None,
            error_message="Ingresso não encontrado.",
        )

    order = ticket.order
    if order.status != "paid":
        return AdminManualRefundResult(
            ok=False,
            refund=None,
            ticket=ticket,
            error_message="Somente ingressos de pedidos pagos podem ser reembolsados manualmente.",
        )
    if ticket.status == "used":
        return AdminManualRefundResult(
            ok=False,
            refund=None,
            ticket=ticket,
            error_message=f"O ingresso {ticket.short_code} já foi utilizado na portaria.",
        )
    if ticket.status == "refunded":
        return AdminManualRefundResult(
            ok=False,
            refund=None,
            ticket=ticket,
            error_message=f"O ingresso {ticket.short_code} já foi reembolsado.",
        )
    if ticket.status != "paid":
        return AdminManualRefundResult(
            ok=False,
            refund=None,
            ticket=ticket,
            error_message=f"O ingresso {ticket.short_code} não está ativo (status: {ticket.status}).",
        )

    unit_amount = compute_ticket_refund_amount(order)
    already_refunded = _order_approved_refunds_sum(db, order.id)
    order_total = Decimal(str(order.total_amount)).quantize(Decimal("0.01"))
    remaining_cap = order_total - already_refunded
    if remaining_cap <= Decimal("0.00"):
        return AdminManualRefundResult(
            ok=False,
            refund=None,
            ticket=ticket,
            error_message="O limite total de reembolso deste pedido já foi atingido.",
        )
    if unit_amount > remaining_cap:
        unit_amount = remaining_cap

    paid_payment = get_order_paid_payment(order)
    if paid_payment is None or not paid_payment.mp_payment_id:
        failed_row = Refund(
            ticket_id=ticket.id,
            mp_refund_id=None,
            amount=unit_amount,
            source="admin",
            status="failed",
        )
        db.add(failed_row)
        db.commit()
        db.refresh(failed_row)
        return AdminManualRefundResult(
            ok=False,
            refund=failed_row,
            ticket=ticket,
            error_message="Não encontramos o pagamento Pix confirmado para processar o estorno.",
        )

    provider_refund_id: str | None = None
    approved_amount = unit_amount
    provider_ok = False

    if not force_fail:
        try:
            refund_res = provider.refund_payment(paid_payment.mp_payment_id, unit_amount)
            if refund_res.status == "approved":
                provider_ok = True
                provider_refund_id = refund_res.provider_refund_id or None
                approved_amount = Decimal(str(refund_res.amount)).quantize(Decimal("0.01"))
                if approved_amount > remaining_cap:
                    approved_amount = remaining_cap
        except Exception:
            logger.exception(
                "Admin manual refund provider error for ticket_id=%s order_id=%s",
                ticket.id,
                order.id,
            )
            provider_ok = False

    if not provider_ok:
        failed_row = Refund(
            ticket_id=ticket.id,
            mp_refund_id=None,
            amount=unit_amount,
            source="admin",
            status="failed",
        )
        db.add(failed_row)
        db.commit()
        db.refresh(failed_row)
        return AdminManualRefundResult(
            ok=False,
            refund=failed_row,
            ticket=ticket,
            error_message=(
                f"O provedor de pagamento recusou ou falhou ao estornar {ticket.short_code}. "
                "O ingresso permanece válido."
            ),
        )

    upd_res = db.execute(
        update(Ticket)
        .where(Ticket.id == ticket.id, Ticket.status == "paid")
        .values(status="refunded", refunded_at=current)
    )
    if upd_res.rowcount == 1:
        approved_row = Refund(
            ticket_id=ticket.id,
            mp_refund_id=provider_refund_id,
            amount=approved_amount,
            source="admin",
            status="approved",
        )
        db.add(approved_row)
        db.commit()
        db.refresh(ticket)
        db.refresh(approved_row)
        return AdminManualRefundResult(
            ok=True,
            refund=approved_row,
            ticket=ticket,
        )

    db.rollback()
    db.refresh(ticket)
    return AdminManualRefundResult(
        ok=False,
        refund=None,
        ticket=ticket,
        error_message=(
            f"O ingresso {ticket.short_code} mudou de status durante o reembolso "
            f"(status atual: {ticket.status})."
        ),
    )
