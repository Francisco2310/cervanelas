"""Payment provider abstraction and dev/test FakePixProvider implementation."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import secrets
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

import qrcode

from app.config import Settings, get_settings

PaymentStatus = Literal["pending", "approved", "expired", "cancelled", "refunded"]
RefundStatus = Literal["approved", "failed"]

FAKE_SIGNATURE_HEADER = "x-fake-signature"


class PaymentProviderError(RuntimeError):
    """Raised when a payment provider call fails or is misconfigured."""

    def __init__(
        self,
        message: str,
        user_message: str = (
            "Não foi possível comunicar com o provedor de pagamento no momento. "
            "Tente novamente em instantes."
        ),
    ) -> None:
        super().__init__(message)
        self.user_message = user_message


@dataclass(frozen=True)
class PixChargeRequest:
    order_id: int
    amount: Decimal
    description: str
    payer_email: str
    payer_name: str
    payer_cpf: str
    expires_at: datetime


@dataclass(frozen=True)
class PixChargeResult:
    provider_payment_id: str
    status: str
    qr_code_data_uri: str
    copy_paste_code: str
    expires_at: datetime


@dataclass(frozen=True)
class PaymentStatusResult:
    provider_payment_id: str
    status: PaymentStatus


@dataclass(frozen=True)
class RefundResult:
    provider_refund_id: str
    status: RefundStatus
    amount: Decimal


def sign_fake_webhook_payload(raw_body: bytes, secret: str) -> str:
    """Compute the HMAC-SHA256 signature header value for simulated webhooks."""
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _build_fake_copy_paste(provider_payment_id: str, amount: Decimal) -> str:
    amount_str = f"{amount:.2f}"
    # Deterministic EMV-like simulated Pix Copia-e-Cola payload for dev/test.
    payload = (
        f"00020126580014BR.GOV.BCB.PIX0136{provider_payment_id[:36]}"
        f"52040000530398654{len(amount_str):02d}{amount_str}"
        f"5802BR5920REPUBLICA SO KANELAS6009SAO PAULO62070503***6304"
    )
    crc = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:4].upper()
    return f"{payload}{crc}"


def _build_qr_data_uri(payload: str) -> str:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#141112", back_color="#FFFFFF")
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


class PaymentProvider(ABC):
    """Interface for payment providers (FakePix in dev/test, Mercado Pago in prod)."""

    @abstractmethod
    def create_pix_charge(self, req: PixChargeRequest) -> PixChargeResult:
        """Create a Pix charge and return QR data and provider payment ID."""

    @abstractmethod
    def get_payment_status(self, provider_payment_id: str) -> PaymentStatusResult:
        """Fetch current payment status directly from the provider."""

    @abstractmethod
    def verify_webhook_signature(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        query_params: Mapping[str, str],
    ) -> bool:
        """Validate authenticity of an incoming webhook notification."""

    @abstractmethod
    def refund_payment(self, provider_payment_id: str, amount: Decimal) -> RefundResult:
        """Request a full or partial refund for an approved payment."""


class FakePixProvider(PaymentProvider):
    """In-memory simulated Pix provider. Strictly blocked when APP_ENV=prod."""

    def __init__(self, settings: Settings | None = None) -> None:
        cfg = settings or get_settings()
        if cfg.app_env == "prod":
            raise RuntimeError("FakePixProvider cannot be used when APP_ENV=prod.")
        self._secret = cfg.webhook_secret
        self._statuses: dict[str, PaymentStatus] = {}
        self._fail_refunds: bool = False

    def _assert_not_prod(self) -> None:
        if get_settings().app_env == "prod":
            raise RuntimeError("FakePixProvider cannot be used when APP_ENV=prod.")

    def create_pix_charge(self, req: PixChargeRequest) -> PixChargeResult:
        self._assert_not_prod()
        provider_payment_id = f"fake_pix_{secrets.token_hex(10)}"
        copy_paste_code = _build_fake_copy_paste(provider_payment_id, req.amount)
        qr_code_data_uri = _build_qr_data_uri(copy_paste_code)
        self._statuses[provider_payment_id] = "pending"
        return PixChargeResult(
            provider_payment_id=provider_payment_id,
            status="pending",
            qr_code_data_uri=qr_code_data_uri,
            copy_paste_code=copy_paste_code,
            expires_at=req.expires_at,
        )

    def get_payment_status(self, provider_payment_id: str) -> PaymentStatusResult:
        self._assert_not_prod()
        status = self._statuses.get(provider_payment_id, "pending")
        return PaymentStatusResult(provider_payment_id=provider_payment_id, status=status)

    def verify_webhook_signature(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        query_params: Mapping[str, str],
    ) -> bool:
        self._assert_not_prod()
        provided = ""
        for key, value in headers.items():
            if key.lower() == FAKE_SIGNATURE_HEADER:
                provided = value.strip()
                break
        if not provided:
            return False
        secret = get_settings().webhook_secret or self._secret
        expected = sign_fake_webhook_payload(raw_body, secret)
        return hmac.compare_digest(provided, expected)

    def refund_payment(self, provider_payment_id: str, amount: Decimal) -> RefundResult:
        self._assert_not_prod()
        if self._fail_refunds:
            return RefundResult(
                provider_refund_id="",
                status="failed",
                amount=amount,
            )
        return RefundResult(
            provider_refund_id=f"fake_refund_{secrets.token_hex(8)}",
            status="approved",
            amount=amount,
        )

    def set_fail_refunds(self, fail: bool) -> None:
        self._assert_not_prod()
        self._fail_refunds = bool(fail)

    def set_simulated_status(self, provider_payment_id: str, status: PaymentStatus) -> None:
        self._assert_not_prod()
        self._statuses[provider_payment_id] = status

    def reset(self) -> None:
        self._statuses.clear()
        self._fail_refunds = False


_fake_provider_instance: FakePixProvider | None = None


def get_payment_provider(settings: Settings | None = None) -> PaymentProvider:
    """Resolve the configured PaymentProvider."""
    global _fake_provider_instance
    cfg = settings or get_settings()
    if cfg.payment_provider == "fake":
        if cfg.app_env == "prod":
            raise RuntimeError("FakePixProvider cannot be used when APP_ENV=prod.")
        if _fake_provider_instance is None:
            _fake_provider_instance = FakePixProvider(cfg)
        return _fake_provider_instance
    if cfg.payment_provider == "mercadopago":
        from app.services.mercadopago import MercadoPagoProvider

        return MercadoPagoProvider(cfg)
    raise PaymentProviderError(
        f"Unsupported payment provider: {cfg.payment_provider}",
        user_message="Provedor de pagamento não suportado.",
    )


def reset_fake_provider() -> None:
    """Clear simulated in-memory statuses (intended for tests)."""
    global _fake_provider_instance
    if _fake_provider_instance is not None:
        _fake_provider_instance.reset()
