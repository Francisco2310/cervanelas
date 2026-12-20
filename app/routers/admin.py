"""Admin panel routes (/admin/*) and safe uploaded photo delivery (/uploads/{filename})."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.config import get_settings
from app.db import get_db
from app.models import ContentEntry, EventConfig, Order, Ticket, Validation
from app.seed import DEFAULT_CONTENT_ENTRIES, ensure_seed_data
from app.services.admin import (
    ALLOWED_UPLOAD_SLOTS,
    SAFE_UPLOAD_FILENAME_RE,
    clear_admin_session_cookie,
    get_dashboard_metrics,
    has_valid_admin_session,
    save_uploaded_photo,
    search_admin_tickets,
    set_admin_session_cookie,
)
from app.services.exports import (
    generate_valid_tickets_csv,
    generate_valid_tickets_pdf,
    query_valid_paid_tickets,
)
from app.services.gate import normalize_short_code_input
from app.services.orders import get_latest_payment, reconcile_pending_payments
from app.services.payments import get_payment_provider
from app.services.rate_limit import admin_login_rate_limiter
from app.services.readiness import build_event_readiness_report
from app.services.refunds import admin_manual_ticket_refund, compute_ticket_refund_amount
from app.services.security import hash_password, verify_csrf_token, verify_password
from app.web import build_base_context, get_client_ip, render_page

router = APIRouter()

_UPLOAD_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

_SLOT_PLACEHOLDERS = {
    "hero": "{{foto_hero}}",
    "stage": "{{foto_palco}}",
    "bar": "{{foto_bar}}",
}


def _redirect(url: str, status_code: int = 303) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=status_code)


def _redirect_with_flash(path: str, *, ok: str = "", error: str = "") -> RedirectResponse:
    params: dict[str, str] = {}
    if ok:
        params["ok"] = ok
    if error:
        params["error"] = error
    if params:
        return _redirect(f"{path}?{urlencode(params)}")
    return _redirect(path)


def _require_admin_html(request: Request, db: Session) -> tuple[EventConfig, RedirectResponse | None]:
    settings = get_settings()
    config = ensure_seed_data(db)
    if not has_valid_admin_session(request, config, settings):
        return config, _redirect("/admin/entrar")
    return config, None


def _ensure_csrf(request: Request, csrf_token: str) -> None:
    settings = get_settings()
    if not verify_csrf_token(request.cookies.get(settings.csrf_cookie_name), csrf_token):
        raise HTTPException(status_code=403, detail="Token de segurança (CSRF) inválido.")


def _parse_brl_decimal(raw: str) -> Decimal:
    cleaned = (raw or "").strip().replace("R$", "").replace(" ", "")
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        dec = Decimal(cleaned).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Preço do ingresso inválido.") from exc
    if dec <= Decimal("0.00"):
        raise ValueError("O preço do ingresso deve ser maior que zero.")
    return dec


def _get_or_create_content_entry(db: Session, key: str) -> ContentEntry:
    entry = db.get(ContentEntry, key)
    if entry is None:
        default_val = dict(DEFAULT_CONTENT_ENTRIES.get(key, {}))
        entry = ContentEntry(key=key, value=default_val)
        db.add(entry)
        db.flush()
    return entry


@router.get("/admin/entrar", response_class=HTMLResponse)
def admin_login_page(request: Request, db: Session = Depends(get_db)) -> Response:
    settings = get_settings()
    config = ensure_seed_data(db)
    if has_valid_admin_session(request, config, settings):
        return _redirect("/admin")
    ctx = build_base_context(request, db)
    ctx["username_value"] = ""
    ctx["error_message"] = None
    return render_page(request, "admin/login.html", ctx)


@router.post("/admin/entrar", response_class=HTMLResponse)
def admin_login_submit(
    request: Request,
    username: str = Form(default=""),
    password: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    _ensure_csrf(request, csrf_token)
    settings = get_settings()
    config = ensure_seed_data(db)
    ip = get_client_ip(request)
    rate_key = f"admin:{ip}"

    if admin_login_rate_limiter.is_limited(rate_key):
        ctx = build_base_context(request, db)
        ctx["username_value"] = username.strip()
        ctx["error_message"] = (
            "Muitas tentativas incorretas. Aguarde 5 minutos antes de tentar novamente."
        )
        return render_page(request, "admin/login.html", ctx, status_code=429)

    clean_user = username.strip()
    expected_user = (config.admin_user or "").strip()
    valid = (
        bool(config.admin_password_hash)
        and clean_user == expected_user
        and verify_password(config.admin_password_hash, password)
    )
    if not valid:
        admin_login_rate_limiter.record(rate_key)
        ctx = build_base_context(request, db)
        ctx["username_value"] = clean_user
        ctx["error_message"] = "Usuário ou senha inválidos."
        return render_page(request, "admin/login.html", ctx, status_code=401)

    admin_login_rate_limiter.reset(rate_key)
    response = _redirect("/admin")
    set_admin_session_cookie(response, config, settings)
    return response


@router.post("/admin/sair")
def admin_logout(
    request: Request,
    csrf_token: str = Form(default=""),
) -> RedirectResponse:
    _ensure_csrf(request, csrf_token)
    settings = get_settings()
    response = _redirect("/admin/entrar")
    clear_admin_session_cookie(response, settings)
    return response


@router.get("/admin", response_class=HTMLResponse)
def admin_dashboard(
    request: Request,
    ok: str = Query(default=""),
    error: str = Query(default=""),
    db: Session = Depends(get_db),
) -> Response:
    config, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    settings = get_settings()
    ctx = build_base_context(request, db)
    ctx["metrics"] = get_dashboard_metrics(db)
    ctx["recent_orders"] = list(
        db.scalars(
            select(Order)
            .options(selectinload(Order.user))
            .order_by(Order.created_at.desc(), Order.id.desc())
            .limit(8)
        ).all()
    )
    ctx["recent_validations"] = list(
        db.scalars(
            select(Validation)
            .options(selectinload(Validation.ticket))
            .order_by(Validation.created_at.desc(), Validation.id.desc())
            .limit(8)
        ).all()
    )
    ctx["admin_using_default_password"] = (
        settings.app_env != "prod"
        and bool(config.admin_password_hash)
        and verify_password(config.admin_password_hash, "admin123456")
    )
    ctx["flash_ok"] = ok or None
    ctx["flash_error"] = error or None
    return render_page(request, "admin/dashboard.html", ctx)


@router.post("/admin/pedidos/reconciliar")
def admin_reconcile_pending_orders(
    request: Request,
    next_url: str = Form(default="/admin"),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    _ensure_csrf(request, csrf_token)
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    target = next_url if next_url in ("/admin", "/admin/checklist") else "/admin"
    settings = get_settings()
    provider = get_payment_provider(settings)
    try:
        updated = reconcile_pending_payments(db, provider)
    except Exception:
        return _redirect_with_flash(
            target,
            error="Não foi possível sincronizar pagamentos pendentes agora. Tente novamente.",
        )

    if updated == 0:
        return _redirect_with_flash(
            target,
            ok="Sincronização concluída: nenhum pedido pendente precisou ser atualizado.",
        )
    return _redirect_with_flash(
        target,
        ok=f"Sincronização concluída: {updated} pedido(s) atualizado(s).",
    )


@router.get("/admin/checklist", response_class=HTMLResponse)
def admin_checklist_page(
    request: Request,
    ok: str = Query(default=""),
    error: str = Query(default=""),
    db: Session = Depends(get_db),
) -> Response:
    config, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    settings = get_settings()
    ctx = build_base_context(request, db)
    ctx["readiness"] = build_event_readiness_report(db, settings, config)
    ctx["flash_ok"] = ok or None
    ctx["flash_error"] = error or None
    return render_page(request, "admin/checklist.html", ctx)


@router.get("/admin/metricas")
def admin_metrics_json(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    settings = get_settings()
    config = ensure_seed_data(db)
    if not has_valid_admin_session(request, config, settings):
        return JSONResponse({"detail": "Não autorizado."}, status_code=401)
    metrics = get_dashboard_metrics(db)
    payload: dict[str, Any] = {
        "sold_tickets_count": metrics["sold_tickets_count"],
        "active_paid_tickets_count": metrics["active_paid_tickets_count"],
        "used_tickets_count": metrics["used_tickets_count"],
        "checkin_rate_pct": metrics["checkin_rate_pct"],
        "refunded_tickets_count": metrics["refunded_tickets_count"],
        "pending_tickets_count": metrics["pending_tickets_count"],
        "pending_orders_count": metrics["pending_orders_count"],
        "gross_paid_amount": str(metrics["gross_paid_amount"]),
        "gross_paid_brl": metrics["gross_paid_brl"],
        "refunded_amount": str(metrics["refunded_amount"]),
        "refunded_brl": metrics["refunded_brl"],
        "net_revenue_amount": str(metrics["net_revenue_amount"]),
        "net_revenue_brl": metrics["net_revenue_brl"],
        "validations_ok": metrics["validations_ok"],
        "validations_used": metrics["validations_used"],
        "validations_invalid": metrics["validations_invalid"],
    }
    return JSONResponse(payload)


@router.get("/admin/ingressos", response_class=HTMLResponse)
def admin_tickets_list(
    request: Request,
    q: str = Query(default=""),
    status: str = Query(default=""),
    db: Session = Depends(get_db),
) -> Response:
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    ctx = build_base_context(request, db)
    ctx["q"] = q.strip()
    ctx["status"] = status.strip().lower()
    ctx["tickets"] = search_admin_tickets(db, q=ctx["q"], status=ctx["status"])
    return render_page(request, "admin/tickets.html", ctx)


@router.get("/admin/pedidos/{order_id}", response_class=HTMLResponse)
def admin_order_detail(
    request: Request,
    order_id: int,
    ok: str = Query(default=""),
    error: str = Query(default=""),
    db: Session = Depends(get_db),
) -> Response:
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    order = db.scalar(
        select(Order)
        .options(
            selectinload(Order.user),
            selectinload(Order.payments),
            selectinload(Order.tickets).selectinload(Ticket.refunds),
        )
        .where(Order.id == order_id)
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Pedido não encontrado.")

    ctx = build_base_context(request, db)
    ctx["order"] = order
    ctx["latest_payment"] = get_latest_payment(order)
    ctx["unit_amount"] = compute_ticket_refund_amount(order)
    ctx["flash_ok"] = ok or None
    ctx["flash_error"] = error or None
    return render_page(request, "admin/order_detail.html", ctx)


@router.post("/admin/ingressos/{ticket_id}/reembolsar")
def admin_manual_refund_submit(
    request: Request,
    ticket_id: int,
    confirm_manual: str = Form(default=""),
    simular_erro: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    _ensure_csrf(request, csrf_token)
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    ticket = db.get(Ticket, ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ingresso não encontrado.")

    order_path = f"/admin/pedidos/{ticket.order_id}"
    if confirm_manual != "1":
        return _redirect_with_flash(
            order_path,
            error="Marque a caixa de confirmação para executar o reembolso manual.",
        )

    settings = get_settings()
    force_fail = settings.is_dev and simular_erro == "1"
    provider = get_payment_provider(settings)
    result = admin_manual_ticket_refund(db, ticket_id, provider, force_fail=force_fail)
    if not result.ok:
        return _redirect_with_flash(order_path, error=result.error_message or "Erro no estorno.")

    return _redirect_with_flash(
        order_path,
        ok=f"Reembolso manual concluído para {ticket.short_code}. O QR Code foi invalidado.",
    )


@router.get("/admin/exportar", response_class=HTMLResponse)
def admin_export_page(request: Request, db: Session = Depends(get_db)) -> Response:
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    ctx = build_base_context(request, db)
    ctx["valid_count"] = len(query_valid_paid_tickets(db))
    return render_page(request, "admin/export.html", ctx)


@router.get("/admin/exportar/validos.csv")
def admin_export_csv(request: Request, db: Session = Depends(get_db)) -> Response:
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    csv_bytes = generate_valid_tickets_csv(db)
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="ingressos-validos-cervanelas.csv"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/admin/exportar/validos.pdf")
def admin_export_pdf(request: Request, db: Session = Depends(get_db)) -> Response:
    config, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    settings = get_settings()
    pdf_bytes = generate_valid_tickets_pdf(db, config, settings)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="ingressos-validos-cervanelas.pdf"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/admin/configuracoes", response_class=HTMLResponse)
def admin_settings_page(
    request: Request,
    ok: str = Query(default=""),
    error: str = Query(default=""),
    db: Session = Depends(get_db),
) -> Response:
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    ctx = build_base_context(request, db)
    ctx["flash_ok"] = ok or None
    ctx["flash_error"] = error or None
    return render_page(request, "admin/settings.html", ctx)


@router.post("/admin/configuracoes")
def admin_settings_submit(
    request: Request,
    event_name: str = Form(default=""),
    republic_name: str = Form(default=""),
    event_date: str = Form(default=""),
    start_time: str = Form(default=""),
    venue: str = Form(default=""),
    address: str = Form(default=""),
    map_url: str = Form(default=""),
    price_amount: str = Form(default=""),
    price_label: str = Form(default=""),
    pix_expiration_minutes: str = Form(default="15"),
    sales_end: str = Form(default=""),
    cancellation_deadline: str = Form(default=""),
    refund_days: str = Form(default="7"),
    refund_eta: str = Form(default=""),
    support_contact: str = Form(default=""),
    instagram: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    _ensure_csrf(request, csrf_token)
    config, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    if not event_name.strip() or not republic_name.strip():
        return _redirect_with_flash(
            "/admin/configuracoes",
            error="Nome do evento e nome da república são obrigatórios.",
        )

    try:
        parsed_price = _parse_brl_decimal(price_amount)
        parsed_pix_min = int(pix_expiration_minutes.strip())
        parsed_refund_days = int(refund_days.strip())
    except ValueError as exc:
        return _redirect_with_flash("/admin/configuracoes", error=str(exc))

    if parsed_pix_min < 1 or parsed_pix_min > 1440:
        return _redirect_with_flash(
            "/admin/configuracoes",
            error="Expiração do Pix deve estar entre 1 e 1440 minutos.",
        )
    if parsed_refund_days < 0 or parsed_refund_days > 365:
        return _redirect_with_flash(
            "/admin/configuracoes",
            error="Prazo de reembolso deve estar entre 0 e 365 dias.",
        )

    config.event_name = event_name.strip()
    config.republic_name = republic_name.strip()
    config.event_date = event_date.strip()
    config.start_time = start_time.strip()
    config.venue = venue.strip()
    config.address = address.strip()
    config.map_url = map_url.strip()
    config.price_amount = parsed_price
    config.price_label = price_label.strip()
    config.pix_expiration_minutes = parsed_pix_min
    config.sales_end = sales_end.strip()
    config.cancellation_deadline = cancellation_deadline.strip()
    config.refund_days = parsed_refund_days
    config.refund_eta = refund_eta.strip()
    config.support_contact = support_contact.strip()
    config.instagram = instagram.strip()
    db.commit()

    return _redirect_with_flash(
        "/admin/configuracoes",
        ok="Configurações salvas e aplicadas ao site.",
    )


@router.post("/admin/configuracoes/pin")
def admin_change_pin_submit(
    request: Request,
    new_pin: str = Form(default=""),
    confirm_pin: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    _ensure_csrf(request, csrf_token)
    config, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    clean_pin = new_pin.strip()
    if len(clean_pin) < 4 or len(clean_pin) > 12:
        return _redirect_with_flash(
            "/admin/configuracoes",
            error="O novo PIN da equipe deve ter entre 4 e 12 caracteres.",
        )
    if clean_pin != confirm_pin.strip():
        return _redirect_with_flash(
            "/admin/configuracoes",
            error="A confirmação do PIN não confere.",
        )

    config.pin_hash = hash_password(clean_pin)
    config.pin_version = int(config.pin_version or 1) + 1
    db.commit()

    return _redirect_with_flash(
        "/admin/configuracoes",
        ok=f"PIN atualizado para versão v{config.pin_version}. Sessões antigas da equipe foram desconectadas.",
    )


@router.get("/admin/conteudo", response_class=HTMLResponse)
def admin_content_page(
    request: Request,
    ok: str = Query(default=""),
    error: str = Query(default=""),
    db: Session = Depends(get_db),
) -> Response:
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    ctx = build_base_context(request, db)
    ctx["flash_ok"] = ok or None
    ctx["flash_error"] = error or None
    return render_page(request, "admin/content.html", ctx)


@router.post("/admin/conteudo/textos")
def admin_content_texts_submit(
    request: Request,
    eyebrow: str = Form(default=""),
    cta_label: str = Form(default=""),
    subheadline: str = Form(default=""),
    ticket_card_description: str = Form(default=""),
    ticket_fee_badge: str = Form(default=""),
    sales_closed_title: str = Form(default=""),
    support_contact: str = Form(default=""),
    instagram: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    _ensure_csrf(request, csrf_token)
    config, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    entry = _get_or_create_content_entry(db, "home")
    value = dict(entry.value or {})
    value["eyebrow"] = eyebrow.strip()
    value["cta_label"] = cta_label.strip() or "Comprar ingresso"
    value["subheadline"] = subheadline.strip()
    value["ticket_card_description"] = ticket_card_description.strip()
    value["ticket_fee_badge"] = ticket_fee_badge.strip()
    value["sales_closed_title"] = sales_closed_title.strip() or "Vendas encerradas"
    entry.value = value
    flag_modified(entry, "value")

    config.support_contact = support_contact.strip()
    config.instagram = instagram.strip()
    db.commit()

    return _redirect_with_flash("/admin/conteudo", ok="Textos da Home e contatos atualizados.")


@router.post("/admin/conteudo/lineup")
def admin_content_lineup_submit(
    request: Request,
    title: str = Form(default=""),
    subtitle: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    _ensure_csrf(request, csrf_token)
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    entry = _get_or_create_content_entry(db, "lineup")
    value = dict(entry.value or {})
    value["title"] = title.strip() or "Line-up"
    value["subtitle"] = subtitle.strip()
    entry.value = value
    flag_modified(entry, "value")
    db.commit()

    return _redirect_with_flash("/admin/conteudo", ok="Cabeçalho do line-up atualizado.")


@router.post("/admin/conteudo/lineup/adicionar")
def admin_content_lineup_add(
    request: Request,
    name: str = Form(default=""),
    time: str = Form(default=""),
    genre: str = Form(default=""),
    description: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    _ensure_csrf(request, csrf_token)
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    clean_name = name.strip()
    if not clean_name:
        return _redirect_with_flash("/admin/conteudo", error="Informe o nome da atração.")

    entry = _get_or_create_content_entry(db, "lineup")
    value = dict(entry.value or {})
    items = list(value.get("items") or [])
    items.append(
        {
            "name": clean_name,
            "time": time.strip(),
            "genre": genre.strip(),
            "description": description.strip(),
        }
    )
    value["items"] = items
    entry.value = value
    flag_modified(entry, "value")
    db.commit()

    return _redirect_with_flash("/admin/conteudo", ok=f"Atração '{clean_name}' adicionada.")


@router.post("/admin/conteudo/lineup/remover")
def admin_content_lineup_remove(
    request: Request,
    index: int = Form(...),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    _ensure_csrf(request, csrf_token)
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    entry = _get_or_create_content_entry(db, "lineup")
    value = dict(entry.value or {})
    items = list(value.get("items") or [])
    if 0 <= index < len(items):
        removed = items.pop(index)
        value["items"] = items
        entry.value = value
        flag_modified(entry, "value")
        db.commit()
        return _redirect_with_flash(
            "/admin/conteudo",
            ok=f"Atração '{removed.get('name', '')}' removida.",
        )

    return _redirect_with_flash("/admin/conteudo", error="Atração não encontrada.")


@router.post("/admin/conteudo/fotos")
async def admin_content_photo_upload(
    request: Request,
    slot: str = Form(default=""),
    reset: str = Form(default=""),
    photo: UploadFile | None = File(default=None),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    _ensure_csrf(request, csrf_token)
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    clean_slot = slot.strip().lower()
    if clean_slot not in ALLOWED_UPLOAD_SLOTS:
        return _redirect_with_flash("/admin/conteudo", error="Slot de foto inválido.")

    entry = _get_or_create_content_entry(db, "photos")
    value = dict(entry.value or {})

    if reset == "1":
        value[clean_slot] = _SLOT_PLACEHOLDERS[clean_slot]
        entry.value = value
        flag_modified(entry, "value")
        db.commit()
        return _redirect_with_flash(
            "/admin/conteudo",
            ok=f"Foto '{clean_slot}' restaurada para o placeholder.",
        )

    if photo is None:
        return _redirect_with_flash("/admin/conteudo", error="Selecione uma imagem para enviar.")

    raw_bytes = await photo.read()
    settings = get_settings()
    try:
        public_url = save_uploaded_photo(raw_bytes, clean_slot, settings)
    except ValueError as exc:
        return _redirect_with_flash("/admin/conteudo", error=str(exc))

    value[clean_slot] = public_url
    entry.value = value
    flag_modified(entry, "value")
    db.commit()

    return _redirect_with_flash("/admin/conteudo", ok=f"Foto '{clean_slot}' atualizada com sucesso.")


@router.get("/admin/entradas", response_class=HTMLResponse)
def admin_validations_log(
    request: Request,
    result: str = Query(default=""),
    q: str = Query(default=""),
    db: Session = Depends(get_db),
) -> Response:
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    count_rows = db.execute(
        select(Validation.result, func.count(Validation.id)).group_by(Validation.result)
    ).all()
    counts = {str(res): int(cnt) for res, cnt in count_rows}

    clean_result = result.strip().lower()
    clean_q = q.strip()

    stmt = (
        select(Validation)
        .outerjoin(Ticket, Ticket.id == Validation.ticket_id)
        .options(selectinload(Validation.ticket))
    )
    if clean_result in ("ok", "used", "invalid"):
        stmt = stmt.where(Validation.result == clean_result)
    if clean_q:
        normalized = normalize_short_code_input(clean_q)
        if normalized:
            stmt = stmt.where(Ticket.short_code == normalized)
        else:
            stmt = stmt.where(Ticket.short_code.ilike(f"%{clean_q}%"))

    stmt = stmt.order_by(Validation.created_at.desc(), Validation.id.desc()).limit(250)
    validations = list(db.scalars(stmt).all())

    ctx = build_base_context(request, db)
    ctx["validations"] = validations
    ctx["counts"] = counts
    ctx["result_filter"] = clean_result
    ctx["q"] = clean_q
    return render_page(request, "admin/validations.html", ctx)


@router.get("/admin/senha", response_class=HTMLResponse)
def admin_password_page(
    request: Request,
    ok: str = Query(default=""),
    error: str = Query(default=""),
    db: Session = Depends(get_db),
) -> Response:
    _, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    ctx = build_base_context(request, db)
    ctx["flash_ok"] = ok or None
    ctx["flash_error"] = error or None
    return render_page(request, "admin/password.html", ctx)


@router.post("/admin/senha")
def admin_password_submit(
    request: Request,
    current_password: str = Form(default=""),
    new_password: str = Form(default=""),
    confirm_password: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    _ensure_csrf(request, csrf_token)
    config, redirect_resp = _require_admin_html(request, db)
    if redirect_resp is not None:
        return redirect_resp

    if not verify_password(config.admin_password_hash, current_password):
        return _redirect_with_flash("/admin/senha", error="A senha atual está incorreta.")
    if len(new_password) < 8:
        return _redirect_with_flash(
            "/admin/senha",
            error="A nova senha deve ter pelo menos 8 caracteres.",
        )
    if new_password != confirm_password:
        return _redirect_with_flash(
            "/admin/senha",
            error="A confirmação da nova senha não confere.",
        )

    config.admin_password_hash = hash_password(new_password)
    db.commit()

    settings = get_settings()
    response = _redirect_with_flash(
        "/admin/senha",
        ok="Senha alterada com sucesso. Sessões antigas foram encerradas.",
    )
    set_admin_session_cookie(response, config, settings)
    return response


@router.get("/uploads/{filename}")
def serve_uploaded_photo(filename: str) -> FileResponse:
    if not SAFE_UPLOAD_FILENAME_RE.match(filename):
        raise HTTPException(status_code=404, detail="Arquivo não encontrado.")

    settings = get_settings()
    base_dir = settings.resolved_uploads_dir.resolve()
    target = (base_dir / filename).resolve()
    if not target.is_relative_to(base_dir) or not target.is_file():
        raise HTTPException(status_code=404, detail="Arquivo não encontrado.")

    media_type = _UPLOAD_MEDIA_TYPES.get(target.suffix.lower())
    if media_type is None:
        raise HTTPException(status_code=404, detail="Arquivo não encontrado.")

    return FileResponse(path=str(target), media_type=media_type)
