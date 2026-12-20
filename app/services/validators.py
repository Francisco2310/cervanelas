"""Input validation and normalization helpers (CPF, age 18+, email, password)."""

from __future__ import annotations

import re
from datetime import date

EMAIL_RE = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
MAX_EMAIL_LENGTH = 254
MAX_NAME_LENGTH = 160
MAX_AGE_YEARS = 120


def normalize_cpf(raw: str) -> str:
    """Strip non-digit characters from a raw CPF string."""
    return re.sub(r"\D+", "", raw or "")


def validate_cpf(raw: str) -> str:
    """Validate a Brazilian CPF and return the canonical 11-digit string."""
    if not raw or "\x00" in raw:
        raise ValueError("CPF inválido.")
    digits = normalize_cpf(raw)
    if len(digits) != 11:
        raise ValueError("Informe um CPF válido com 11 dígitos.")
    if digits == digits[0] * 11:
        raise ValueError("CPF inválido.")

    first_sum = sum(int(digits[i]) * (10 - i) for i in range(9))
    first_digit = (first_sum * 10) % 11
    if first_digit == 10:
        first_digit = 0
    if first_digit != int(digits[9]):
        raise ValueError("CPF inválido.")

    second_sum = sum(int(digits[i]) * (11 - i) for i in range(10))
    second_digit = (second_sum * 10) % 11
    if second_digit == 10:
        second_digit = 0
    if second_digit != int(digits[10]):
        raise ValueError("CPF inválido.")

    return digits


def mask_cpf(cpf_digits: str) -> str:
    """Mask a canonical 11-digit CPF for LGPD-safe display: ***.456.789-**."""
    digits = normalize_cpf(cpf_digits)
    if len(digits) != 11:
        return "***.***.***-**"
    return f"***.{digits[3:6]}.{digits[6:9]}-**"


def format_cpf(cpf_digits: str) -> str:
    """Format an 11-digit CPF as XXX.XXX.XXX-XX for admin/export display."""
    digits = normalize_cpf(cpf_digits)
    if len(digits) != 11:
        return cpf_digits or ""
    return f"{digits[0:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:11]}"


def calculate_age(birth_date: date, today: date | None = None) -> int:
    """Calculate completed age in years, handling Feb 29 birthdays correctly."""
    ref = today or date.today()
    years = ref.year - birth_date.year
    if (ref.month, ref.day) < (birth_date.month, birth_date.day):
        years -= 1
    return years


def validate_adult_birth_date(birth_date: date, today: date | None = None) -> date:
    """Validate birth date: not in the future, <= 120 years ago, and age >= 18."""
    ref = today or date.today()
    if birth_date > ref:
        raise ValueError("Data de nascimento inválida.")
    age = calculate_age(birth_date, today=ref)
    if age > MAX_AGE_YEARS:
        raise ValueError("Data de nascimento inválida.")
    if age < 18:
        raise ValueError("Cadastro permitido apenas para maiores de 18 anos.")
    return birth_date


def validate_email(raw: str) -> str:
    """Normalize and validate an email address."""
    if not raw or "\x00" in raw:
        raise ValueError("Informe um endereço de e-mail válido.")
    email = raw.strip().lower()
    if not email or len(email) > MAX_EMAIL_LENGTH or not EMAIL_RE.match(email):
        raise ValueError("Informe um endereço de e-mail válido.")
    return email


def validate_password(password: str, password_confirm: str | None = None) -> None:
    """Validate password length and optional confirmation match."""
    if not password or "\x00" in password:
        raise ValueError("Senha inválida.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"A senha deve ter pelo menos {MIN_PASSWORD_LENGTH} caracteres.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"A senha deve ter no máximo {MAX_PASSWORD_LENGTH} caracteres.")
    if password_confirm is not None and password != password_confirm:
        raise ValueError("As senhas não conferem.")
