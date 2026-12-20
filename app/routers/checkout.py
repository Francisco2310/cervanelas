"""Checkout, Pix payment, webhook, dev simulator, and /meus-ingressos routes (RF06-RF13)."""

from __future__ import annotations

import json
import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import get_db
from app.models import Order, Payment, Ticket, User, utcnow
from app.services.orders import (
    MAX_ORDER_QUANTITY,
    apply_provider_payment_status,
    as_utc,
    create_pix_order,
    expire_overdue_order_if_needed,
    get_latest_payment,
    is_sales_open,
)
from app.services.payments import (
    FAKE_SIGNATURE_HEADER,
    FakePixProvider,
    PaymentProviderError,
    get_payment_provider,
    sign_fake_webhook_payload,
)
from app.services.security import verify_csrf_token
from app.web import build_base_context, render_page

logger = logging.getLogger(__name__)
router = APIRouter(tags=["checkout"])

MAX_SQL_INT = 2_147_483_647


def _csrf_failed_response(request: Request, db: Session, back_href: str = "/") -> HTMLResponse:
    ctx = build_base_context(request, db)
    ctx["error_title"] = "Sessão do formulário expirada"
    ctx["error_message"] = (
        "Não foi possível validar a segurança desta requisição (CSRF). "
        "Recarregue a página e tente novamente."
    )
    ctx["back_href"] = back_href
    return render_page(request, "auth/error.html", ctx, status_code=403)


def _login_redirect(next_path: str) -> RedirectResponse:
    return RedirectResponse(url=f"/entrar?next={quote(next_path, safe='')}", status_code=303)


def _load_owned_order(db: Session, order_id: int, user_id: int) -> Order | None:
    if order_id < 1 or order_id > MAX_SQL_INT:
        return None
    stmt = (
        select(Order)
        .options(selectinload(Order.payments), selectinload(Order.tickets))
        .where(Order.id == order_id, Order.user_id == user_id)
    )
    return db.scalar(stmt)


def _parse_quantity(raw_value: str | int | None, default: int = 1) -> int:
    if raw_value is None:
        return default
    try:
        qty = int(str(raw_value).strip())
    except ValueError:
        return 0
    return qty


def remaining_seconds(payment: Payment | None) -> int:
    if payment is None or payment.expires_at is None:
        return 0
    delta = (as_utc(payment.expires_at) - utcnow()).total_seconds()
    return max(0, int(delta))


def sync_order_status(db: Session, order: Order) -> Order:
    """Reconcile a pending order against the provider and expire if overdue (RF12, RF13)."""
    if order.status != "pending":
        return order
    provider = get_payment_provider()
    payment = get_latest_payment(order)
    if payment is not None and payment.mp_payment_id:
        try:
            remote = provider.get_payment_status(payment.mp_payment_id)
        except PaymentProviderError as exc:
            logger.warning(
                "Could not sync payment %s with provider: %s",
                payment.mp_payment_id,
                exc,
            )
            return order
        if remote.status == "approved":
            apply_provider_payment_status(db, payment.mp_payment_id, "approved")
            db.refresh(order)
            return order
        if remote.status in ("expired", "cancelled"):
            apply_provider_payment_status(db, payment.mp_payment_id, remote.status)
            db.refresh(order)
            return order
    return expire_overdue_order_if_needed(db, order, provider)


@router.get("/comprar", response_class=HTMLResponse)
def checkout_confirm_page(
    request: Request,
    quantidade: str = Query(default="1"),
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    if not is_sales_open(ctx["event_config"]):
        return render_page(request, "checkout/sales_closed.html", ctx, status_code=400)

    qty = _parse_quantity(quantidade, default=1)
    form_error: str | None = None
    if qty < 1:
        qty = 1
    elif qty > MAX_ORDER_QUANTITY:
        qty = MAX_ORDER_QUANTITY
        form_error = (
            f"Cada pedido pode ter no máximo {MAX_ORDER_QUANTITY} ingressos por vez. "
            "Para quantidades maiores, faça mais de um pedido."
        )

    user: User | None = ctx["current_user"]
    if user is None:
        return _login_redirect(f"/comprar?quantidade={qty}")

    ctx["quantity"] = qty
    ctx["unit_price"] = ctx["event_config"].price_amount
    ctx["total_amount"] = ctx["event_config"].price_amount * qty
    ctx["form_error"] = form_error
    return render_page(request, "checkout/confirm.html", ctx)


@router.post("/comprar", response_class=HTMLResponse)
def checkout_create_order(
    request: Request,
    quantidade: str = Form(default="1"),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    settings = ctx["settings"]
    qty = _parse_quantity(quantidade, default=1)

    user: User | None = ctx["current_user"]
    if user is None:
        safe_qty = min(max(qty, 1), MAX_ORDER_QUANTITY)
        return _login_redirect(f"/comprar?quantidade={safe_qty}")

    if not verify_csrf_token(request.cookies.get(settings.csrf_cookie_name), csrf_token):
        safe_qty = min(max(qty, 1), MAX_ORDER_QUANTITY)
        return _csrf_failed_response(request, db, back_href=f"/comprar?quantidade={safe_qty}")

    if not is_sales_open(ctx["event_config"]):
        return render_page(request, "checkout/sales_closed.html", ctx, status_code=400)

    if qty < 1:
        ctx["quantity"] = 1
        ctx["unit_price"] = ctx["event_config"].price_amount
        ctx["total_amount"] = ctx["event_config"].price_amount
        ctx["form_error"] = "Escolha pelo menos 1 ingresso para continuar."
        return render_page(request, "checkout/confirm.html", ctx, status_code=400)

    if qty > MAX_ORDER_QUANTITY:
        ctx["quantity"] = MAX_ORDER_QUANTITY
        ctx["unit_price"] = ctx["event_config"].price_amount
        ctx["total_amount"] = ctx["event_config"].price_amount * MAX_ORDER_QUANTITY
        ctx["form_error"] = (
            f"Cada pedido pode ter no máximo {MAX_ORDER_QUANTITY} ingressos por vez. "
            "Para quantidades maiores, faça mais de um pedido."
        )
        return render_page(request, "checkout/confirm.html", ctx, status_code=400)

    provider = get_payment_provider(settings)
    try:
        order, _payment = create_pix_order(
            db=db,
            user=user,
            quantity=qty,
            event_config=ctx["event_config"],
            provider=provider,
        )
    except PaymentProviderError as exc:
        logger.warning("Failed to create Pix order: %s", exc)
        ctx["quantity"] = qty
        ctx["unit_price"] = ctx["event_config"].price_amount
        ctx["total_amount"] = ctx["event_config"].price_amount * qty
        ctx["form_error"] = exc.user_message
        return render_page(request, "checkout/confirm.html", ctx, status_code=502)
    return RedirectResponse(url=f"/pagamento/{order.id}", status_code=303)


@router.get("/pagamento/{order_id}", response_class=HTMLResponse)
def payment_pix_page(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    user: User | None = ctx["current_user"]
    if user is None:
        return _login_redirect(f"/pagamento/{order_id}")

    order = _load_owned_order(db, order_id, user.id)
    if order is None:
        raise HTTPException(status_code=404, detail="Pedido não encontrado.")

    order = sync_order_status(db, order)
    if order.status == "paid":
        return RedirectResponse(url=f"/pagamento/{order.id}/confirmado", status_code=303)
    if order.status == "expired":
        return RedirectResponse(url=f"/pagamento/{order.id}/expirado", status_code=303)

    payment = get_latest_payment(order)
    ctx["order"] = order
    ctx["payment"] = payment
    ctx["remaining_seconds"] = remaining_seconds(payment)
    return render_page(request, "checkout/pix.html", ctx)


@router.get("/pagamento/{order_id}/status")
def payment_status_json(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
) -> JSONResponse:
    ctx = build_base_context(request, db)
    user: User | None = ctx["current_user"]
    if user is None:
        return JSONResponse({"detail": "Autenticação necessária."}, status_code=401)

    order = _load_owned_order(db, order_id, user.id)
    if order is None:
        return JSONResponse({"detail": "Pedido não encontrado."}, status_code=404)

    order = sync_order_status(db, order)
    payment = get_latest_payment(order)

    redirect_url: str | None = None
    if order.status == "paid":
        redirect_url = f"/pagamento/{order.id}/confirmado"
    elif order.status == "expired":
        redirect_url = f"/pagamento/{order.id}/expirado"

    return JSONResponse(
        {
            "order_id": order.id,
            "status": order.status,
            "remaining_seconds": remaining_seconds(payment),
            "redirect_url": redirect_url,
        }
    )


@router.get("/pagamento/{order_id}/confirmado", response_class=HTMLResponse)
def payment_success_page(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    user: User | None = ctx["current_user"]
    if user is None:
        return _login_redirect(f"/pagamento/{order_id}/confirmado")

    order = _load_owned_order(db, order_id, user.id)
    if order is None:
        raise HTTPException(status_code=404, detail="Pedido não encontrado.")

    # Never confirm payment by visiting this URL directly (RF10).
    if order.status == "pending":
        return RedirectResponse(url=f"/pagamento/{order.id}", status_code=303)
    if order.status == "expired":
        return RedirectResponse(url=f"/pagamento/{order.id}/expirado", status_code=303)

    ctx["order"] = order
    ctx["payment"] = get_latest_payment(order)
    return render_page(request, "checkout/success.html", ctx)


@router.get("/pagamento/{order_id}/expirado", response_class=HTMLResponse)
def payment_expired_page(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    user: User | None = ctx["current_user"]
    if user is None:
        return _login_redirect(f"/pagamento/{order_id}/expirado")

    order = _load_owned_order(db, order_id, user.id)
    if order is None:
        raise HTTPException(status_code=404, detail="Pedido não encontrado.")

    order = sync_order_status(db, order)
    if order.status == "paid":
        return RedirectResponse(url=f"/pagamento/{order.id}/confirmado", status_code=303)
    if order.status == "pending":
        return RedirectResponse(url=f"/pagamento/{order.id}", status_code=303)

    ctx["order"] = order
    ctx["sales_open"] = is_sales_open(ctx["event_config"])
    return render_page(request, "checkout/expired.html", ctx)


@router.post("/pedidos/{order_id}/novo-pix")
def renew_expired_order_pix(
    order_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    settings = ctx["settings"]
    user: User | None = ctx["current_user"]
    if user is None:
        return _login_redirect(f"/pagamento/{order_id}/expirado")

    if not verify_csrf_token(request.cookies.get(settings.csrf_cookie_name), csrf_token):
        return _csrf_failed_response(request, db, back_href=f"/pagamento/{order_id}/expirado")

    old_order = _load_owned_order(db, order_id, user.id)
    if old_order is None:
        raise HTTPException(status_code=404, detail="Pedido não encontrado.")

    old_order = sync_order_status(db, old_order)
    if old_order.status == "paid":
        return RedirectResponse(url=f"/pagamento/{old_order.id}/confirmado", status_code=303)
    if old_order.status == "pending":
        return RedirectResponse(url=f"/pagamento/{old_order.id}", status_code=303)

    if not is_sales_open(ctx["event_config"]):
        return render_page(request, "checkout/sales_closed.html", ctx, status_code=400)

    provider = get_payment_provider(settings)
    try:
        new_order, _new_payment = create_pix_order(
            db=db,
            user=user,
            quantity=old_order.quantity,
            event_config=ctx["event_config"],
            provider=provider,
        )
    except PaymentProviderError as exc:
        logger.warning("Failed to renew Pix for expired order %s: %s", old_order.id, exc)
        ctx["status_code"] = 502
        ctx["error_title"] = "Erro ao gerar novo Pix"
        ctx["error_message"] = exc.user_message
        return render_page(request, "errors/http_error.html", ctx, status_code=502)
    return RedirectResponse(url=f"/pagamento/{new_order.id}", status_code=303)


def _extract_payment_id(payload: object, query_params: dict[str, str] | None = None) -> str | None:
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict) and data.get("id"):
            return str(data["id"]).strip()
        if payload.get("payment_id"):
            return str(payload["payment_id"]).strip()
    if query_params:
        for key in ("data.id", "id"):
            val = str(query_params.get(key) or "").strip()
            if val:
                return val
    return None


@router.post("/webhooks/pagamentos")
async def payment_webhook(
    request: Request,
    db: Session = Depends(get_db),
) -> JSONResponse:
    settings = get_settings()
    provider = get_payment_provider(settings)
    raw_body = await request.body()
    query_params = dict(request.query_params)

    if not provider.verify_webhook_signature(
        headers=dict(request.headers),
        raw_body=raw_body,
        query_params=query_params,
    ):
        return JSONResponse({"detail": "Assinatura de webhook inválida."}, status_code=401)

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse({"detail": "Payload inválido."}, status_code=400)

    mp_payment_id = _extract_payment_id(payload, query_params)
    if not mp_payment_id:
        return JSONResponse({"detail": "Identificador de pagamento ausente."}, status_code=400)

    payment = db.scalar(select(Payment).where(Payment.mp_payment_id == mp_payment_id))
    if payment is None:
        payment = db.scalar(
            select(Payment).where(func.upper(Payment.mp_payment_id) == mp_payment_id.upper())
        )
    if payment is None or not payment.mp_payment_id:
        return JSONResponse({"ok": True, "payment_id": mp_payment_id, "result": "not_found"})

    try:
        remote_status = provider.get_payment_status(payment.mp_payment_id)
    except PaymentProviderError as exc:
        logger.warning("Webhook failed querying payment %s: %s", payment.mp_payment_id, exc)
        return JSONResponse({"detail": exc.user_message}, status_code=502)

    result = apply_provider_payment_status(db, payment.mp_payment_id, remote_status.status)
    return JSONResponse({"ok": True, "payment_id": payment.mp_payment_id, "result": result})


@router.post("/_dev/pagamentos/{payment_id}/simular")
def dev_simulate_payment(
    payment_id: int,
    request: Request,
    action: str = Form(default="approve"),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    settings = get_settings()
    if not settings.is_dev:
        raise HTTPException(status_code=404, detail="Not found")

    ctx = build_base_context(request, db)
    user: User | None = ctx["current_user"]
    if user is None:
        return _login_redirect("/meus-ingressos")

    if not verify_csrf_token(request.cookies.get(settings.csrf_cookie_name), csrf_token):
        return _csrf_failed_response(request, db, back_href="/meus-ingressos")

    if payment_id < 1 or payment_id > MAX_SQL_INT:
        raise HTTPException(status_code=404, detail="Pagamento não encontrado.")

    payment = db.get(Payment, payment_id)
    if payment is None:
        raise HTTPException(status_code=404, detail="Pagamento não encontrado.")

    order = _load_owned_order(db, payment.order_id, user.id)
    if order is None:
        raise HTTPException(status_code=404, detail="Pedido não encontrado.")

    provider = get_payment_provider(settings)
    if not isinstance(provider, FakePixProvider):
        raise HTTPException(status_code=400, detail="Simulador disponível apenas com FakePixProvider.")

    target_status = "approved" if action == "approve" else "expired"
    assert payment.mp_payment_id is not None
    provider.set_simulated_status(payment.mp_payment_id, target_status)

    # Process through the exact same signature + status + idempotent webhook path.
    raw_body = json.dumps({"data": {"id": payment.mp_payment_id}}).encode("utf-8")
    sig = sign_fake_webhook_payload(raw_body, settings.webhook_secret)
    if provider.verify_webhook_signature({FAKE_SIGNATURE_HEADER: sig}, raw_body, {}):
        remote_status = provider.get_payment_status(payment.mp_payment_id)
        apply_provider_payment_status(db, payment.mp_payment_id, remote_status.status)

    return RedirectResponse(url=f"/pagamento/{order.id}", status_code=303)
