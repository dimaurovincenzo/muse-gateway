"""Generates the README banner and the GitHub social preview (docs/assets/*.png).

Every text is measured with textbbox. Boxes are sized from their content plus a uniform padding,
and the script fails if a text leaves its box or the image margins.
usage: python scripts/make_assets.py
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT = "/usr/share/fonts/truetype/sand-box/google/Noto Sans/NotoSans-VariableFont_wdth,wght.ttf"
INK = (22, 27, 34)
MUTED = (96, 106, 118)
LINE = (176, 184, 194)
ACCENT = (47, 95, 143)
BG = (250, 249, 246)
WHITE = (255, 255, 255)

MARGIN = 48  # minimum distance of any text or box from the image edges
PAD = 24  # minimum padding inside boxes
OUT = Path(__file__).resolve().parent.parent / "docs" / "assets"

Box = tuple[float, float, float, float]


class Layout:
    """Collects drawn texts and boxes, then checks them."""

    def __init__(self, w: int, h: int):
        self.w, self.h = w, h
        self.texts: list[tuple[str, Box, Box | None]] = []
        self.boxes: list[Box] = []

    def text(self, d: ImageDraw.ImageDraw, xy, s: str, font, fill, box: Box | None = None, anchor=None) -> Box:
        """Draws text; with anchor given, xy is the anchor point."""
        d.text(xy, s, font=font, fill=fill, anchor=anchor)
        bb = d.textbbox(xy, s, font=font, anchor=anchor)
        self.texts.append((s, bb, box))
        return bb

    def card(self, box: Box) -> None:
        self.boxes.append(box)

    def check(self) -> list[str]:
        errs = []
        for s, (x0, y0, x1, y1), box in self.texts:
            if x0 < MARGIN or y0 < MARGIN or x1 > self.w - MARGIN or y1 > self.h - MARGIN:
                errs.append(f"'{s}' is outside the {MARGIN}px image margins: {x0:.0f},{y0:.0f},{x1:.0f},{y1:.0f}")
            if box is not None:
                bx0, by0, bx1, by1 = box
                if x0 < bx0 + PAD or y0 < by0 + PAD or x1 > bx1 - PAD or y1 > by1 - PAD:
                    errs.append(f"'{s}' breaks the {PAD}px padding of its box")
        for bx0, by0, bx1, by1 in self.boxes:
            if bx0 < MARGIN or by0 < MARGIN or bx1 > self.w - MARGIN or by1 > self.h - MARGIN:
                errs.append(f"box {bx0:.0f},{by0:.0f},{bx1:.0f},{by1:.0f} is outside the image margins")
        return errs


def font(size: int, weight: str = "Regular") -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(FONT, size)
    f.set_variation_by_name(weight)
    return f


def size_of(d: ImageDraw.ImageDraw, s: str, f) -> tuple[float, float]:
    x0, y0, x1, y1 = d.textbbox((0, 0), s, font=f)
    return x1 - x0, y1 - y0


def mark(d: ImageDraw.ImageDraw, x: float, y: float, s: float, lw: int) -> None:
    """Abstract mark: one input splitting into three separate lanes."""
    cx = x + s * 0.42
    d.line([(x, y + s / 2), (cx, y + s / 2)], fill=ACCENT, width=lw)
    for yy in (y + s * 0.12, y + s * 0.5, y + s * 0.88):
        d.line([(cx, y + s / 2), (x + s * 0.62, yy), (x + s, yy)], fill=ACCENT, width=lw, joint="curve")
        r = s * 0.07
        d.ellipse([x + s - r, yy - r, x + s + r, yy + r], fill=ACCENT)
    r = s * 0.06
    d.ellipse([cx - r, y + s / 2 - r, cx + r, y + s / 2 + r], fill=BG, outline=ACCENT, width=lw)


def arrow(d: ImageDraw.ImageDraw, x: float, cy: float, length: float, color=ACCENT, lw: int = 3) -> None:
    """Right arrow drawn as a line plus a triangular head."""
    head = 9
    d.line([(x, cy), (x + length - head + 1, cy)], fill=color, width=lw)
    d.polygon([(x + length - head, cy - 6), (x + length, cy), (x + length - head, cy + 6)], fill=color)


def banner() -> list[str]:
    W, H = 1200, 240
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    lay = Layout(W, H)

    title, subtitle = (
        "Muse Gateway",
        "HTTP API for Muse  ·  one API token, one isolated side chat  ·  OpenAI-compatible",
    )
    ft, fs = font(64, "SemiBold"), font(24)
    mark(d, 72, 58, 124, lw=4)
    text_x = 264
    avail = W - MARGIN - text_x
    while size_of(d, subtitle, fs)[0] > avail and fs.size > 16:
        fs = font(fs.size - 1)
    _, th = size_of(d, title, ft)
    _, sh = size_of(d, subtitle, fs)
    gap = 18
    top = (H - 6 - (th + gap + sh)) / 2
    lay.text(d, (text_x, top), title, ft, INK)
    lay.text(d, (text_x, top + th + gap), subtitle, fs, MUTED)
    d.rectangle([0, H - 6, W, H], fill=ACCENT)
    errs = lay.check()
    im.save(OUT / "banner.png", optimize=True)
    return errs


def social() -> list[str]:
    W, H = 1280, 640
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    lay = Layout(W, H)

    # right column: cards sized from their content
    f_card = font(26)
    rows = [(f"token {c}", f"side chat {c}") for c in "ABC"]
    left_w = max(size_of(d, a, f_card)[0] for a, _ in rows)
    right_w = max(size_of(d, b, f_card)[0] for _, b in rows)
    text_h = max(size_of(d, s, f_card)[1] for r in rows for s in r)
    arrow_len, arrow_gap = 36, 24
    card_w = PAD + left_w + arrow_gap + arrow_len + arrow_gap + right_w + PAD
    card_h = text_h + 2 * PAD + 4  # +4: rounding of the centred text box
    card_gap = 32
    col_h = 3 * card_h + 2 * card_gap
    card_x1 = W - MARGIN - 16
    card_x0 = card_x1 - card_w
    col_y0 = (H - 14 - col_h) / 2

    for i, (a, b) in enumerate(rows):
        y0 = col_y0 + i * (card_h + card_gap)
        box = (card_x0, y0, card_x1, y0 + card_h)
        d.rounded_rectangle(box, radius=12, outline=LINE, width=2, fill=WHITE)
        lay.card(box)
        cy = y0 + card_h / 2
        ax = card_x0 + PAD
        lay.text(d, (ax, cy), a, f_card, INK, box, anchor="lm")
        arrow_x = ax + left_w + arrow_gap
        arrow(d, arrow_x, cy, arrow_len)
        lay.text(d, (arrow_x + arrow_len + arrow_gap, cy), b, f_card, INK, box, anchor="lm")

    # left column
    title = "Muse Gateway"
    lines = [
        ("HTTP API gateway for Muse: native and", MUTED, "Regular"),
        ("OpenAI-compatible endpoints", MUTED, "Regular"),
    ]
    tagline = ("One API token = one isolated side chat", INK, "Medium")
    ft = font(76, "SemiBold")
    fl = font(28)
    x = 72
    mark(d, x, 96, 132, lw=5)
    title_y = 268
    lay.text(d, (x, title_y), title, ft, INK)
    y = title_y + size_of(d, title, ft)[1] + 28
    for s, color, w in lines + [tagline]:
        f = font(28, w) if w != "Regular" else fl
        bb = lay.text(d, (x, y), s, f, color)
        if bb[2] > card_x0 - 40:
            lay.texts.append((f"{s} (too close to the cards)", (bb[0], bb[1], W, bb[3]), None))
        y = bb[3] + 16
    d.rectangle([0, H - 14, W, H], fill=ACCENT)
    errs = lay.check()
    im.save(OUT / "social-preview.png", optimize=True)
    return errs


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    errs = [f"banner: {e}" for e in banner()] + [f"social: {e}" for e in social()]
    for e in errs:
        print("FAIL", e, file=sys.stderr)
    if errs:
        return 1
    print("ok: all texts inside their boxes and margins")
    return 0


if __name__ == "__main__":
    sys.exit(main())
