"""Draw Dubber's icon: a picture frame with a sound wave across it, in the app's
accent blue.

Run this only to change the icon; the result is committed.

    python tools/make_icon.py
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "assets" / "dubber.ico"
SIZES = (256, 128, 64, 48, 32, 16)
N = 1024  # draw big, downscale smooth

BG = (43, 45, 49, 255)
ACCENT = (88, 101, 242, 255)
LIGHT = (240, 241, 244, 255)


def main() -> int:
    image = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    d = ImageDraw.Draw(image)
    d.rounded_rectangle((32, 32, N - 32, N - 32), radius=200, fill=BG)
    # The picture: a screen in accent blue
    d.rounded_rectangle((N * 0.14, N * 0.22, N * 0.86, N * 0.78), radius=N * 0.07,
                        fill=ACCENT)
    # The sound: bars across it
    bars = 7
    step = N * 0.6 / bars
    width = step * 0.55
    for i in range(bars):
        u = (i - (bars - 1) / 2) / ((bars - 1) / 2)
        h = N * 0.38 * (0.35 + 0.65 * math.cos(u * math.pi / 2.2) * (0.7 + 0.3 * (i % 2)))
        x = N * 0.2 + i * step + (step - width) / 2
        d.rounded_rectangle((x, N / 2 - h / 2, x + width, N / 2 + h / 2), radius=width / 2,
                            fill=LIGHT)
    OUT.parent.mkdir(exist_ok=True)
    image.resize((256, 256), Image.LANCZOS).save(OUT, sizes=[(s, s) for s in SIZES])
    print(f"Wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
