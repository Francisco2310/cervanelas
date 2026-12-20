"""Order creation, ticket code generation, expiration, and payment reconciliation."""

from __future__ import annotations

import logging
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import EventConfig, Order, Payment, Ticket, User, utcnow
from app.services.payments import PaymentProvider, PaymentProviderError, PixChargeRequest

logger = logging.getLogger(__name__)

# Unambiguous uppercase alphanumeric alphabet (excludes I, O, 0, 1).
SHORT_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
BRT_TZ = timezone(timedelta(hours=-3))
MAX_ORDER_QUANTITY = 100


def as_utc(dt: datetime) -> datetime:
    """Ensure datetime is timezone-aware UTC (handles SQLite naive datetimes)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_brl(amount: Decimal | float | int) -> str:
    """Format a monetary amount as Brazilian Real string (e.g. R$ 85,00)."""
    dec = Decimal(str(amount)).quantize(Decimal("0.01"))
    formatted = f"{dec:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"R$ {formatted}"


def is_sales_open(event_config: EventConfig, now: datetime | None = None) -> bool:
    """Return True if ticket sales are currently open according to event_config.sales_end (RF07)."""
    raw = (event_config.sales_end or "").strip()
    if not raw or raw.startswith("{{"):
        return True

    current = as_utc(now) if now is not None else utcnow()

    # Date-only ISO format (YYYY-MM-DD): treat cutoff as 23:59:59 UTC-3.
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        try:
            cutoff_date = date.fromisoformat(raw)
        except ValueError:
            return True
        cutoff_dt = datetime(
            cutoff_date.year,
            cutoff_date.month,
            cutoff_date.day,
            23,
            59,
            59,
            tzinfo=BRT_TZ,
        ).astimezone(timezone.utc)
        return current <= cutoff_dt

    # Brazilian date only (DD/MM/YYYY): treat cutoff as 23:59:59 UTC-3.
    if len(raw) == 10 and raw[2] == "/" and raw[5] == "/":
        try:
            cutoff_date = datetime.strptime(raw, "%d/%m/%Y").date()
        except ValueError:
            return True
        cutoff_dt = datetime(
            cutoff_date.year,
            cutoff_date.month,
            cutoff_date.day,
            23,
            59,
            59,
            tzinfo=BRT_TZ,
        ).astimezone(timezone.utc)
        return current <= cutoff_dt

    # Brazilian date + time (DD/MM/YYYY HH:MM) -> UTC-3.
    if len(raw) == 16 and raw[2] == "/" and raw[5] == "/" and raw[10] == " " and raw[13] == ":":
        try:
            parsed_br = datetime.strptime(raw, "%d/%m/%Y %H:%M")
        except ValueError:
            return True
        return current <= parsed_br.replace(tzinfo=BRT_TZ).astimezone(timezone.utc)

    # Full ISO datetime format.
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return True

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BRT_TZ)
    return current <= parsed.astimezone(timezone.utc)


def generate_ticket_token() -> str:
    """Generate a cryptographically secure, non-sequential ticket token (RF14)."""
    return secrets.token_urlsafe(32)


def generate_short_code() -> str:
    """Generate a random non-sequential short code like SK-ABCD-2345 (RF16)."""
    part1 = "".join(secrets.choice(SHORT_CODE_ALPHABET) for _ in range(4))
    part2 = "".join(secrets.choice(SHORT_CODE_ALPHABET) for _ in range(4))
    return f"SK-{part1}-{part2}"


def generate_unique_short_code(db: Session, max_attempts: int = 20) -> str:
    """Generate a unique short code verified against existing tickets."""
    for _ in range(max_attempts):
        candidate = generate_short_code()
        exists = db.scalar(select(Ticket.id).where(Ticket.short_code == candidate))
        if exists is None:
            return candidate
    raise RuntimeError("Could not generate a unique ticket short code.")


def get_latest_payment(order: Order) -> Payment | None:
    """Return the most recently created Payment associated with an order."""
    if not order.payments:
        return None
    return max(order.payments, key=lambda p: (as_utc(p.created_at), p.id))


def create_pix_order(
    db: Session,
    user: User,
    quantity: int,
    event_config: EventConfig,
    provider: PaymentProvider,
) -> tuple[Order, Payment]:
    """Create a pending Order, N pending Tickets, and a Pix Payment charge."""
    if not is_sales_open(event_config):
        raise ValueError("As vendas online para este evento estão encerradas.")
    if quantity < 1 or quantity > MAX_ORDER_QUANTITY:
        raise ValueError(
            f"A quantidade de ingressos deve estar entre 1 e {MAX_ORDER_QUANTITY} por pedido."
        )

    unit_price = Decimal(str(event_config.price_amount)).quantize(Decimal("0.01"))
    total_amount = (unit_price * quantity).quantize(Decimal("0.01"))
    expires_at = utcnow() + timedelta(minutes=int(event_config.pix_expiration_minutes))

    order = Order(
        user_id=user.id,
        quantity=quantity,
        total_amount=total_amount,
        status="pending",
    )
    db.add(order)
    db.flush()

    for _ in range(quantity):
        db.add(
            Ticket(
                order_id=order.id,
                token=generate_ticket_token(),
                short_code=generate_unique_short_code(db),
                status="pending",
            )
        )

    charge_req = PixChargeRequest(
        order_id=order.id,
        amount=total_amount,
        description=f"{quantity}x Ingresso {event_config.event_name}",
        payer_email=user.email,
        payer_name=user.name,
        payer_cpf=user.cpf,
        expires_at=expires_at,
    )
    try:
        charge = provider.create_pix_charge(charge_req)
    except Exception:
        db.rollback()
        raise

    payment = Payment(
        order_id=order.id,
        mp_payment_id=charge.provider_payment_id,
        status="pending",
        amount=total_amount,
        pix_qr_code=charge.qr_code_data_uri,
        pix_copy_paste=charge.copy_paste_code,
        expires_at=charge.expires_at,
    )
    db.add(payment)
    db.commit()
    db.refresh(order)
    db.refresh(payment)
    return order, payment


def apply_provider_payment_status(
    db: Session,
    mp_payment_id: str,
    provider_status: str,
) -> str:
    """Apply provider payment status idempotently (RF10, RF11)."""
    payment = db.scalar(select(Payment).where(Payment.mp_payment_id == mp_payment_id))
    if payment is None and mp_payment_id:
        payment = db.scalar(
            select(Payment).where(func.upper(Payment.mp_payment_id) == mp_payment_id.upper())
        )
    if payment is None:
        return "not_found"

    order = db.get(Order, payment.order_id)
    if order is None:
        return "not_found"

    # Idempotency guard: already paid order stays paid without duplicating tickets.
    if payment.status == "paid" and order.status == "paid":
        return "already_paid"

    now = utcnow()
    if provider_status == "approved":
        payment.status = "paid"
        payment.updated_at = now
        order.status = "paid"
        tickets = db.scalars(select(Ticket).where(Ticket.order_id == order.id)).all()
        for ticket in tickets:
            if ticket.status in ("pending", "expired"):
                ticket.status = "paid"
        db.commit()
        return "paid"

    if provider_status in ("expired", "cancelled"):
        if order.status == "pending":
            payment.status = "expired"
            payment.updated_at = now
            order.status = "expired"
            tickets = db.scalars(select(Ticket).where(Ticket.order_id == order.id)).all()
            for ticket in tickets:
                if ticket.status == "pending":
                    ticket.status = "expired"
            db.commit()
            return "expired"
        return order.status

    return order.status


def expire_overdue_order_if_needed(
    db: Session,
    order: Order,
    provider: PaymentProvider,
) -> Order:
    """Reconcile an overdue pending order against the provider before expiring it (RF12, RF13)."""
    if order.status != "pending":
        return order

    payment = get_latest_payment(order)
    if payment is None or payment.expires_at is None:
        return order

    if as_utc(payment.expires_at) > utcnow():
        return order

    # Fallback check with provider before marking as expired (RF12).
    if payment.mp_payment_id:
        try:
            remote = provider.get_payment_status(payment.mp_payment_id)
        except PaymentProviderError as exc:
            logger.warning(
                "Could not verify overdue payment %s with provider: %s",
                payment.mp_payment_id,
                exc,
            )
            return order
        if remote.status == "approved":
            apply_provider_payment_status(db, payment.mp_payment_id, "approved")
            db.refresh(order)
            return order
        apply_provider_payment_status(db, payment.mp_payment_id, "expired")
        db.refresh(order)
        return order

    now = utcnow()
    payment.status = "expired"
    payment.updated_at = now
    order.status = "expired"
    for ticket in db.scalars(select(Ticket).where(Ticket.order_id == order.id)).all():
        if ticket.status == "pending":
            ticket.status = "expired"
    db.commit()
    db.refresh(order)
    return order


def reconcile_pending_payments(db: Session, provider: PaymentProvider) -> int:
    """Query provider for all pending payments and reconcile approved/expired ones (RF12)."""
    pending_payments = db.scalars(select(Payment).where(Payment.status == "pending")).all()
    updated = 0
    now = utcnow()
    for payment in pending_payments:
        if not payment.mp_payment_id:
            continue
        try:
            remote = provider.get_payment_status(payment.mp_payment_id)
        except PaymentProviderError as exc:
            logger.warning(
                "Could not reconcile pending payment %s with provider: %s",
                payment.mp_payment_id,
                exc,
            )
            continue
        if remote.status == "approved":
            result = apply_provider_payment_status(db, payment.mp_payment_id, "approved")
            if result == "paid":
                updated += 1
        elif remote.status in ("expired", "cancelled"):
            result = apply_provider_payment_status(db, payment.mp_payment_id, remote.status)
            if result == "expired":
                updated += 1
        elif payment.expires_at is not None and as_utc(payment.expires_at) <= now:
            result = apply_provider_payment_status(db, payment.mp_payment_id, "expired")
            if result == "expired":
                updated += 1
    return updated
