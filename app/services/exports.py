"""CSV and printable PDF exports of valid paid tickets (RF41)."""

from __future__ import annotations

import csv
import io
from datetime import datetime
from decimal import Decimal

from fpdf import FPDF
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import Settings
from app.models import EventConfig, Order, Ticket, utcnow
from app.services.orders import BRT_TZ, as_utc, format_brl
from app.services.refunds import compute_ticket_refund_amount, get_order_paid_payment
from app.services.validators import format_cpf


def _format_brt(dt: datetime | None) -> str:
    if dt is None:
        return "-"
    return as_utc(dt).astimezone(BRT_TZ).strftime("%d/%m/%Y %H:%M")


def _pdf_safe_text(value: object) -> str:
    """Convert text cleanly to cp1252 so built-in PDF fonts never crash on emojis."""
    text = str(value or "")
    replacements = {
        "•": "-",
        "—": "-",
        "–": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u00a0": " ",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    return text.encode("cp1252", errors="replace").decode("cp1252")


def query_valid_paid_tickets(db: Session) -> list[Ticket]:
    """Return all currently valid paid tickets ordered by short code."""
    stmt = (
        select(Ticket)
        .options(
            selectinload(Ticket.order).selectinload(Order.user),
            selectinload(Ticket.order).selectinload(Order.payments),
        )
        .where(Ticket.status == "paid")
        .order_by(Ticket.short_code.asc())
    )
    return list(db.scalars(stmt).all())


def generate_valid_tickets_csv(db: Session) -> bytes:
    """Generate a UTF-8 BOM CSV listing all valid paid tickets for contingency check-in."""
    tickets = query_valid_paid_tickets(db)
    event_config = db.get(EventConfig, 1)
    event_name = event_config.event_name if event_config else "Cervanelas"

    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer, delimiter=",", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(
        [
            "codigo_curto",
            "evento",
            "pedido_id",
            "comprador_nome",
            "comprador_email",
            "comprador_cpf",
            "valor_unitario",
            "pago_em_brt",
            "checkin_manual",
        ]
    )

    for ticket in tickets:
        order = ticket.order
        user = order.user
        paid_payment = get_order_paid_payment(order)
        paid_at_str = _format_brt(paid_payment.updated_at if paid_payment else order.created_at)
        unit_amount: Decimal = compute_ticket_refund_amount(order)
        writer.writerow(
            [
                ticket.short_code,
                event_name,
                order.id,
                user.name,
                user.email,
                format_cpf(user.cpf),
                format_brl(unit_amount),
                paid_at_str,
                "",
            ]
        )

    return buffer.getvalue().encode("utf-8")


class _ValidTicketsPDF(FPDF):
    def __init__(self, event_name: str, generated_at_brt: str) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self.event_name = _pdf_safe_text(event_name)
        self.generated_at_brt = _pdf_safe_text(generated_at_brt)
        self.alias_nb_pages()
        self.set_margins(12, 12, 12)
        self.set_auto_page_break(auto=True, margin=16)

    def footer(self) -> None:
        self.set_y(-12)
        self.set_draw_color(200, 200, 200)
        self.line(12, self.get_y(), 198, self.get_y())
        self.ln(2)
        self.set_font("Helvetica", size=8)
        self.set_text_color(100, 100, 100)
        self.cell(
            120,
            5,
            _pdf_safe_text(f"{self.event_name} - Gerado em {self.generated_at_brt} (UTC-3)"),
            align="L",
        )
        self.cell(
            0,
            5,
            _pdf_safe_text(f"Página {self.page_no()} de {{nb}}"),
            align="R",
        )


def _draw_table_header(pdf: FPDF) -> None:
    pdf.set_fill_color(127, 14, 29)  # #7F0E1D
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", style="B", size=9)
    pdf.cell(10, 8, "[ ]", border=1, align="C", fill=True)
    pdf.cell(38, 8, _pdf_safe_text("Código"), border=1, align="L", fill=True)
    pdf.cell(20, 8, "Pedido", border=1, align="C", fill=True)
    pdf.cell(82, 8, "Comprador (ref.)", border=1, align="L", fill=True)
    pdf.cell(36, 8, "Pago em (BRT)", border=1, align="C", fill=True)
    pdf.ln()


def generate_valid_tickets_pdf(
    db: Session,
    event_config: EventConfig,
    settings: Settings,
) -> bytes:
    """Generate a printable A4 portrait PDF of valid paid tickets with crest and wine collar stripe."""
    tickets = query_valid_paid_tickets(db)
    generated_at_brt = _format_brt(utcnow())

    pdf = _ValidTicketsPDF(event_config.event_name, generated_at_brt)
    pdf.add_page()

    # Double wine collar stripe
    pdf.set_fill_color(127, 14, 29)
    pdf.rect(12, 10, 186, 2.2, style="F")
    pdf.set_fill_color(255, 255, 255)
    pdf.rect(12, 12.2, 186, 1.0, style="F")
    pdf.set_fill_color(127, 14, 29)
    pdf.rect(12, 13.2, 186, 1.4, style="F")

    pdf.set_y(18)

    logo_path = settings.brand_mark_png_path
    text_x = 12
    if logo_path.exists():
        pdf.image(str(logo_path), x=12, y=18, w=18, h=18)
        text_x = 34

    pdf.set_xy(text_x, 18)
    pdf.set_text_color(127, 14, 29)
    pdf.set_font("Helvetica", style="B", size=14)
    pdf.cell(
        0,
        7,
        _pdf_safe_text(f"{event_config.republic_name} - {event_config.event_name}"),
        new_x="LMARGIN",
        new_y="NEXT",
    )

    pdf.set_x(text_x)
    pdf.set_text_color(20, 17, 18)
    pdf.set_font("Helvetica", style="B", size=10)
    pdf.cell(
        0,
        5.5,
        _pdf_safe_text("Lista de Contingência - Ingressos Válidos Pagos"),
        new_x="LMARGIN",
        new_y="NEXT",
    )

    pdf.set_x(text_x)
    pdf.set_text_color(80, 72, 74)
    pdf.set_font("Helvetica", size=9)
    pdf.cell(
        0,
        5,
        _pdf_safe_text(
            f"Data: {event_config.event_date} | Início: {event_config.start_time} | "
            f"Local: {event_config.venue}"
        ),
        new_x="LMARGIN",
        new_y="NEXT",
    )

    pdf.set_y(40)
    pdf.set_fill_color(246, 241, 241)
    pdf.set_draw_color(216, 200, 202)
    pdf.set_text_color(20, 17, 18)
    pdf.set_font("Helvetica", style="B", size=9)
    pdf.cell(
        93,
        8,
        _pdf_safe_text(f"Total de ingressos válidos: {len(tickets)}"),
        border=1,
        align="L",
        fill=True,
    )
    pdf.set_font("Helvetica", size=9)
    pdf.cell(
        93,
        8,
        _pdf_safe_text(f"Gerado em: {generated_at_brt} (UTC-3)"),
        border=1,
        align="R",
        fill=True,
    )
    pdf.ln(10)

    pdf.set_font("Helvetica", style="I", size=8)
    pdf.set_text_color(127, 14, 29)
    pdf.cell(
        0,
        5,
        _pdf_safe_text(
            "Evento proibido para menores de 18 anos. Confira documento oficial com foto na entrada."
        ),
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.ln(2)

    _draw_table_header(pdf)

    if not tickets:
        pdf.set_text_color(80, 72, 74)
        pdf.set_font("Helvetica", size=9)
        pdf.cell(
            186,
            10,
            _pdf_safe_text("Nenhum ingresso válido pago encontrado no momento."),
            border=1,
            align="C",
        )
        pdf.ln()
    else:
        for idx, ticket in enumerate(tickets):
            if pdf.get_y() > 268:
                pdf.add_page()
                _draw_table_header(pdf)

            order = ticket.order
            user = order.user
            paid_payment = get_order_paid_payment(order)
            paid_at_str = _format_brt(
                paid_payment.updated_at if paid_payment else order.created_at
            )
            buyer_name = _pdf_safe_text(user.name)
            if len(buyer_name) > 42:
                buyer_name = buyer_name[:39] + "..."

            fill = idx % 2 == 1
            if fill:
                pdf.set_fill_color(249, 246, 246)
            else:
                pdf.set_fill_color(255, 255, 255)

            pdf.set_text_color(20, 17, 18)
            pdf.set_font("Helvetica", size=9)
            pdf.cell(10, 7, "[ ]", border=1, align="C", fill=fill)
            pdf.set_font("Courier", style="B", size=9)
            pdf.cell(38, 7, _pdf_safe_text(ticket.short_code), border=1, align="L", fill=fill)
            pdf.set_font("Helvetica", size=9)
            pdf.cell(20, 7, f"#{order.id}", border=1, align="C", fill=fill)
            pdf.cell(82, 7, buyer_name, border=1, align="L", fill=fill)
            pdf.cell(36, 7, _pdf_safe_text(paid_at_str), border=1, align="C", fill=fill)
            pdf.ln()

    return bytes(pdf.output())
