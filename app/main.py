"""FastAPI application entry point for Só Kanelas: Cervanelas."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Awaitable, Callable

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import STATIC_DIR, get_settings, validate_production_settings
from app.db import Base, SessionLocal, engine, get_db
from app.models import EventConfig
from app.routers.admin import router as admin_router
from app.routers.auth import router as auth_router
from app.routers.checkout import router as checkout_router
from app.routers.gate import router as gate_router
from app.routers.legal import router as legal_router
from app.routers.refunds import router as refunds_router
from app.routers.tickets import router as tickets_router
from app.seed import DEFAULT_CONTENT_ENTRIES, ensure_seed_data
from app.services.orders import is_sales_open, reconcile_pending_payments
from app.services.payments import get_payment_provider
from app.services.qr import QrColor, build_ticket_public_url, generate_ticket_qr_png
from app.web import build_base_context, get_or_create_csrf_token, render_page

logger = logging.getLogger(__name__)


def _wants_json(request: Request) -> bool:
    """Return True when the client/route expects JSON instead of an HTML error page."""
    path = request.url.path or ""
    if (
        path == "/health"
        or path == "/admin/metricas"
        or path.startswith("/webhooks/")
        or path.endswith("/status")
        or path.endswith(".png")
    ):
        return True
    accept = (request.headers.get("accept") or "").lower()
    if "application/json" in accept and "text/html" not in accept:
        return True
    return False


def _render_error_page(
    request: Request,
    *,
    status_code: int,
    title: str,
    message: str,
    icon_name: str = "error",
) -> HTMLResponse:
    """Render errors/http_error.html with safe DB fallback."""
    try:
        with SessionLocal() as db:
            ctx = build_base_context(request, db)
    except Exception:
        logger.exception("Failed to load DB context while rendering HTTP %s error page", status_code)
        settings = get_settings()
        ctx = {
            "request": request,
            "settings": settings,
            "event_config": EventConfig(id=1),
            "content": DEFAULT_CONTENT_ENTRIES,
            "current_user": None,
            "active_tickets_count": 0,
            "total_purchased_tickets_count": 0,
            "csrf_token": get_or_create_csrf_token(request, settings=settings),
        }
    ctx["status_code"] = status_code
    ctx["error_title"] = title
    ctx["error_message"] = message
    ctx["error_icon"] = icon_name
    return render_page(request, "errors/http_error.html", ctx, status_code=status_code)


def _run_reconciliation_once() -> int:
    """Execute one RF12 reconciliation pass in a dedicated DB session."""
    settings = get_settings()
    provider = get_payment_provider(settings)
    with SessionLocal() as db:
        return reconcile_pending_payments(db, provider)


async def _reconciliation_loop(interval_seconds: int) -> None:
    """Periodically reconcile pending Pix payments (RF12 fallback)."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            updated = await asyncio.to_thread(_run_reconciliation_once)
            if updated:
                logger.info("RF12 reconciliation updated %d pending payment(s).", updated)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("RF12 background reconciliation loop failed.")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    settings = get_settings()
    validate_production_settings(settings)

    # Ensure schema exists for local quickstart even before manual migration,
    # and populate idempotent placeholder seeds.
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        ensure_seed_data(db)

    reconcile_task: asyncio.Task[None] | None = None
    if settings.reconcile_interval_seconds > 0 and settings.app_env != "test":
        reconcile_task = asyncio.create_task(
            _reconciliation_loop(settings.reconcile_interval_seconds)
        )
    try:
        yield
    finally:
        if reconcile_task is not None:
            reconcile_task.cancel()
            try:
                await reconcile_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="Só Kanelas: Cervanelas",
    lifespan=lifespan,
)


@app.middleware("http")
async def security_headers_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if get_settings().app_env == "prod":
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )
    return response

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(legal_router)
app.include_router(auth_router)
app.include_router(checkout_router)
app.include_router(tickets_router)
app.include_router(gate_router)
app.include_router(refunds_router)
app.include_router(admin_router)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
    if _wants_json(request):
        return JSONResponse(
            {"detail": exc.detail},
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    status_code = exc.status_code
    detail_str = exc.detail if isinstance(exc.detail, str) else ""
    if status_code == 404:
        title = "Página não encontrada"
        message = (
            detail_str
            if detail_str and detail_str not in ("Not Found", "Not found")
            else "O endereço acessado não existe ou não está mais disponível."
        )
        icon_name = "search"
    elif status_code == 405:
        title = "Ação inválida por este endereço"
        message = (
            "Esta operação só pode ser enviada pelos botões da própria página, "
            "não diretamente pela barra de endereços."
        )
        icon_name = "block"
    elif status_code == 403:
        title = "Acesso negado"
        message = detail_str or "Você não tem permissão para acessar este recurso."
        icon_name = "shield"
    elif status_code == 429:
        title = "Muitas tentativas"
        message = "Aguarde alguns instantes antes de tentar novamente."
        icon_name = "warning"
    else:
        title = "Solicitação inválida"
        message = detail_str or "Não foi possível processar sua solicitação."
        icon_name = "error"

    return _render_error_page(
        request,
        status_code=status_code,
        title=title,
        message=message,
        icon_name=icon_name,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> Response:
    if _wants_json(request):
        return JSONResponse({"detail": exc.errors()}, status_code=422)

    has_path_error = any("path" in (err.get("loc") or ()) for err in exc.errors())
    if has_path_error:
        return _render_error_page(
            request,
            status_code=404,
            title="Página não encontrada",
            message="O endereço ou código informado não foi encontrado.",
            icon_name="search",
        )

    return _render_error_page(
        request,
        status_code=400,
        title="Dados inválidos",
        message="Os parâmetros informados neste endereço são inválidos.",
        icon_name="warning",
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> Response:
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
    if _wants_json(request):
        return JSONResponse({"detail": "Erro interno do servidor."}, status_code=500)
    return _render_error_page(
        request,
        status_code=500,
        title="Erro inesperado",
        message="Não foi possível concluir sua solicitação agora. Tente novamente em instantes.",
        icon_name="error",
    )


@app.get("/health")
def health() -> JSONResponse:
    settings = get_settings()
    return JSONResponse({"status": "ok", "env": settings.app_env})


@app.get("/", response_class=HTMLResponse)
def home_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    ctx = build_base_context(request, db)
    ctx["sales_open"] = is_sales_open(ctx["event_config"])
    return render_page(request, "public/home.html", ctx)


@app.get("/lineup", response_class=HTMLResponse)
def lineup_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    ctx = build_base_context(request, db)
    return render_page(request, "public/lineup.html", ctx)


@app.get("/_estilo", response_class=HTMLResponse)
def styleguide(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    settings = get_settings()
    if not settings.is_dev:
        raise HTTPException(status_code=404, detail="Not found")

    ctx = build_base_context(request, db)
    cfg = ctx["event_config"]
    content = ctx["content"]
    ctx["qr_preview_url"] = build_ticket_public_url(request, settings, "preview-so-kanelas-fase-1")
    ctx["placeholders"] = [
        ("event_config.event_name", cfg.event_name),
        ("event_config.republic_name", cfg.republic_name),
        ("event_config.event_date", cfg.event_date),
        ("event_config.start_time", cfg.start_time),
        ("event_config.venue", cfg.venue),
        ("event_config.address", cfg.address),
        ("event_config.map_url", cfg.map_url),
        ("event_config.price_label", cfg.price_label),
        ("event_config.price_amount", f"R$ {cfg.price_amount:.2f}"),
        ("event_config.refund_days", str(cfg.refund_days)),
        ("event_config.cancellation_deadline", cfg.cancellation_deadline),
        ("event_config.sales_end", cfg.sales_end),
        ("event_config.refund_eta", cfg.refund_eta),
        ("event_config.pix_expiration_minutes", f"{cfg.pix_expiration_minutes} min"),
        ("event_config.support_contact", cfg.support_contact),
        ("event_config.instagram", cfg.instagram),
        ("content.lineup.placeholder", content.get("lineup", {}).get("placeholder", "")),
        ("content.photos.hero", content.get("photos", {}).get("hero", "")),
        ("content.photos.stage", content.get("photos", {}).get("stage", "")),
        ("content.photos.bar", content.get("photos", {}).get("bar", "")),
        ("content.brand.logo", content.get("brand", {}).get("logo", "")),
    ]
    return render_page(request, "styleguide.html", ctx)


@app.get("/_estilo/qr-preview.png")
def styleguide_qr_preview(
    request: Request,
    color: QrColor = Query(default="burgundy"),
) -> Response:
    settings = get_settings()
    if not settings.is_dev:
        raise HTTPException(status_code=404, detail="Not found")

    url = build_ticket_public_url(request, settings, "preview-so-kanelas-fase-1")
    png_bytes = generate_ticket_qr_png(url, color=color)
    return Response(content=png_bytes, media_type="image/png")
