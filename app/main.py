"""FastAPI application entry point for Só Kanelas: Cervanelas."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

from app.config import STATIC_DIR, get_settings
from app.db import Base, SessionLocal, engine, get_db
from app.routers.auth import router as auth_router
from app.routers.checkout import router as checkout_router
from app.routers.legal import router as legal_router
from app.seed import ensure_seed_data
from app.services.orders import is_sales_open
from app.services.qr import QrColor, generate_ticket_qr_png
from app.web import build_base_context, render_page


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    # Ensure schema exists for local quickstart even before manual migration,
    # and populate idempotent placeholder seeds.
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        ensure_seed_data(db)
    yield


app = FastAPI(
    title="Só Kanelas: Cervanelas",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(legal_router)
app.include_router(auth_router)
app.include_router(checkout_router)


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
    ctx["qr_preview_url"] = f"{settings.base_url.rstrip('/')}/t/preview-so-kanelas-fase-1"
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
    color: QrColor = Query(default="burgundy"),
) -> Response:
    settings = get_settings()
    if not settings.is_dev:
        raise HTTPException(status_code=404, detail="Not found")

    url = f"{settings.base_url.rstrip('/')}/t/preview-so-kanelas-fase-1"
    png_bytes = generate_ticket_qr_png(url, color=color)
    return Response(content=png_bytes, media_type="image/png")
