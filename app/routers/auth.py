"""Authentication, account, and password recovery routes (RF01-RF05, RF47)."""

from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import PasswordResetToken, User, utcnow
from app.services.email import get_email_sender, send_password_reset_email
from app.services.rate_limit import login_rate_limiter, password_reset_rate_limiter
from app.services.security import (
    dummy_verify_password,
    hash_password,
    hash_reset_token,
    safe_next_url,
    verify_csrf_token,
    verify_password,
)
from app.services.validators import (
    MAX_NAME_LENGTH,
    MAX_PASSWORD_LENGTH,
    mask_cpf,
    normalize_cpf,
    validate_adult_birth_date,
    validate_cpf,
    validate_email,
    validate_password,
)
from app.web import (
    build_base_context,
    clear_session_cookie,
    get_client_ip,
    render_page,
    set_session_cookie,
)

router = APIRouter(tags=["auth"])


def _as_utc(dt: datetime) -> datetime:
    """Ensure a datetime is timezone-aware UTC (handles SQLite naive values)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _user_initials(name: str) -> str:
    parts = [p for p in (name or "").strip().split() if p]
    if not parts:
        return "SK"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def _csrf_failed_response(request: Request, db: Session) -> HTMLResponse:
    ctx = build_base_context(request, db)
    ctx["error_title"] = "Sessão do formulário expirada"
    ctx["error_message"] = (
        "Não foi possível validar a segurança desta requisição (CSRF). "
        "Recarregue a página e tente novamente."
    )
    ctx["back_href"] = "/entrar"
    return render_page(request, "auth/error.html", ctx, status_code=403)


def _get_valid_reset_token(db: Session, raw_token: str) -> PasswordResetToken | None:
    if not raw_token or "\x00" in raw_token or len(raw_token) < 16 or len(raw_token) > 256:
        return None
    token_hash = hash_reset_token(raw_token)
    row = db.scalar(
        select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
    )
    if row is None:
        return None
    if row.used_at is not None:
        return None
    if _as_utc(row.expires_at) <= utcnow():
        return None
    return row


@router.get("/criar-conta", response_class=HTMLResponse)
def register_form(
    request: Request,
    next: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    safe_next = safe_next_url(next, fallback="")
    if ctx["current_user"] is not None:
        return RedirectResponse(url=safe_next or "/conta", status_code=303)
    ctx["form"] = {}
    ctx["errors"] = {}
    ctx["form_error"] = None
    ctx["next_url"] = safe_next
    return render_page(request, "auth/register.html", ctx)


@router.post("/criar-conta", response_class=HTMLResponse)
def register_submit(
    request: Request,
    name: str = Form(default=""),
    email: str = Form(default=""),
    cpf: str = Form(default=""),
    birth_date: str = Form(default=""),
    password: str = Form(default=""),
    password_confirm: str = Form(default=""),
    accept_terms: str | None = Form(default=None),
    next: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    settings = ctx["settings"]
    if not verify_csrf_token(request.cookies.get(settings.csrf_cookie_name), csrf_token):
        return _csrf_failed_response(request, db)

    safe_next = safe_next_url(next, fallback="")
    clean_name = name.strip()
    form_values = {
        "name": clean_name,
        "email": email.strip(),
        "cpf": cpf.strip(),
        "birth_date": birth_date.strip(),
        "accept_terms": bool(accept_terms),
    }
    errors: dict[str, str] = {}

    if "\x00" in (name or "") or len(clean_name) < 2 or len(clean_name) > MAX_NAME_LENGTH:
        errors["name"] = f"O nome deve ter entre 2 e {MAX_NAME_LENGTH} caracteres."

    clean_email = ""
    if not email.strip():
        errors["email"] = "Informe seu e-mail."
    else:
        try:
            clean_email = validate_email(email)
        except ValueError as exc:
            errors["email"] = str(exc)

    clean_cpf = ""
    if not cpf.strip():
        errors["cpf"] = "Informe seu CPF."
    else:
        try:
            clean_cpf = validate_cpf(cpf)
        except ValueError as exc:
            errors["cpf"] = str(exc)

    parsed_birth: date | None = None
    if not birth_date.strip():
        errors["birth_date"] = "Informe sua data de nascimento."
    else:
        try:
            parsed_birth = date.fromisoformat(birth_date.strip())
            validate_adult_birth_date(parsed_birth)
        except ValueError as exc:
            if "Invalid isoformat" in str(exc) or "month must be" in str(exc) or "day is out" in str(exc):
                errors["birth_date"] = "Data de nascimento inválida."
            else:
                errors["birth_date"] = str(exc)

    try:
        validate_password(password, password_confirm)
    except ValueError as exc:
        msg = str(exc)
        if "não conferem" in msg:
            errors["password_confirm"] = msg
        else:
            errors["password"] = msg

    if not accept_terms:
        errors["accept_terms"] = "Você precisa aceitar os Termos de Uso e a Política de Privacidade."

    if clean_email and "email" not in errors:
        existing_email = db.scalar(select(User.id).where(User.email == clean_email))
        if existing_email is not None:
            errors["email"] = "Este e-mail já está cadastrado."

    if clean_cpf and "cpf" not in errors:
        existing_cpf = db.scalar(select(User.id).where(User.cpf == clean_cpf))
        if existing_cpf is not None:
            errors["cpf"] = "Este CPF já está cadastrado."

    if errors:
        ctx["form"] = form_values
        ctx["errors"] = errors
        ctx["form_error"] = "Revise os campos destacados para continuar."
        ctx["next_url"] = safe_next
        return render_page(request, "auth/register.html", ctx, status_code=400)

    assert parsed_birth is not None
    user = User(
        name=clean_name,
        email=clean_email,
        cpf=normalize_cpf(clean_cpf),
        birth_date=parsed_birth,
        password_hash=hash_password(password),
        terms_version=settings.terms_version,
        terms_accepted_at=utcnow(),
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        errors["email"] = "E-mail ou CPF já cadastrado."
        ctx["form"] = form_values
        ctx["errors"] = errors
        ctx["form_error"] = "Não foi possível criar a conta com esses dados."
        ctx["next_url"] = safe_next
        return render_page(request, "auth/register.html", ctx, status_code=400)

    db.refresh(user)
    redirect_to = safe_next_url(next, fallback="/conta")
    response = RedirectResponse(url=redirect_to, status_code=303)
    set_session_cookie(response, user.id, settings=settings)
    return response


@router.get("/entrar", response_class=HTMLResponse)
def login_form(
    request: Request,
    next: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    safe_next = safe_next_url(next, fallback="")
    if ctx["current_user"] is not None:
        return RedirectResponse(url=safe_next or "/conta", status_code=303)
    ctx["form"] = {}
    ctx["form_error"] = None
    ctx["next_url"] = safe_next
    return render_page(request, "auth/login.html", ctx)


@router.post("/entrar", response_class=HTMLResponse)
def login_submit(
    request: Request,
    email: str = Form(default=""),
    password: str = Form(default=""),
    next: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    settings = ctx["settings"]
    if not verify_csrf_token(request.cookies.get(settings.csrf_cookie_name), csrf_token):
        return _csrf_failed_response(request, db)

    safe_next = safe_next_url(next, fallback="")
    normalized_email = (email or "").strip().lower()
    ip_key = f"login:ip:{get_client_ip(request)}"
    email_key = f"login:email:{normalized_email or 'empty'}"

    if login_rate_limiter.is_limited(ip_key) or login_rate_limiter.is_limited(email_key):
        ctx["form"] = {"email": normalized_email}
        ctx["form_error"] = (
            "Muitas tentativas de login falharam. Aguarde 5 minutos e tente novamente."
        )
        ctx["next_url"] = safe_next
        return render_page(request, "auth/login.html", ctx, status_code=429)

    user = db.scalar(select(User).where(User.email == normalized_email))
    if "\x00" in (password or "") or len(password or "") > MAX_PASSWORD_LENGTH:
        dummy_verify_password("too-long")
        valid = False
    elif "\x00" in (email or "") or user is None:
        dummy_verify_password(password)
        valid = False
    else:
        valid = verify_password(user.password_hash, password)

    if not valid or user is None:
        login_rate_limiter.record(ip_key)
        login_rate_limiter.record(email_key)
        ctx["form"] = {"email": normalized_email}
        ctx["form_error"] = "E-mail ou senha incorretos."
        ctx["next_url"] = safe_next
        return render_page(request, "auth/login.html", ctx, status_code=401)

    login_rate_limiter.reset(ip_key)
    login_rate_limiter.reset(email_key)

    redirect_to = safe_next_url(next, fallback="/conta")
    response = RedirectResponse(url=redirect_to, status_code=303)
    set_session_cookie(response, user.id, settings=settings)
    return response


@router.post("/sair")
def logout_submit(
    request: Request,
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    settings = ctx["settings"]
    if not verify_csrf_token(request.cookies.get(settings.csrf_cookie_name), csrf_token):
        return _csrf_failed_response(request, db)

    response = RedirectResponse(url="/entrar", status_code=303)
    clear_session_cookie(response, settings=settings)
    return response


@router.get("/conta", response_class=HTMLResponse)
def account_page(request: Request, db: Session = Depends(get_db)) -> Response:
    ctx = build_base_context(request, db)
    user: User | None = ctx["current_user"]
    if user is None:
        query = urlencode({"next": "/conta"})
        return RedirectResponse(url=f"/entrar?{query}", status_code=303)

    ctx["user_initials"] = _user_initials(user.name)
    ctx["masked_cpf"] = mask_cpf(user.cpf)
    ctx["birth_date_br"] = user.birth_date.strftime("%d/%m/%Y")
    ctx["has_purchased"] = ctx["total_purchased_tickets_count"] > 0
    return render_page(request, "account/index.html", ctx)


@router.get("/recuperar-senha", response_class=HTMLResponse)
def forgot_password_form(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    ctx = build_base_context(request, db)
    ctx["form"] = {}
    ctx["form_error"] = None
    return render_page(request, "auth/forgot.html", ctx)


@router.post("/recuperar-senha", response_class=HTMLResponse)
def forgot_password_submit(
    request: Request,
    email: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    settings = ctx["settings"]
    if not verify_csrf_token(request.cookies.get(settings.csrf_cookie_name), csrf_token):
        return _csrf_failed_response(request, db)

    normalized_email = (email or "").strip().lower()
    ip_key = f"reset:ip:{get_client_ip(request)}"
    email_key = f"reset:email:{normalized_email or 'empty'}"

    if (
        password_reset_rate_limiter.is_limited(ip_key)
        or password_reset_rate_limiter.is_limited(email_key)
    ):
        ctx["form"] = {"email": normalized_email}
        ctx["form_error"] = (
            "Muitas solicitações de recuperação seguidas. Aguarde 10 minutos e tente novamente."
        )
        return render_page(request, "auth/forgot.html", ctx, status_code=429)

    password_reset_rate_limiter.record(ip_key)
    password_reset_rate_limiter.record(email_key)

    try:
        clean_email = validate_email(normalized_email)
    except ValueError:
        ctx["form"] = {"email": normalized_email}
        ctx["form_error"] = "Informe um endereço de e-mail válido."
        return render_page(request, "auth/forgot.html", ctx, status_code=400)

    user = db.scalar(select(User).where(User.email == clean_email))
    if user is not None:
        now = utcnow()
        # Invalidate any previously issued unused tokens for this user.
        db.execute(
            update(PasswordResetToken)
            .where(
                PasswordResetToken.user_id == user.id,
                PasswordResetToken.used_at.is_(None),
            )
            .values(used_at=now)
        )
        raw_token = secrets.token_urlsafe(32)
        reset_entry = PasswordResetToken(
            user_id=user.id,
            token_hash=hash_reset_token(raw_token),
            expires_at=now + timedelta(minutes=settings.password_reset_ttl_minutes),
        )
        db.add(reset_entry)
        db.commit()

        reset_url = f"{settings.base_url.rstrip('/')}/redefinir-senha/{raw_token}"
        sender = get_email_sender(settings)
        send_password_reset_email(
            sender=sender,
            settings=settings,
            event_config=ctx["event_config"],
            to_email=user.email,
            user_name=user.name,
            reset_url=reset_url,
        )

    return RedirectResponse(url="/verifique-email", status_code=303)


@router.get("/verifique-email", response_class=HTMLResponse)
def check_email_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    ctx = build_base_context(request, db)
    return render_page(request, "auth/check_email.html", ctx)


@router.get("/redefinir-senha/{token}", response_class=HTMLResponse)
def reset_password_form(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    ctx = build_base_context(request, db)
    reset_entry = _get_valid_reset_token(db, token)
    if reset_entry is None:
        return render_page(request, "auth/reset_expired.html", ctx, status_code=400)

    ctx["token"] = token
    ctx["errors"] = {}
    ctx["form_error"] = None
    return render_page(request, "auth/reset_password.html", ctx)


@router.post("/redefinir-senha/{token}", response_class=HTMLResponse)
def reset_password_submit(
    token: str,
    request: Request,
    password: str = Form(default=""),
    password_confirm: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    ctx = build_base_context(request, db)
    settings = ctx["settings"]
    if not verify_csrf_token(request.cookies.get(settings.csrf_cookie_name), csrf_token):
        return _csrf_failed_response(request, db)

    reset_entry = _get_valid_reset_token(db, token)
    if reset_entry is None:
        return render_page(request, "auth/reset_expired.html", ctx, status_code=400)

    errors: dict[str, str] = {}
    try:
        validate_password(password, password_confirm)
    except ValueError as exc:
        msg = str(exc)
        if "não conferem" in msg:
            errors["password_confirm"] = msg
        else:
            errors["password"] = msg

    if errors:
        ctx["token"] = token
        ctx["errors"] = errors
        ctx["form_error"] = "Revise os campos destacados para redefinir sua senha."
        return render_page(request, "auth/reset_password.html", ctx, status_code=400)

    user = db.get(User, reset_entry.user_id)
    if user is None:
        return render_page(request, "auth/reset_expired.html", ctx, status_code=400)

    user.password_hash = hash_password(password)
    reset_entry.used_at = utcnow()
    db.commit()

    return RedirectResponse(url="/senha-alterada", status_code=303)


@router.get("/senha-alterada", response_class=HTMLResponse)
def reset_done_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    ctx = build_base_context(request, db)
    return render_page(request, "auth/reset_done.html", ctx)
