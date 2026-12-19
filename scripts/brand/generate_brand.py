"""Generate vectorized crest SVGs and favicon assets from referencias/brasao-base.jpg.

Outputs written to app/static/brand/:
  - brasao-claro.svg    (full crest for light theme: burgundy #7F0E1D + charcoal #141112 silhouettes)
  - brasao-escuro.svg   (full crest for dark theme: wine #9E1B2E + white #FFFFFF text & silhouettes)
  - marca.svg           (simplified mark light: ring + dot rows + charcoal silhouettes)
  - marca-escura.svg    (simplified mark dark: ring + dot rows + white silhouettes)
  - marca-qr.svg        (QR center medallion: white disc + burgundy ring + charcoal silhouettes)
  - favicon.svg         (high-contrast compact icon for browser tabs)
"""

from __future__ import annotations

import math
from pathlib import Path

import cv2
import numpy as np
import potrace
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parents[2]
REF_IMAGE = ROOT / "referencias" / "brasao-base.jpg"
FONT_WOFF = (
    ROOT
    / "node_modules"
    / "@fontsource"
    / "alfa-slab-one"
    / "files"
    / "alfa-slab-one-latin-400-normal.woff"
)
OUT_DIR = ROOT / "app" / "static" / "brand"

# Palette constants
WINE_LIGHT = "#7F0E1D"
WINE_DARK = "#9E1B2E"
CHARCOAL = "#141112"
WHITE = "#FFFFFF"


def arc_path(cx: float, cy: float, r: float, start_deg: float, end_deg: float) -> str:
    """Return an SVG arc path moving clockwise (standard SVG angles, 0=right, 90=down)."""
    s = math.radians(start_deg)
    e = math.radians(end_deg)
    x1 = cx + r * math.cos(s)
    y1 = cy + r * math.sin(s)
    x2 = cx + r * math.cos(e)
    y2 = cy + r * math.sin(e)
    delta = (end_deg - start_deg) % 360
    large_arc = 1 if delta > 180 else 0
    return f"M {x1:.2f} {y1:.2f} A {r:.2f} {r:.2f} 0 {large_arc} 1 {x2:.2f} {y2:.2f}"


def extract_silhouettes_svg_path(
    target_cx: float = 296.0,
    target_cy: float = 296.0,
    target_height: float = 250.0,
) -> str:
    """Extract the two central neutral-dark silhouettes and vectorize them with potracer."""
    img = cv2.imread(str(REF_IMAGE))
    if img is None:
        raise FileNotFoundError(f"Reference image not found: {REF_IMAGE}")

    b, g, r = cv2.split(img)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    chroma = r.astype(np.int16) - np.minimum(g, b).astype(np.int16)

    # Neutral dark pixels exclude the burgundy ring, dots, bottles, and lettering.
    raw_mask = ((gray < 90) & (chroma < 32)).astype(np.uint8) * 255

    # Keep only the two main silhouette components.
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(raw_mask)
    keep = np.zeros_like(raw_mask)
    for label_id in range(1, num_labels):
        if stats[label_id, cv2.CC_STAT_AREA] > 1000:
            keep[labels == label_id] = 255

    # Crop tightly around silhouettes with small padding.
    ys, xs = np.where(keep > 0)
    pad = 8
    y0 = max(0, int(ys.min()) - pad)
    y1 = min(keep.shape[0], int(ys.max()) + pad + 1)
    x0 = max(0, int(xs.min()) - pad)
    x1 = min(keep.shape[1], int(xs.max()) + pad + 1)
    cropped = keep[y0:y1, x0:x1]

    # Upscale 4x and smooth slightly for clean Bezier curves.
    scale_up = 4
    upscaled = cv2.resize(
        cropped,
        (cropped.shape[1] * scale_up, cropped.shape[0] * scale_up),
        interpolation=cv2.INTER_CUBIC,
    )
    smoothed = cv2.GaussianBlur(upscaled, (7, 7), 1.6)
    # potrace traces False (0/black) regions as foreground shapes, so invert the boolean mask.
    binary = ~(smoothed > 127)

    bmp = potrace.Bitmap(binary)
    trace = bmp.trace(
        turdsize=18,
        turnpolicy=potrace.POTRACE_TURNPOLICY_MINORITY,
        alphamax=1.1,
        opticurve=True,
        opttolerance=0.35,
    )

    # Compute transform to fit inside target box centered at (target_cx, target_cy).
    src_w = float(binary.shape[1])
    src_h = float(binary.shape[0])
    s = target_height / src_h
    tx = target_cx - (src_w * s) / 2.0
    ty = target_cy - (src_h * s) / 2.0

    def pt(p: potrace.Point) -> tuple[float, float]:
        return tx + p.x * s, ty + p.y * s

    parts: list[str] = []
    for curve in trace:
        sx, sy = pt(curve.start_point)
        parts.append(f"M {sx:.2f} {sy:.2f}")
        for seg in curve.segments:
            if seg.is_corner:
                c1x, c1y = pt(seg.c)
                ex, ey = pt(seg.end_point)
                parts.append(f"L {c1x:.2f} {c1y:.2f} L {ex:.2f} {ey:.2f}")
            else:
                c1x, c1y = pt(seg.c1)
                c2x, c2y = pt(seg.c2)
                ex, ey = pt(seg.end_point)
                parts.append(
                    f"C {c1x:.2f} {c1y:.2f} {c2x:.2f} {c2y:.2f} {ex:.2f} {ey:.2f}"
                )
        parts.append("Z")

    return " ".join(parts)


class FontOutliner:
    """Converts text strings into SVG path data using Alfa Slab One."""

    def __init__(self, font_path: Path) -> None:
        self.font = TTFont(str(font_path))
        self.cmap = self.font.getBestCmap()
        self.glyph_set = self.font.getGlyphSet()
        self.hmtx = self.font["hmtx"].metrics
        self.upm = float(self.font["head"].unitsPerEm)

    def _glyph_name(self, ch: str) -> str:
        code = ord(ch)
        if code not in self.cmap:
            raise ValueError(f"Character {ch!r} (U+{code:04X}) missing in font.")
        return self.cmap[code]

    def text_width(self, text: str, font_size: float, tracking: float = 0.0) -> float:
        scale = font_size / self.upm
        total = 0.0
        for i, ch in enumerate(text):
            gname = self._glyph_name(ch)
            adv, _ = self.hmtx[gname]
            total += adv * scale
            if i < len(text) - 1:
                total += tracking
        return total

    def straight_text_paths(
        self,
        text: str,
        cx: float,
        baseline_y: float,
        font_size: float,
        tracking: float = 1.0,
    ) -> list[str]:
        scale = font_size / self.upm
        width = self.text_width(text, font_size, tracking)
        cursor_x = cx - width / 2.0
        paths: list[str] = []

        for ch in text:
            gname = self._glyph_name(ch)
            adv, _ = self.hmtx[gname]
            if ch != " ":
                pen = SVGPathPen(self.glyph_set)
                # Flip Y because font coordinates are Y-up while SVG is Y-down.
                tpen = TransformPen(pen, (scale, 0, 0, -scale, cursor_x, baseline_y))
                self.glyph_set[gname].draw(tpen)
                d = pen.getCommands()
                if d:
                    paths.append(d)
            cursor_x += adv * scale + tracking

        return paths

    def curved_text_paths(
        self,
        text: str,
        cx: float,
        cy: float,
        radius: float,
        font_size: float,
        tracking: float = 1.6,
        top: bool = True,
    ) -> list[str]:
        """Place each glyph upright along a circular arc (top or bottom, left-to-right)."""
        scale = font_size / self.upm
        total_w = self.text_width(text, font_size, tracking)
        total_angle = total_w / radius  # radians

        if top:
            # Start on left side of top center (-pi/2 - total_angle/2), advance clockwise
            angle = -math.pi / 2.0 - total_angle / 2.0
        else:
            # Start on left side of bottom center (+pi/2 + total_angle/2), advance counter-clockwise
            angle = math.pi / 2.0 + total_angle / 2.0

        paths: list[str] = []
        for ch in text:
            gname = self._glyph_name(ch)
            adv, _ = self.hmtx[gname]
            gw = adv * scale
            step_angle = (gw + tracking) / radius
            mid_angle = angle + (gw / 2.0) / radius if top else angle - (gw / 2.0) / radius

            gx = cx + radius * math.cos(mid_angle)
            gy = cy + radius * math.sin(mid_angle)

            if top:
                rot = mid_angle + math.pi / 2.0
            else:
                rot = mid_angle - math.pi / 2.0

            if ch != " ":
                cos_r = math.cos(rot)
                sin_r = math.sin(rot)
                # Local glyph origin centered horizontally at -gw/2, baseline at y=0
                lx = -gw / 2.0
                tx = gx + cos_r * lx
                ty = gy + sin_r * lx
                # Compose translation + rotation + Y-flip scale
                matrix = (
                    scale * cos_r,
                    scale * sin_r,
                    scale * sin_r,
                    -scale * cos_r,
                    tx,
                    ty,
                )
                pen = SVGPathPen(self.glyph_set)
                tpen = TransformPen(pen, matrix)
                self.glyph_set[gname].draw(tpen)
                d = pen.getCommands()
                if d:
                    paths.append(d)

            angle += step_angle if top else -step_angle

        return paths


def bottle_group_svg(cx: float, base_y: float, color: str) -> str:
    """Return a clean stylized cluster of 3 bottles standing on base_y."""
    # Single bottle local shape (width ~14, height ~48, center x=0, bottom y=0)
    def one_bottle(dx: float, scale_y: float = 1.0, opacity: float = 1.0) -> str:
        s = scale_y
        # Bottle silhouette + tiny inner label band cutout for collegiate look
        return (
            f'<g transform="translate({cx + dx:.2f},{base_y:.2f}) scale(1,{s:.2f})" opacity="{opacity:.2f}">'
            f'<path d="M -5.8 0 L -5.8 -25 C -5.8 -29.5 -2.6 -31.5 -2.6 -36 '
            f'L -2.6 -44 L -3.3 -44 L -3.3 -46.8 L 3.3 -46.8 L 3.3 -44 L 2.6 -44 '
            f'L 2.6 -36 C 2.6 -31.5 5.8 -29.5 5.8 -25 L 5.8 0 Z" fill="{color}"/>'
            # Subtle white/cutout label lines achieved with low-opacity thin rect via fill-rule? Use stroke overlay?
            # Keeping pure monochrome vector fill for transparent backgrounds.
            f"</g>"
        )

    return "\n  ".join(
        [
            one_bottle(-13.5, scale_y=0.90, opacity=0.92),
            one_bottle(13.5, scale_y=0.90, opacity=0.92),
            one_bottle(0.0, scale_y=1.02, opacity=1.0),
        ]
    )


def bottle_cluster_with_label_cutouts(cx: float, base_y: float, color: str, mask_id: str) -> str:
    """Return 3 bottles with crisp transparent label cutouts (works on any bg)."""
    def bottle_body(dx: float, scale_y: float) -> str:
        return (
            f'<g transform="translate({cx + dx:.2f},{base_y:.2f}) scale(1,{scale_y:.2f})">'
            f'<path d="M -5.6 0 L -5.6 -25 C -5.6 -29.4 -2.4 -31.5 -2.4 -36 '
            f'L -2.4 -44.2 L -3.2 -44.2 L -3.2 -47 L 3.2 -47 L 3.2 -44.2 L 2.4 -44.2 '
            f'L 2.4 -36 C 2.4 -31.5 5.6 -29.4 5.6 -25 L 5.6 0 Z" fill="white"/>'
            f'<rect x="-4.1" y="-19" width="8.2" height="10" rx="1" fill="black"/>'
            f'<rect x="-4.1" y="-15.2" width="8.2" height="2.4" fill="white"/>'
            f"</g>"
        )

    mask_def = (
        f'<mask id="{mask_id}">'
        f'<rect x="{cx - 32:.1f}" y="{base_y - 60:.1f}" width="64" height="65" fill="black"/>'
        f"{bottle_body(-13.2, 0.88)}"
        f"{bottle_body(13.2, 0.88)}"
        f"{bottle_body(0.0, 1.00)}"
        f"</mask>"
    )
    rect = (
        f'<rect x="{cx - 32:.1f}" y="{base_y - 60:.1f}" width="64" height="65" '
        f'fill="{color}" mask="url(#{mask_id})"/>'
    )
    return mask_def + "\n  " + rect


def dot_row_svg(
    cx: float,
    cy: float,
    radius: float,
    start_deg: float,
    end_deg: float,
    count: int,
    dot_r: float,
    color: str,
) -> str:
    dots: list[str] = []
    for i in range(count):
        t = i / (count - 1) if count > 1 else 0.5
        a = math.radians(start_deg + (end_deg - start_deg) * t)
        x = cx + radius * math.cos(a)
        y = cy + radius * math.sin(a)
        dots.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="{dot_r:.2f}" fill="{color}"/>')
    return "\n  ".join(dots)


def build_full_crest(
    silhouette_path: str,
    outliner: FontOutliner,
    accent_color: str,
    text_color: str,
    silhouette_color: str,
    variant_id: str,
) -> str:
    cx, cy = 300.0, 300.0

    outer_top = arc_path(cx, cy, 224.0, 200.0, 340.0)
    outer_bot = arc_path(cx, cy, 224.0, 24.0, 156.0)
    inner_top = arc_path(cx, cy, 156.0, 222.0, 318.0)

    top_dots = dot_row_svg(cx, cy, 244.0, 243.0, 297.0, 17, 4.1, accent_color)
    bot_dots = dot_row_svg(cx, cy, 244.0, 65.0, 115.0, 15, 4.1, accent_color)

    top_text_paths = outliner.curved_text_paths(
        "REPÚBLICA", cx, cy, radius=173.0, font_size=34.0, tracking=1.6, top=True
    )
    bot_text_paths = outliner.curved_text_paths(
        "SÓ KANELAS", cx, cy, radius=204.0, font_size=34.0, tracking=1.6, top=False
    )
    left_text_paths = outliner.straight_text_paths(
        "DESDE", cx=82.0, baseline_y=309.0, font_size=24.0, tracking=0.8
    )
    right_text_paths = outliner.straight_text_paths(
        "2024", cx=518.0, baseline_y=309.0, font_size=24.0, tracking=1.2
    )

    text_svg = "\n  ".join(
        f'<path d="{d}" fill="{text_color}"/>'
        for d in (top_text_paths + bot_text_paths + left_text_paths + right_text_paths)
    )

    left_bottles = bottle_cluster_with_label_cutouts(
        cx=82.0, base_y=267.0, color=accent_color, mask_id=f"bottles-l-{variant_id}"
    )
    right_bottles = bottle_cluster_with_label_cutouts(
        cx=518.0, base_y=267.0, color=accent_color, mask_id=f"bottles-r-{variant_id}"
    )

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 600" width="600" height="600" role="img" aria-label="Brasão República Só Kanelas">
  <title>Brasão República Só Kanelas</title>
  <g fill="none" stroke="{accent_color}" stroke-linecap="round">
    <path d="{outer_top}" stroke-width="3.6"/>
    <path d="{outer_bot}" stroke-width="3.6"/>
    <path d="{inner_top}" stroke-width="2.6"/>
    <line x1="40" y1="270" x2="124" y2="270" stroke-width="2.8"/>
    <line x1="476" y1="270" x2="560" y2="270" stroke-width="2.8"/>
    <line x1="46" y1="326" x2="118" y2="326" stroke-width="2.8"/>
    <line x1="482" y1="326" x2="554" y2="326" stroke-width="2.8"/>
  </g>
  <g>
    {top_dots}
    {bot_dots}
  </g>
  <g>
    {left_bottles}
    {right_bottles}
  </g>
  <g>
    {text_svg}
  </g>
  <g>
    <path d="{silhouette_path}" fill="{silhouette_color}" fill-rule="evenodd"/>
  </g>
</svg>
"""


def build_simplified_mark(
    silhouette_path: str,
    accent_color: str,
    silhouette_color: str,
    disc_fill: str | None = None,
    ring_width: float = 16.0,
) -> str:
    """Compact simplified mark (circle + dot rows + silhouettes, no small text)."""
    cx, cy = 256.0, 256.0
    bg_circle = (
        f'<circle cx="{cx:.0f}" cy="{cy:.0f}" r="246" fill="{disc_fill}"/>'
        if disc_fill
        else ""
    )
    top_dots = dot_row_svg(cx, cy, 224.0, 236.0, 304.0, 11, 5.5, accent_color)
    bot_dots = dot_row_svg(cx, cy, 224.0, 56.0, 124.0, 11, 5.5, accent_color)

    # Silhouettes were traced centered at (296, 304) with height 264 inside 600x600.
    # Scale gently to fit comfortably inside the 512x512 simplified mark.
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512" role="img" aria-label="Marca República Só Kanelas">
  <title>Marca República Só Kanelas</title>
  {bg_circle}
  <circle cx="{cx:.0f}" cy="{cy:.0f}" r="196" fill="none" stroke="{accent_color}" stroke-width="{ring_width:.1f}"/>
  <g>
    {top_dots}
    {bot_dots}
  </g>
  <g transform="translate(256,262) scale(1.12) translate(-296,-296)">
    <path d="{silhouette_path}" fill="{silhouette_color}" fill-rule="evenodd"/>
  </g>
</svg>
"""


def build_qr_medallion(silhouette_path: str) -> str:
    """White circular disc with burgundy ring and charcoal silhouettes for QR center."""
    cx, cy = 256.0, 256.0
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512" role="img" aria-label="Selo Só Kanelas para QR code">
  <title>Selo Só Kanelas</title>
  <circle cx="{cx:.0f}" cy="{cy:.0f}" r="248" fill="{WHITE}"/>
  <circle cx="{cx:.0f}" cy="{cy:.0f}" r="218" fill="none" stroke="{WINE_LIGHT}" stroke-width="26"/>
  <circle cx="{cx:.0f}" cy="{cy:.0f}" r="192" fill="none" stroke="{WINE_LIGHT}" stroke-width="6" stroke-dasharray="10 18"/>
  <g transform="translate(256,262) scale(1.16) translate(-296,-296)">
    <path d="{silhouette_path}" fill="{CHARCOAL}" fill-rule="evenodd"/>
  </g>
</svg>
"""


def build_favicon_svg(silhouette_path: str) -> str:
    """Crisp favicon optimized for 16–48 px."""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
  <circle cx="32" cy="32" r="30" fill="{WINE_LIGHT}"/>
  <circle cx="32" cy="32" r="24" fill="{WHITE}"/>
  <g transform="translate(32,33) scale(0.145) translate(-296,-296)">
    <path d="{silhouette_path}" fill="{CHARCOAL}" fill-rule="evenodd"/>
  </g>
</svg>
"""


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    silhouette_path = extract_silhouettes_svg_path()
    outliner = FontOutliner(FONT_WOFF)

    files = {
        "brasao-claro.svg": build_full_crest(
            silhouette_path,
            outliner,
            accent_color=WINE_LIGHT,
            text_color=WINE_LIGHT,
            silhouette_color=CHARCOAL,
            variant_id="claro",
        ),
        "brasao-escuro.svg": build_full_crest(
            silhouette_path,
            outliner,
            accent_color=WINE_DARK,
            text_color=WHITE,
            silhouette_color=WHITE,
            variant_id="escuro",
        ),
        "marca.svg": build_simplified_mark(
            silhouette_path, accent_color=WINE_LIGHT, silhouette_color=CHARCOAL
        ),
        "marca-escura.svg": build_simplified_mark(
            silhouette_path, accent_color=WINE_DARK, silhouette_color=WHITE
        ),
        "marca-qr.svg": build_qr_medallion(silhouette_path),
        "favicon.svg": build_favicon_svg(silhouette_path),
    }

    for name, content in files.items():
        path = OUT_DIR / name
        path.write_text(content, encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT)} ({len(content)} bytes)")


if __name__ == "__main__":
    main()
