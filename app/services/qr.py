"""QR code PNG generator with centered brand medallion (ERROR_CORRECT_H)."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Literal

import qrcode
from PIL import Image

from app.config import get_settings

QrColor = Literal["burgundy", "charcoal"]

_QR_COLORS: dict[QrColor, tuple[int, int, int]] = {
    "burgundy": (0x7F, 0x0E, 0x1D),
    "charcoal": (0x14, 0x11, 0x12),
}


def generate_ticket_qr_png(
    data: str,
    *,
    color: QrColor = "burgundy",
    box_size: int = 12,
    border: int = 4,
    logo_ratio: float = 0.19,
    logo_path: Path | None = None,
) -> bytes:
    """Render a crisp PNG QR code with high error correction and centered brand mark.

    Args:
        data: URL or payload to encode.
        color: Foreground module color ("burgundy" or "charcoal").
        box_size: Pixels per QR module.
        border: Quiet zone thickness in modules (minimum 4 recommended).
        logo_ratio: Maximum logo width as a fraction of the QR image width (<= 0.20).
        logo_path: Optional override path for the centered PNG logo.
    """
    if logo_ratio > 0.20:
        raise ValueError("logo_ratio must be <= 0.20 to preserve reliable scanning.")

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=box_size,
        border=border,
    )
    qr.add_data(data)
    qr.make(fit=True)

    fill_rgb = _QR_COLORS[color]
    qr_img = qr.make_image(fill_color=fill_rgb, back_color=(255, 255, 255)).convert("RGBA")

    resolved_logo = logo_path or get_settings().brand_mark_png_path
    if resolved_logo.exists():
        with Image.open(resolved_logo).convert("RGBA") as raw_logo:
            qr_w, qr_h = qr_img.size
            target_size = max(32, int(round(min(qr_w, qr_h) * logo_ratio)))
            logo = raw_logo.resize((target_size, target_size), Image.Resampling.LANCZOS)
            pos = ((qr_w - target_size) // 2, (qr_h - target_size) // 2)
            qr_img.alpha_composite(logo, dest=pos)

    buf = BytesIO()
    qr_img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()
