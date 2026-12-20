"""CLI preflight checker for staging and production readiness."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import get_settings  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.seed import ensure_seed_data  # noqa: E402
from app.services.readiness import build_event_readiness_report  # noqa: E402

_STATUS_TAG = {
    "ok": "[OK]     ",
    "warn": "[AVISO]  ",
    "blocker": "[BLOQUEIO]",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verifica prontidão de staging ou produção (sem exibir segredos)."
    )
    parser.add_argument(
        "--mode",
        choices=("staging", "prod"),
        default="staging",
        help="Modo de verificação: staging (padrão) ou prod (falha com blocker/placeholder).",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        cfg = ensure_seed_data(db)
        report = build_event_readiness_report(db, settings, cfg)

    print(f"=== Preflight Check — Só Kanelas: Cervanelas (modo={args.mode}) ===")
    print(f"Webhook URL esperada: {report['webhook_url']}")
    print("")
    for item in report["items"]:
        tag = _STATUS_TAG.get(item["status"], "[?]      ")
        print(f"{tag} [{item['category']}] {item['label']}: {item['detail']}")

    print("")
    print(
        f"Resumo: {report['ok_count']} ok | "
        f"{report['warnings_count']} aviso(s) | "
        f"{report['blockers_count']} bloqueio(s)"
    )
    pending = report["pending_placeholders"]
    if pending:
        print(f"Placeholders pendentes ({len(pending)}): {', '.join(pending)}")

    if args.mode == "prod" and (report["blockers_count"] > 0 or len(pending) > 0):
        print("\nFALHA: resolva os bloqueios e placeholders pendentes antes de ir para produção.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
