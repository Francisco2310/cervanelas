"""Event readiness checker for /admin/checklist and scripts/preflight_check.py."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import APP_DIR, Settings
from app.models import ContentEntry, EventConfig
from app.services.security import verify_password

Status = Literal["ok", "warn", "blocker"]

PLACEHOLDER_RE = re.compile(r"\{\{[^}]+\}\}")
LEGAL_DIR = APP_DIR / "content" / "legal"

# Placeholders found inside EventConfig that represent public event data.
_EVENT_CONFIG_PLACEHOLDER_FIELDS: tuple[tuple[str, str], ...] = (
    ("event_date", "Data do evento"),
    ("start_time", "Horário de início"),
    ("venue", "Local"),
    ("address", "Endereço"),
    ("map_url", "Link do mapa"),
    ("price_label", "Rótulo do preço"),
    ("cancellation_deadline", "Limite de cancelamento"),
    ("sales_end", "Fim das vendas"),
    ("refund_eta", "Prazo de estorno"),
    ("support_contact", "Contato de suporte"),
    ("instagram", "Instagram"),
)

# Legal templates use these dynamic placeholders resolved at render time from EventConfig.
_DYNAMIC_LEGAL_TOKENS = frozenset(
    {
        "{{data_evento}}",
        "{{hora_inicio}}",
        "{{local}}",
        "{{endereco}}",
        "{{link_mapa}}",
        "{{preco_ingresso}}",
        "{{prazo_reembolso_dias}}",
        "{{limite_cancelamento}}",
        "{{fim_das_vendas}}",
        "{{prazo_estorno}}",
        "{{contato_suporte}}",
        "{{instagram}}",
        "{{nome_evento}}",
        "{{nome_republica}}",
        "{{republica}}",
        "{{termos_versao}}",
    }
)


def _extract_placeholders_from_value(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, str):
        found.update(PLACEHOLDER_RE.findall(value))
    elif isinstance(value, dict):
        for item in value.values():
            found.update(_extract_placeholders_from_value(item))
    elif isinstance(value, list):
        for item in value:
            found.update(_extract_placeholders_from_value(item))
    return found


def _make_item(
    category: str,
    label: str,
    status: Status,
    detail: str,
    action_href: str | None = None,
) -> dict[str, Any]:
    return {
        "category": category,
        "label": label,
        "status": status,
        "detail": detail,
        "action_href": action_href,
    }


def _find_static_legal_placeholders() -> list[str]:
    """Return non-dynamic {{...}} tokens still present verbatim in legal markdown files."""
    unresolved: set[str] = set()
    if not LEGAL_DIR.exists():
        return []
    for md_file in sorted(LEGAL_DIR.glob("*.md")):
        text = md_file.read_text(encoding="utf-8")
        for token in PLACEHOLDER_RE.findall(text):
            if token not in _DYNAMIC_LEGAL_TOKENS:
                unresolved.add(f"{md_file.name}: {token}")
    return sorted(unresolved)


def build_event_readiness_report(
    db: Session,
    settings: Settings,
    config: EventConfig | None = None,
) -> dict[str, Any]:
    """Build a secret-free readiness report covering infra, providers, placeholders, and gate."""
    cfg = config or db.get(EventConfig, 1)
    items: list[dict[str, Any]] = []
    pending_placeholders: list[str] = []

    # 1. Ambiente & HTTPS
    base_url = (settings.base_url or "").strip()
    is_https = base_url.startswith("https://")
    if settings.app_env == "prod":
        items.append(
            _make_item(
                "Ambiente",
                "Modo de execução (APP_ENV)",
                "ok",
                "APP_ENV=prod ativo. Simuladores de desenvolvimento estão bloqueados.",
            )
        )
    else:
        items.append(
            _make_item(
                "Ambiente",
                "Modo de execução (APP_ENV)",
                "warn",
                f"APP_ENV={settings.app_env}. Em produção oficial, altere para APP_ENV=prod.",
            )
        )

    if is_https:
        items.append(
            _make_item(
                "Ambiente",
                "URL pública HTTPS (BASE_URL)",
                "ok",
                f"Configurado com HTTPS ({base_url}).",
            )
        )
    else:
        items.append(
            _make_item(
                "Ambiente",
                "URL pública HTTPS (BASE_URL)",
                "blocker" if settings.app_env == "prod" else "warn",
                "BASE_URL não usa HTTPS. A câmera do leitor de QR na portaria exige HTTPS.",
            )
        )

    # 2. SECRET_KEY
    secret_key = (settings.secret_key or "").strip()
    if secret_key and secret_key != "troque-esta-chave" and len(secret_key) >= 24:
        items.append(
            _make_item(
                "Segurança",
                "SECRET_KEY configurada",
                "ok",
                "Chave de assinatura definida com comprimento adequado (valor oculto).",
            )
        )
    else:
        items.append(
            _make_item(
                "Segurança",
                "SECRET_KEY configurada",
                "blocker",
                "Defina uma SECRET_KEY aleatória com pelo menos 24 caracteres.",
            )
        )

    # 3. Pagamentos & Webhook
    if settings.payment_provider == "mercadopago":
        has_token = bool((settings.mp_access_token or "").strip())
        has_wh = bool((settings.mp_webhook_secret or "").strip())
        if has_token and has_wh:
            items.append(
                _make_item(
                    "Pagamentos",
                    "Mercado Pago (Orders API)",
                    "ok",
                    f"Provedor mercadopago (modo {settings.mp_api_mode}) com token e assinatura de webhook configurados.",
                )
            )
        else:
            missing = []
            if not has_token:
                missing.append("MP_ACCESS_TOKEN")
            if not has_wh:
                missing.append("MP_WEBHOOK_SECRET")
            items.append(
                _make_item(
                    "Pagamentos",
                    "Mercado Pago (Orders API)",
                    "blocker",
                    f"Variável(is) ausente(s): {', '.join(missing)}.",
                )
            )
    else:
        items.append(
            _make_item(
                "Pagamentos",
                "Provedor de pagamento",
                "blocker" if settings.app_env == "prod" else "warn",
                "PAYMENT_PROVIDER=fake (simulador ativo). Use 'mercadopago' em produção oficial.",
            )
        )

    # 4. E-mail transacional
    if settings.email_provider == "resend":
        if (settings.resend_api_key or "").strip():
            items.append(
                _make_item(
                    "E-mail",
                    "E-mail transacional (Resend)",
                    "ok",
                    "RESEND_API_KEY configurada (valor oculto).",
                )
            )
        else:
            items.append(
                _make_item(
                    "E-mail",
                    "E-mail transacional (Resend)",
                    "blocker",
                    "RESEND_API_KEY não está configurada.",
                )
            )
    elif settings.email_provider == "smtp":
        smtp_ok = bool(
            (settings.smtp_host or "").strip()
            and (settings.smtp_user or "").strip()
            and (settings.smtp_password or "").strip()
        )
        items.append(
            _make_item(
                "E-mail",
                "E-mail transacional (SMTP)",
                "ok" if smtp_ok else "blocker",
                "Credenciais SMTP configuradas (valores ocultos)."
                if smtp_ok
                else "Preencha SMTP_HOST, SMTP_USER e SMTP_PASSWORD.",
            )
        )
    else:
        items.append(
            _make_item(
                "E-mail",
                "E-mail transacional",
                "blocker" if settings.app_env == "prod" else "warn",
                "EMAIL_PROVIDER=console apenas grava no log local. Use 'resend' ou 'smtp' em produção.",
            )
        )

    # 5. Admin e PIN da portaria
    if cfg is not None:
        using_default_admin = bool(cfg.admin_password_hash) and verify_password(
            cfg.admin_password_hash, "admin123456"
        )
        items.append(
            _make_item(
                "Acesso",
                "Senha do painel admin",
                "blocker" if (using_default_admin and settings.app_env == "prod") else ("warn" if using_default_admin else "ok"),
                "Ainda está usando a senha inicial padrão. Altere imediatamente em Senha."
                if using_default_admin
                else "Senha administrativa personalizada configurada.",
                action_href="/admin/senha",
            )
        )

        using_default_pin = bool(cfg.pin_hash) and verify_password(cfg.pin_hash, "123456")
        if not cfg.pin_hash:
            items.append(
                _make_item(
                    "Acesso",
                    "PIN da portaria",
                    "blocker",
                    "Nenhum PIN definido para a portaria.",
                    action_href="/admin/configuracoes",
                )
            )
        elif using_default_pin:
            items.append(
                _make_item(
                    "Acesso",
                    "PIN da portaria",
                    "blocker" if settings.app_env == "prod" else "warn",
                    "PIN da portaria ainda está no padrão inicial (123456). Troque antes do evento.",
                    action_href="/admin/configuracoes",
                )
            )
        else:
            items.append(
                _make_item(
                    "Acesso",
                    "PIN da portaria",
                    "ok",
                    "PIN personalizado configurado para a equipe de portaria.",
                    action_href="/admin/configuracoes",
                )
            )

        # 6. Placeholders em EventConfig
        cfg_placeholders: list[str] = []
        for field_name, field_label in _EVENT_CONFIG_PLACEHOLDER_FIELDS:
            raw_val = str(getattr(cfg, field_name, "") or "")
            matches = PLACEHOLDER_RE.findall(raw_val)
            if matches:
                cfg_placeholders.append(f"{field_label} ({', '.join(matches)})")
                pending_placeholders.extend(matches)

        if cfg_placeholders:
            items.append(
                _make_item(
                    "Conteúdo",
                    "Configurações do evento (placeholders)",
                    "warn",
                    f"Pendente(s): {', '.join(cfg_placeholders)}.",
                    action_href="/admin/configuracoes",
                )
            )
        else:
            items.append(
                _make_item(
                    "Conteúdo",
                    "Configurações do evento (placeholders)",
                    "ok",
                    "Todos os campos de data, local, preço, prazos e contatos foram preenchidos.",
                    action_href="/admin/configuracoes",
                )
            )

    # 7. Placeholders em ContentEntry
    content_placeholders: list[str] = []
    entries = list(db.scalars(select(ContentEntry)).all())
    for entry in entries:
        found = _extract_placeholders_from_value(entry.value)
        if found:
            tokens_sorted = sorted(found)
            content_placeholders.append(f"{entry.key}: {', '.join(tokens_sorted)}")
            pending_placeholders.extend(tokens_sorted)

    if content_placeholders:
        items.append(
            _make_item(
                "Conteúdo",
                "Textos, line-up e fotos (placeholders)",
                "warn",
                f"Pendente(s): {'; '.join(content_placeholders)}.",
                action_href="/admin/conteudo",
            )
        )
    else:
        items.append(
            _make_item(
                "Conteúdo",
                "Textos, line-up e fotos (placeholders)",
                "ok",
                "Nenhum placeholder pendente em conteúdo ou fotos.",
                action_href="/admin/conteudo",
            )
        )

    # 8. Placeholders fixos/não-dinâmicos em app/content/legal/*.md
    legal_pending = _find_static_legal_placeholders()
    if legal_pending:
        pending_placeholders.extend(legal_pending)
        items.append(
            _make_item(
                "Legal",
                "Textos legais revisados",
                "warn",
                f"Placeholder(s) pendente(s) nos arquivos legais: {', '.join(legal_pending)}.",
            )
        )
    else:
        items.append(
            _make_item(
                "Legal",
                "Textos legais revisados",
                "ok",
                "Documentos legais sem placeholders estáticos pendentes (revisar conteúdo jurídico antes do lançamento).",
                action_href="/termos",
            )
        )

    # 9. Preparo operacional do dia do evento
    items.append(
        _make_item(
            "Dia do evento",
            "Exportação de contingência (CSV/PDF)",
            "ok",
            "Exporte a lista de ingressos válidos 2 h antes da abertura como plano B offline.",
            action_href="/admin/exportar",
        )
    )

    blockers_count = sum(1 for item in items if item["status"] == "blocker")
    warnings_count = sum(1 for item in items if item["status"] == "warn")
    ok_count = sum(1 for item in items if item["status"] == "ok")
    webhook_url = f"{base_url.rstrip('/')}/webhooks/pagamentos" if base_url else "/webhooks/pagamentos"

    return {
        "items": items,
        "blockers_count": blockers_count,
        "warnings_count": warnings_count,
        "ok_count": ok_count,
        "pending_placeholders": sorted(set(pending_placeholders)),
        "webhook_url": webhook_url,
    }
