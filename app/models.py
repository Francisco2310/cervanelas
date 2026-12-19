"""Database ORM models covering all 9 tables specified in PRD §9."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    cpf: Mapped[str] = mapped_column(String(14), unique=True, index=True, nullable=False)
    birth_date: Mapped[date] = mapped_column(Date, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    terms_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1.0")
    terms_accepted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    orders: Mapped[list["Order"]] = relationship(back_populates="user")
    reset_tokens: Mapped[list["PasswordResetToken"]] = relationship(back_populates="user")


class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    user: Mapped["User"] = relationship(back_populates="reset_tokens")


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    user: Mapped["User"] = relationship(back_populates="orders")
    payments: Mapped[list["Payment"]] = relationship(back_populates="order")
    tickets: Mapped[list["Ticket"]] = relationship(back_populates="order")


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    mp_payment_id: Mapped[str | None] = mapped_column(String(128), unique=True, index=True, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending", index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    pix_qr_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    pix_copy_paste: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    order: Mapped["Order"] = relationship(back_populates="payments")


class Ticket(Base):
    __tablename__ = "tickets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    token: Mapped[str] = mapped_column(String(96), unique=True, index=True, nullable=False)
    short_code: Mapped[str] = mapped_column(String(24), unique=True, index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending", index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    order: Mapped["Order"] = relationship(back_populates="tickets")
    refunds: Mapped[list["Refund"]] = relationship(back_populates="ticket")
    validations: Mapped[list["Validation"]] = relationship(back_populates="ticket")


class Refund(Base):
    __tablename__ = "refunds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id", ondelete="RESTRICT"), nullable=False, index=True)
    mp_refund_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="cliente")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="requested")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    ticket: Mapped["Ticket"] = relationship(back_populates="refunds")


class Validation(Base):
    __tablename__ = "validations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[int | None] = mapped_column(
        ForeignKey("tickets.id", ondelete="SET NULL"), nullable=True, index=True
    )
    token_or_code: Mapped[str] = mapped_column(String(96), nullable=False, index=True)
    result: Mapped[str] = mapped_column(String(16), nullable=False)  # ok | used | invalid
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    device: Mapped[str | None] = mapped_column(String(160), nullable=True)

    ticket: Mapped["Ticket | None"] = relationship(back_populates="validations")


class EventConfig(Base):
    __tablename__ = "event_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    event_name: Mapped[str] = mapped_column(String(120), nullable=False, default="Cervanelas")
    republic_name: Mapped[str] = mapped_column(
        String(120), nullable=False, default="República Só Kanelas"
    )
    event_date: Mapped[str] = mapped_column(String(64), nullable=False, default="{{data_evento}}")
    start_time: Mapped[str] = mapped_column(String(64), nullable=False, default="{{hora_inicio}}")
    venue: Mapped[str] = mapped_column(String(160), nullable=False, default="{{local}}")
    address: Mapped[str] = mapped_column(String(255), nullable=False, default="{{endereco}}")
    map_url: Mapped[str] = mapped_column(String(500), nullable=False, default="{{link_mapa}}")
    price_amount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("85.00")
    )
    price_label: Mapped[str] = mapped_column(
        String(64), nullable=False, default="{{preco_ingresso}}"
    )
    refund_days: Mapped[int] = mapped_column(Integer, nullable=False, default=7)
    cancellation_deadline: Mapped[str] = mapped_column(
        String(64), nullable=False, default="{{limite_cancelamento}}"
    )
    sales_end: Mapped[str] = mapped_column(
        String(64), nullable=False, default="{{fim_das_vendas}}"
    )
    refund_eta: Mapped[str] = mapped_column(
        String(64), nullable=False, default="{{prazo_estorno}}"
    )
    pix_expiration_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=15)
    pin_hash: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    pin_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    admin_user: Mapped[str] = mapped_column(String(64), nullable=False, default="admin")
    admin_password_hash: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    support_contact: Mapped[str] = mapped_column(
        String(160), nullable=False, default="{{contato_suporte}}"
    )
    instagram: Mapped[str] = mapped_column(String(160), nullable=False, default="{{instagram}}")


class ContentEntry(Base):
    __tablename__ = "content"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
