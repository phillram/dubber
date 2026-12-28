"""Draw the voicemail picture: the voicemail symbol on a dark background, with a
waveform under the word "Voicemail". 1920×1080.

Run this only to change the picture; the result is committed.

    python tools/make_voicemail_image.py
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT = Path(__file__).resolve().parent.parent / "assets" / "voicemail.png"
W, H = 1920, 1080
S = 2  # draw at twice the size, downscale smooth

TOP, BOTTOM = (36, 38, 44), (17, 18, 21)
ACCENT = (88, 101, 242)
WHITE = (240, 241, 244)
MUTED = (120, 124, 140)
FONT = "C:/Windows/Fonts/seguisb.ttf"


def gradient() -> Image.Image:
    column = Image.new("RGB", (1, H * S))
    for y in range(H * S):
        f = y / (H * S - 1)
        column.putpixel((0, y), tuple(round(a + (b - a) * f) for a, b in zip(TOP, BOTTOM)))
    return column.resize((W * S, H * S))


def glow(image: Image.Image, cx: float, cy: float, r: float) -> None:
    """A soft halo of the accent color behind the badge."""
    halo = Image.new("L", image.size, 0)
    ImageDraw.Draw(halo).ellipse((cx - r, cy - r, cx + r, cy + r), fill=70)
    halo = halo.filter(ImageFilter.GaussianBlur(r * 0.45))
    image.paste(Image.new("RGB", image.size, ACCENT), mask=halo)


def symbol(d: ImageDraw.ImageDraw, cx: float, cy: float, width: float) -> None:
    """The tape-reel voicemail symbol: two rings joined along their bottoms."""
    r = width * 0.22
    stroke = width * 0.085
    left, right = cx - width / 2 + r, cx + width / 2 - r
    for x in (left, right):
        d.ellipse((x - r, cy - r, x + r, cy + r), outline=WHITE, width=round(stroke))
    y = cy + r - stroke / 2
    d.rounded_rectangle((left, y - stroke / 2, right, y + stroke / 2),
                        radius=stroke / 2, fill=WHITE)


def waveform(d: ImageDraw.ImageDraw, cx: float, cy: float, width: float, height: float):
    bars, gap = 41, 0.45
    step = width / bars
    bar = step * (1 - gap)
    for i in range(bars):
        x = cx - width / 2 + i * step + (step - bar) / 2
        u = (i - (bars - 1) / 2) / ((bars - 1) / 2)          # -1 … 1
        envelope = math.cos(u * math.pi / 2) ** 1.5
        wiggle = 0.55 + 0.45 * abs(math.sin(i * 1.7) * math.cos(i * 0.6))
        h = max(height * envelope * wiggle, bar)
        color = ACCENT if abs(u) < 0.35 else MUTED
        d.rounded_rectangle((x, cy - h / 2, x + bar, cy + h / 2), radius=bar / 2,
                            fill=color)


def main() -> int:
    image = gradient()
    cx, cy, r = W * S / 2, H * S * 0.38, 190 * S
    glow(image, cx, cy, r * 1.9)
    d = ImageDraw.Draw(image)
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=ACCENT)
    symbol(d, cx, cy, r * 1.25)

    font = ImageFont.truetype(FONT, 120 * S)
    text = "Voicemail"
    box = d.textbbox((0, 0), text, font=font)
    ty = cy + r + 70 * S
    d.text((cx - (box[2] - box[0]) / 2 - box[0], ty - box[1]), text, font=font, fill=WHITE)
    waveform(d, cx, ty + (box[3] - box[1]) + 110 * S, 620 * S, 90 * S)

    OUT.parent.mkdir(exist_ok=True)
    image.resize((W, H), Image.LANCZOS).save(OUT, optimize=True)
    print(f"Wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
