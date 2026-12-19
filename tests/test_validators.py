"""Unit tests for CPF, age 18+, email, and password validators."""

from __future__ import annotations

from datetime import date

import pytest

from app.services.validators import (
    calculate_age,
    mask_cpf,
    normalize_cpf,
    validate_adult_birth_date,
    validate_cpf,
    validate_email,
    validate_password,
)


def test_cpf_valid_and_normalization() -> None:
    assert normalize_cpf("529.982.247-25") == "52998224725"
    assert validate_cpf("529.982.247-25") == "52998224725"
    assert validate_cpf("52998224725") == "52998224725"
    assert mask_cpf("52998224725") == "***.982.247-**"


@pytest.mark.parametrize(
    "bad_cpf",
    [
        "",
        "123",
        "123456789012",
        "00000000000",
        "111.111.111-11",
        "99999999999",
        "529.982.247-24",
        "529.982.247-15",
    ],
)
def test_cpf_invalid_rejected(bad_cpf: str) -> None:
    with pytest.raises(ValueError):
        validate_cpf(bad_cpf)


def test_age_calculation_and_feb_29() -> None:
    # Exact 18th birthday
    assert calculate_age(date(2008, 12, 19), today=date(2026, 12, 19)) == 18
    # Day before 18th birthday
    assert calculate_age(date(2008, 12, 20), today=date(2026, 12, 19)) == 17
    # Born on Feb 29, 2004: on Feb 28, 2022 still 17; on Mar 1, 2022 turns 18
    assert calculate_age(date(2004, 2, 29), today=date(2022, 2, 28)) == 17
    assert calculate_age(date(2004, 2, 29), today=date(2022, 3, 1)) == 18


def test_validate_adult_birth_date() -> None:
    ref = date(2026, 12, 19)
    assert validate_adult_birth_date(date(2008, 12, 19), today=ref) == date(2008, 12, 19)

    with pytest.raises(ValueError, match="maiores de 18"):
        validate_adult_birth_date(date(2008, 12, 20), today=ref)

    with pytest.raises(ValueError, match="maiores de 18"):
        validate_adult_birth_date(date(2004, 2, 29), today=date(2022, 2, 28))

    with pytest.raises(ValueError, match="inválida"):
        validate_adult_birth_date(date(2027, 1, 1), today=ref)

    with pytest.raises(ValueError, match="inválida"):
        validate_adult_birth_date(date(1890, 1, 1), today=ref)


def test_email_and_password_validators() -> None:
    assert validate_email("  Usuario@Exemplo.COM  ") == "usuario@exemplo.com"
    with pytest.raises(ValueError):
        validate_email("sem-arroba.com")

    validate_password("senhaSegura123", "senhaSegura123")
    with pytest.raises(ValueError, match="8 caracteres"):
        validate_password("curta", "curta")
    with pytest.raises(ValueError, match="não conferem"):
        validate_password("senhaSegura123", "outraSenha123")
