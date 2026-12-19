"""Legal pages router serving Markdown documents with dynamic placeholders (RF46)."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

import markdown
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.config import APP_DIR, Settings
from app.db import get_db
from app.models import EventConfig
from app.web import build_base_context, render_page

router = APIRouter(tags=["legal"])

LEGAL_CONTENT_DIR = APP_DIR / "content" / "legal"
PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")


@dataclass(frozen=True)
class LegalDoc:
    slug: str
    path: str
    title: str
    nav_label: str
    filename: str


LEGAL_DOCS: dict[str, LegalDoc] = {
    "termos": LegalDoc(
        slug="termos",
        path="/termos",
        title="Termos de Uso",
        nav_label="Termos de Uso",
        filename="termos.md",
    ),
    "privacidade": LegalDoc(
        slug="privacidade",
        path="/privacidade",
        title="Política de Privacidade",
        nav_label="Privacidade",
        filename="privacidade.md",
    ),
    "reembolso": LegalDoc(
        slug="reembolso",
        path="/reembolso",
        title="Política de Cancelamento e Reembolso",
        nav_label="Reembolso",
        filename="reembolso.md",
    ),
}


def build_legal_placeholders(event_config: EventConfig, settings: Settings) -> dict[str, str]:
    """Build placeholder map from event_config + settings for legal Markdown files."""
    return {
        "nome_evento": event_config.event_name,
        "republica": event_config.republic_name,
        "data_evento": event_config.event_date,
        "hora_inicio": event_config.start_time,
        "local": event_config.venue,
        "endereco": event_config.address,
        "link_mapa": event_config.map_url,
        "preco_ingresso": event_config.price_label,
        "prazo_reembolso_dias": str(event_config.refund_days),
        "limite_cancelamento": event_config.cancellation_deadline,
        "fim_das_vendas": event_config.sales_end,
        "prazo_estorno": event_config.refund_eta,
        "contato_suporte": event_config.support_contact,
        "instagram": event_config.instagram,
        "termos_versao": settings.terms_version,
    }


def render_legal_markdown(filename: str, placeholders: dict[str, str]) -> str:
    """Load a Markdown legal file, inject escaped placeholders, and convert to HTML."""
    raw = (LEGAL_CONTENT_DIR / filename).read_text(encoding="utf-8")

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in placeholders:
            return html.escape(placeholders[key])
        return match.group(0)

    interpolated = PLACEHOLDER_RE.sub(_replace, raw)
    return markdown.markdown(interpolated, extensions=["extra", "sane_lists"])


def _serve_legal_doc(slug: str, request: Request, db: Session) -> HTMLResponse:
    doc = LEGAL_DOCS[slug]
    ctx = build_base_context(request, db)
    placeholders = build_legal_placeholders(ctx["event_config"], ctx["settings"])
    ctx["doc"] = doc
    ctx["legal_nav"] = list(LEGAL_DOCS.values())
    ctx["legal_html"] = render_legal_markdown(doc.filename, placeholders)
    return render_page(request, "legal/page.html", ctx)


@router.get("/termos", response_class=HTMLResponse)
def legal_terms(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return _serve_legal_doc("termos", request, db)


@router.get("/privacidade", response_class=HTMLResponse)
def legal_privacy(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return _serve_legal_doc("privacidade", request, db)


@router.get("/reembolso", response_class=HTMLResponse)
def legal_refund(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return _serve_legal_doc("reembolso", request, db)
