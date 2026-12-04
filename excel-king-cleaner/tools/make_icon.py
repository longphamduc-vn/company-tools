"""Draw kingcleaner/kingcleaner.ico (shield + check mark). Needs Pillow; run once, commit the .ico."""

import os
import sys

from PIL import Image, ImageDraw

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "kingcleaner", "kingcleaner.ico")


def draw(size: int) -> Image.Image:
    s = size * 4                      # supersample, then shrink for smooth edges
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    m = s * 0.08
    top, mid, bottom = m, s * 0.55, s - m
    shield = [(s / 2, top), (s - m, top + s * 0.12), (s - m, mid),
              (s / 2, bottom), (m, mid), (m, top + s * 0.12)]
    d.polygon(shield, fill=(22, 128, 61, 255))           # Excel-ish green
    inset = [(x * 0.86 + s * 0.07, y * 0.86 + s * 0.07) for x, y in shield]
    d.polygon(inset, fill=(33, 163, 82, 255))
    w = max(2, int(s * 0.10))
    d.line([(s * 0.30, s * 0.50), (s * 0.45, s * 0.65), (s * 0.72, s * 0.34)],
           fill=(255, 255, 255, 255), width=w, joint="curve")
    return img.resize((size, size), Image.LANCZOS)


def main() -> int:
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    base = draw(256)
    base.save(OUT, format="ICO", sizes=[(n, n) for n in sizes],
              append_images=[draw(n) for n in sizes[:-1]])
    print(OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
