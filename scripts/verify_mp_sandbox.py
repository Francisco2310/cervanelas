r"""Diagnostic script to verify Mercado Pago sandbox configuration (never prints secrets).

Usage:
    .\.venv\Scripts\python.exe scripts\verify_mp_sandbox.py
    .\.venv\Scripts\python.exe scripts\verify_mp_sandbox.py --criar-pix-teste
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import get_settings  # noqa: E402
from app.services.mercadopago import MercadoPagoProvider  # noqa: E402
from app.services.payments import PaymentProviderError, PixChargeRequest  # noqa: E402


def _check_webhook_signature_locally(provider: MercadoPagoProvider, secret: str) -> bool:
    sample_id = "ORD01TEST123"
    request_id = "req-diag-001"
    ts = "1700000000"
    manifest = f"id:{sample_id.lower()};request-id:{request_id};ts:{ts};"
    digest = hmac.new(
        secret.encode("utf-8"),
        manifest.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    raw_body = json.dumps({"data": {"id": sample_id}}).encode("utf-8")
    return provider.verify_webhook_signature(
        headers={
            "x-signature": f"ts={ts},v1={digest}",
            "x-request-id": request_id,
        },
        raw_body=raw_body,
        query_params={"data.id": sample_id},
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verifica configuração do Mercado Pago (Orders API) sem expor segredos."
    )
    parser.add_argument(
        "--criar-pix-teste",
        action="store_true",
        help="Cria e consulta uma ordem Pix de R$ 1,00 no Mercado Pago.",
    )
    args = parser.parse_args()

    settings = get_settings()
    print(f"APP_ENV: {settings.app_env}")
    print(f"PAYMENT_PROVIDER: {settings.payment_provider}")
    print(f"MP_API_MODE: {settings.mp_api_mode}")
    print(f"MP_API_BASE_URL: {settings.mp_api_base_url}")

    has_token = bool((settings.mp_access_token or "").strip())
    has_secret = bool((settings.mp_webhook_secret or "").strip())
    print(f"MP_ACCESS_TOKEN configurado: {'SIM' if has_token else 'NÃO'}")
    print(f"MP_WEBHOOK_SECRET configurado: {'SIM' if has_secret else 'NÃO'}")

    provider = MercadoPagoProvider(settings)

    if has_secret:
        ok_sig = _check_webhook_signature_locally(provider, settings.mp_webhook_secret.strip())
        print(f"Validação local de assinatura x-signature: {'OK' if ok_sig else 'FALHOU'}")
        if not ok_sig:
            return 1
    else:
        print("Aviso: MP_WEBHOOK_SECRET vazio — validação local de webhook pulada.")

    if args.criar_pix_teste:
        if not has_token:
            print("Erro: preencha MP_ACCESS_TOKEN no .env para executar --criar-pix-teste.")
            return 2
        req = PixChargeRequest(
            order_id=999999,
            amount=Decimal("1.00"),
            description="Diagnostico Pix Cervanelas",
            payer_email="teste.diagnostico@example.com",
            payer_name="Teste Diagnostico",
            payer_cpf="11144477735",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
        )
        try:
            charge = provider.create_pix_charge(req)
            print(f"Pix de teste criado com sucesso: id={charge.provider_payment_id} status={charge.status}")
            status = provider.get_payment_status(charge.provider_payment_id)
            print(f"Consulta de status realizada: id={status.provider_payment_id} status={status.status}")
        except PaymentProviderError as exc:
            print(f"Falha ao comunicar com o Mercado Pago: {exc.user_message} ({exc})")
            return 3

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
