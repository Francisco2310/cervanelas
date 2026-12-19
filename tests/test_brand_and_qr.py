"""Tests for generated brand assets and QR code decodability with centered crest."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from app.services.qr import generate_ticket_qr_png

BRAND_DIR = Path(__file__).resolve().parents[1] / "app" / "static" / "brand"

REQUIRED_BRAND_FILES = [
    "brasao-claro.svg",
    "brasao-escuro.svg",
    "marca.svg",
    "marca-escura.svg",
    "marca-qr.svg",
    "marca-512.png",
    "favicon.svg",
    "favicon.ico",
]


def test_all_brand_assets_exist_and_are_valid() -> None:
    for filename in REQUIRED_BRAND_FILES:
        path = BRAND_DIR / filename
        assert path.exists(), f"Missing brand asset: {path}"
        assert path.stat().st_size > 100, f"Brand asset too small: {path}"

    for svg_name in (
        "brasao-claro.svg",
        "brasao-escuro.svg",
        "marca.svg",
        "marca-escura.svg",
        "marca-qr.svg",
        "favicon.svg",
    ):
        text = (BRAND_DIR / svg_name).read_text(encoding="utf-8")
        assert "<svg" in text
        assert "<path" in text
        assert "Presidente Dimmy" not in text

    with Image.open(BRAND_DIR / "marca-512.png") as png:
        assert png.size == (512, 512)


def test_qr_code_with_centered_crest_is_decodable() -> None:
    payload = "https://exemplo.test/t/abc123token-so-kanelas-fase1"
    detector = cv2.QRCodeDetector()

    for color in ("burgundy", "charcoal"):
        png_bytes = generate_ticket_qr_png(payload, color=color)
        arr = np.frombuffer(png_bytes, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        assert img is not None

        decoded, _points, _straight = detector.detectAndDecode(img)
        assert decoded == payload, f"QR ({color}) failed to decode cleanly: got {decoded!r}"
