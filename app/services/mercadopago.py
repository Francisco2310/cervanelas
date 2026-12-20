"""Mercado Pago payment provider (Orders API /v1/orders + legacy Payments API)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.services.payments import (
    PaymentProvider,
    PaymentProviderError,
    PaymentStatus,
    PaymentStatusResult,
    PixChargeRequest,
    PixChargeResult,
    RefundResult,
    _build_qr_data_uri,
)

logger = logging.getLogger(__name__)

BRT_TZ = timezone(timedelta(hours=-3))
MIN_EXPIRATION_MINUTES = 3


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_mp_expiration_duration(expires_at: datetime, now: datetime | None = None) -> str:
    """Format expiration delta as ISO-8601 duration required by Orders API (min PT3M)."""
    ref = _as_utc(now) if now is not None else datetime.now(timezone.utc)
    target = _as_utc(expires_at)
    delta_seconds = (target - ref).total_seconds()
    total_minutes = max(MIN_EXPIRATION_MINUTES, math.ceil(delta_seconds / 60.0))

    days, rem_minutes = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem_minutes, 60)

    if days > 0:
        time_part = ""
        if hours > 0:
            time_part += f"{hours}H"
        if minutes > 0:
            time_part += f"{minutes}M"
        return f"P{days}DT{time_part}" if time_part else f"P{days}D"

    parts = []
    if hours > 0:
        parts.append(f"{hours}H")
    if minutes > 0 or not parts:
        parts.append(f"{minutes}M")
    return f"PT{''.join(parts)}"


def _split_payer_name(full_name: str) -> tuple[str, str]:
    parts = [part for part in (full_name or "").strip().split() if part]
    if not parts:
        return "Cliente", "Cliente"
    if len(parts) == 1:
        return parts[0], "Cliente"
    return parts[0], " ".join(parts[1:])


def _digits_only(value: str) -> str:
    return "".join(ch for ch in (value or "") if ch.isdigit())


def _quantize_amount(amount: Decimal | str | float | int) -> Decimal:
    return Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _get_header_ci(headers: Mapping[str, str], target: str) -> str:
    target_lower = target.lower()
    for key, value in headers.items():
        if key.lower() == target_lower:
            return str(value).strip()
    return ""


def _parse_signature_header(header_value: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in (header_value or "").split(","):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        key = k.strip().lower()
        val = v.strip()
        if key and val:
            parsed[key] = val
    return parsed


def _normalize_qr_data_uri(qr_base64: str, copy_paste_code: str) -> str:
    cleaned = (qr_base64 or "").strip()
    if cleaned:
        if cleaned.startswith("data:image/"):
            return cleaned
        return f"data:image/png;base64,{cleaned}"
    if copy_paste_code:
        return _build_qr_data_uri(copy_paste_code)
    return ""


def _map_order_status(order_status: str, tx_status: str) -> PaymentStatus:
    ost = (order_status or "").strip().lower()
    tst = (tx_status or "").strip().lower()
    if ost in ("processed", "partially_refunded") or tst in ("processed", "approved"):
        return "approved"
    if ost == "refunded":
        return "refunded"
    if ost == "expired" or tst == "expired":
        return "expired"
    if ost in ("canceled", "cancelled", "failed") or tst in (
        "canceled",
        "cancelled",
        "failed",
        "rejected",
    ):
        return "cancelled"
    return "pending"


def _map_legacy_payment_status(status: str) -> PaymentStatus:
    st = (status or "").strip().lower()
    if st == "approved":
        return "approved"
    if st == "refunded":
        return "refunded"
    if st in ("cancelled", "canceled", "rejected"):
        return "expired"
    return "pending"


class MercadoPagoProvider(PaymentProvider):
    """Mercado Pago integration supporting Orders API (default) and legacy Payments API."""

    def __init__(
        self,
        settings: Settings | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._transport = transport

    @property
    def _base_url(self) -> str:
        return self._settings.mp_api_base_url.rstrip("/")

    def _require_access_token(self) -> str:
        token = (self._settings.mp_access_token or "").strip()
        if not token:
            raise PaymentProviderError(
                "MP_ACCESS_TOKEN is not configured.",
                user_message=(
                    "A integração com o Mercado Pago não está configurada no servidor. "
                    "Tente novamente mais tarde."
                ),
            )
        return token

    def _build_client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self._base_url,
            timeout=self._settings.mp_timeout_seconds,
            transport=self._transport,
        )

    def _auth_headers(
        self,
        *,
        idempotency_key: str | None = None,
        render_in_process_refunds: bool = False,
        json_content: bool = False,
    ) -> dict[str, str]:
        token = self._require_access_token()
        headers = {"Authorization": f"Bearer {token}"}
        if json_content:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key
        if render_in_process_refunds:
            headers["X-Render-In-Process-Refunds"] = "true"
        return headers

    def _is_order_id(self, provider_payment_id: str) -> bool:
        pid = (provider_payment_id or "").strip()
        if pid.upper().startswith("ORD"):
            return True
        if self._settings.mp_api_mode == "orders" and not pid.isdigit():
            return True
        return False

    def create_pix_charge(self, req: PixChargeRequest) -> PixChargeResult:
        self._require_access_token()
        if self._settings.mp_api_mode == "payments":
            return self._create_legacy_payment_pix(req)
        return self._create_order_pix(req)

    def _create_order_pix(self, req: PixChargeRequest) -> PixChargeResult:
        amount = _quantize_amount(req.amount)
        first_name, last_name = _split_payer_name(req.payer_name)
        cpf_digits = _digits_only(req.payer_cpf)
        expiration_time = _format_mp_expiration_duration(req.expires_at)

        payload: dict[str, Any] = {
            "type": "online",
            "processing_mode": "automatic",
            "total_amount": f"{amount:.2f}",
            "external_reference": f"order_{req.order_id}",
            "payer": {
                "email": req.payer_email,
                "first_name": first_name,
                "last_name": last_name,
                "identification": {
                    "type": "CPF",
                    "number": cpf_digits,
                },
            },
            "transactions": {
                "payments": [
                    {
                        "amount": f"{amount:.2f}",
                        "expiration_time": expiration_time,
                        "payment_method": {
                            "id": "pix",
                            "type": "bank_transfer",
                        },
                    }
                ]
            },
        }

        headers = self._auth_headers(
            idempotency_key=str(uuid.uuid4()),
            json_content=True,
        )
        try:
            with self._build_client() as client:
                response = client.post("/v1/orders", headers=headers, json=payload)
        except httpx.HTTPError as exc:
            logger.warning("Mercado Pago POST /v1/orders network error: %s", type(exc).__name__)
            raise PaymentProviderError(
                f"Mercado Pago network error: {type(exc).__name__}",
                user_message="Falha de conexão com o Mercado Pago ao gerar o Pix. Tente novamente.",
            ) from exc

        if response.status_code not in (200, 201):
            logger.warning("Mercado Pago POST /v1/orders failed with status %s", response.status_code)
            raise PaymentProviderError(
                f"Mercado Pago Orders API returned HTTP {response.status_code}",
                user_message=(
                    "Não foi possível gerar o código Pix no Mercado Pago agora. "
                    "Tente novamente em instantes."
                ),
            )

        data = response.json()
        provider_payment_id = str(data.get("id") or "").strip()
        payments_list = (data.get("transactions") or {}).get("payments") or []
        first_tx = payments_list[0] if payments_list and isinstance(payments_list[0], dict) else {}
        pm = first_tx.get("payment_method") or {}
        copy_paste = str(pm.get("qr_code") or "").strip()
        qr_base64 = str(pm.get("qr_code_base64") or "").strip()

        if not provider_payment_id:
            raise PaymentProviderError(
                "Mercado Pago Orders API response missing order id.",
                user_message="Resposta inválida do Mercado Pago ao gerar o Pix.",
            )

        qr_data_uri = _normalize_qr_data_uri(qr_base64, copy_paste)
        return PixChargeResult(
            provider_payment_id=provider_payment_id,
            status=str(data.get("status") or "pending"),
            qr_code_data_uri=qr_data_uri,
            copy_paste_code=copy_paste,
            expires_at=req.expires_at,
        )

    def _create_legacy_payment_pix(self, req: PixChargeRequest) -> PixChargeResult:
        amount = _quantize_amount(req.amount)
        first_name, last_name = _split_payer_name(req.payer_name)
        cpf_digits = _digits_only(req.payer_cpf)
        date_of_expiration = _as_utc(req.expires_at).astimezone(BRT_TZ).isoformat(
            timespec="milliseconds"
        )

        payload: dict[str, Any] = {
            "transaction_amount": float(amount),
            "payment_method_id": "pix",
            "date_of_expiration": date_of_expiration,
            "external_reference": f"order_{req.order_id}",
            "description": req.description,
            "payer": {
                "email": req.payer_email,
                "first_name": first_name,
                "last_name": last_name,
                "identification": {
                    "type": "CPF",
                    "number": cpf_digits,
                },
            },
        }

        headers = self._auth_headers(
            idempotency_key=str(uuid.uuid4()),
            json_content=True,
        )
        try:
            with self._build_client() as client:
                response = client.post("/v1/payments", headers=headers, json=payload)
        except httpx.HTTPError as exc:
            logger.warning("Mercado Pago POST /v1/payments network error: %s", type(exc).__name__)
            raise PaymentProviderError(
                f"Mercado Pago network error: {type(exc).__name__}",
                user_message="Falha de conexão com o Mercado Pago ao gerar o Pix. Tente novamente.",
            ) from exc

        if response.status_code not in (200, 201):
            logger.warning(
                "Mercado Pago POST /v1/payments failed with status %s", response.status_code
            )
            raise PaymentProviderError(
                f"Mercado Pago Payments API returned HTTP {response.status_code}",
                user_message=(
                    "Não foi possível gerar o código Pix no Mercado Pago agora. "
                    "Tente novamente em instantes."
                ),
            )

        data = response.json()
        provider_payment_id = str(data.get("id") or "").strip()
        tx_data = (data.get("point_of_interaction") or {}).get("transaction_data") or {}
        copy_paste = str(tx_data.get("qr_code") or "").strip()
        qr_base64 = str(tx_data.get("qr_code_base64") or "").strip()

        if not provider_payment_id:
            raise PaymentProviderError(
                "Mercado Pago Payments API response missing payment id.",
                user_message="Resposta inválida do Mercado Pago ao gerar o Pix.",
            )

        qr_data_uri = _normalize_qr_data_uri(qr_base64, copy_paste)
        return PixChargeResult(
            provider_payment_id=provider_payment_id,
            status=str(data.get("status") or "pending"),
            qr_code_data_uri=qr_data_uri,
            copy_paste_code=copy_paste,
            expires_at=req.expires_at,
        )

    def get_payment_status(self, provider_payment_id: str) -> PaymentStatusResult:
        self._require_access_token()
        if self._is_order_id(provider_payment_id):
            return self._get_order_status(provider_payment_id)
        return self._get_legacy_payment_status(provider_payment_id)

    def _get_order_status(self, order_id: str) -> PaymentStatusResult:
        headers = self._auth_headers()
        try:
            with self._build_client() as client:
                response = client.get(f"/v1/orders/{order_id}", headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Mercado Pago GET /v1/orders error: %s", type(exc).__name__)
            raise PaymentProviderError(
                f"Mercado Pago network error: {type(exc).__name__}",
                user_message="Falha de conexão ao consultar o status do pagamento.",
            ) from exc

        if response.status_code != 200:
            logger.warning(
                "Mercado Pago GET /v1/orders/%s failed with status %s",
                order_id,
                response.status_code,
            )
            raise PaymentProviderError(
                f"Mercado Pago GET order returned HTTP {response.status_code}",
                user_message="Não foi possível consultar o status do pagamento no Mercado Pago.",
            )

        data = response.json()
        order_status = str(data.get("status") or "")
        payments_list = (data.get("transactions") or {}).get("payments") or []
        tx_status = (
            str(payments_list[0].get("status") or "")
            if payments_list and isinstance(payments_list[0], dict)
            else ""
        )
        mapped = _map_order_status(order_status, tx_status)
        return PaymentStatusResult(provider_payment_id=order_id, status=mapped)

    def _get_legacy_payment_status(self, payment_id: str) -> PaymentStatusResult:
        headers = self._auth_headers()
        try:
            with self._build_client() as client:
                response = client.get(f"/v1/payments/{payment_id}", headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Mercado Pago GET /v1/payments error: %s", type(exc).__name__)
            raise PaymentProviderError(
                f"Mercado Pago network error: {type(exc).__name__}",
                user_message="Falha de conexão ao consultar o status do pagamento.",
            ) from exc

        if response.status_code != 200:
            logger.warning(
                "Mercado Pago GET /v1/payments/%s failed with status %s",
                payment_id,
                response.status_code,
            )
            raise PaymentProviderError(
                f"Mercado Pago GET payment returned HTTP {response.status_code}",
                user_message="Não foi possível consultar o status do pagamento no Mercado Pago.",
            )

        data = response.json()
        mapped = _map_legacy_payment_status(str(data.get("status") or ""))
        return PaymentStatusResult(provider_payment_id=payment_id, status=mapped)

    def refund_payment(self, provider_payment_id: str, amount: Decimal) -> RefundResult:
        quantized = _quantize_amount(amount)
        if not (self._settings.mp_access_token or "").strip():
            logger.warning("Mercado Pago refund attempted without MP_ACCESS_TOKEN.")
            return RefundResult(provider_refund_id="", status="failed", amount=quantized)

        if self._is_order_id(provider_payment_id):
            return self._refund_order(provider_payment_id, quantized)
        return self._refund_legacy_payment(provider_payment_id, quantized)

    def _refund_order(self, order_id: str, amount: Decimal) -> RefundResult:
        try:
            with self._build_client() as client:
                get_resp = client.get(f"/v1/orders/{order_id}", headers=self._auth_headers())
                if get_resp.status_code != 200:
                    logger.warning(
                        "Mercado Pago GET /v1/orders/%s before refund failed with status %s",
                        order_id,
                        get_resp.status_code,
                    )
                    return RefundResult(provider_refund_id="", status="failed", amount=amount)

                order_data = get_resp.json()
                transactions = order_data.get("transactions") or {}
                payments_list = transactions.get("payments") or []
                existing_refunds = transactions.get("refunds") or []
                tx_id = (
                    str(payments_list[0].get("id") or "").strip()
                    if payments_list and isinstance(payments_list[0], dict)
                    else ""
                )
                try:
                    order_total = _quantize_amount(order_data.get("total_amount") or "0.00")
                except (InvalidOperation, ValueError):
                    order_total = Decimal("0.00")

                is_full_refund = (
                    order_total > Decimal("0.00")
                    and amount >= order_total
                    and not existing_refunds
                )
                headers = self._auth_headers(
                    idempotency_key=str(uuid.uuid4()),
                    render_in_process_refunds=True,
                    json_content=not is_full_refund,
                )

                if is_full_refund:
                    refund_resp = client.post(
                        f"/v1/orders/{order_id}/refund",
                        headers=headers,
                    )
                else:
                    if not tx_id:
                        logger.warning(
                            "Mercado Pago order %s missing payment transaction id for partial refund",
                            order_id,
                        )
                        return RefundResult(provider_refund_id="", status="failed", amount=amount)
                    body = {
                        "transactions": [
                            {
                                "id": tx_id,
                                "amount": f"{amount:.2f}",
                            }
                        ]
                    }
                    refund_resp = client.post(
                        f"/v1/orders/{order_id}/refund",
                        headers=headers,
                        json=body,
                    )
        except httpx.HTTPError as exc:
            logger.warning("Mercado Pago refund order network error: %s", type(exc).__name__)
            return RefundResult(provider_refund_id="", status="failed", amount=amount)

        if refund_resp.status_code not in (200, 201):
            logger.warning(
                "Mercado Pago POST /v1/orders/%s/refund failed with status %s",
                order_id,
                refund_resp.status_code,
            )
            return RefundResult(provider_refund_id="", status="failed", amount=amount)

        data = refund_resp.json()
        refunds_list = (data.get("transactions") or {}).get("refunds") or []
        refund_obj = (
            refunds_list[-1]
            if refunds_list and isinstance(refunds_list[-1], dict)
            else data
        )
        refund_id = str(refund_obj.get("id") or data.get("id") or "").strip()
        refund_status = str(refund_obj.get("status") or data.get("status") or "").strip().lower()

        if refund_status in ("processed", "approved", "in_process"):
            return RefundResult(
                provider_refund_id=refund_id,
                status="approved",
                amount=amount,
            )
        return RefundResult(provider_refund_id=refund_id, status="failed", amount=amount)

    def _refund_legacy_payment(self, payment_id: str, amount: Decimal) -> RefundResult:
        headers = self._auth_headers(
            idempotency_key=str(uuid.uuid4()),
            render_in_process_refunds=True,
            json_content=True,
        )
        try:
            with self._build_client() as client:
                response = client.post(
                    f"/v1/payments/{payment_id}/refunds",
                    headers=headers,
                    json={"amount": float(amount)},
                )
        except httpx.HTTPError as exc:
            logger.warning("Mercado Pago refund payment network error: %s", type(exc).__name__)
            return RefundResult(provider_refund_id="", status="failed", amount=amount)

        if response.status_code not in (200, 201):
            logger.warning(
                "Mercado Pago POST /v1/payments/%s/refunds failed with status %s",
                payment_id,
                response.status_code,
            )
            return RefundResult(provider_refund_id="", status="failed", amount=amount)

        data = response.json()
        refund_id = str(data.get("id") or "").strip()
        refund_status = str(data.get("status") or "").strip().lower()
        if refund_status in ("approved", "processed", "in_process"):
            return RefundResult(
                provider_refund_id=refund_id,
                status="approved",
                amount=amount,
            )
        return RefundResult(provider_refund_id=refund_id, status="failed", amount=amount)

    def verify_webhook_signature(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        query_params: Mapping[str, str],
    ) -> bool:
        secret = (self._settings.mp_webhook_secret or "").strip()
        if not secret:
            return False

        x_signature = _get_header_ci(headers, "x-signature")
        x_request_id = _get_header_ci(headers, "x-request-id")
        if not x_signature:
            return False

        sig_parts = _parse_signature_header(x_signature)
        ts = sig_parts.get("ts", "")
        v1 = sig_parts.get("v1", "").lower()
        if not ts or not v1:
            return False

        data_id = str(query_params.get("data.id") or query_params.get("id") or "").strip()
        if not data_id and raw_body:
            try:
                parsed_body = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed_body, dict):
                    data_obj = parsed_body.get("data")
                    if isinstance(data_obj, dict) and data_obj.get("id") is not None:
                        data_id = str(data_obj["id"]).strip()
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
        data_id = data_id.lower()

        manifest_parts: list[str] = []
        if data_id:
            manifest_parts.append(f"id:{data_id};")
        if x_request_id:
            manifest_parts.append(f"request-id:{x_request_id};")
        manifest_parts.append(f"ts:{ts};")
        manifest = "".join(manifest_parts)

        expected = hmac.new(
            secret.encode("utf-8"),
            manifest.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest().lower()
        return hmac.compare_digest(expected, v1)
