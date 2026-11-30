"""Draw the app icon (a house with rising bars on the blue-green brand gradient) as PNG files.

The same shapes appear as inline SVG in templates/base.html (brand mark) and static/icon.svg
(browser tab icon). Run from the project root after changing the design:

    .venv/bin/python scripts/make_icons.py
"""
from pathlib import Path

from PIL import Image, ImageDraw

STATIC = Path(__file__).resolve().parent.parent / "household" / "static"
TOP_LEFT, BOTTOM_RIGHT = (0x39, 0x87, 0xE5), (0x1B, 0xAF, 0x7A)  # same as .mark in style.css
BAR = (0x1C, 0x5C, 0xAB)

# Shapes on a 24-unit grid, matching icon.svg.
HOUSE = [(12, 3.6), (21, 11.2), (18.4, 11.2), (18.4, 20), (5.6, 20), (5.6, 11.2), (3, 11.2)]
BARS = [(8, 15, 10, 18), (11, 13, 13, 18), (14, 10.8, 16, 18)]


def gradient(size):
    image = Image.new("RGB", (size, size))
    pixels = image.load()
    for y in range(size):
        for x in range(size):
            t = (x + y) / (2 * (size - 1))
            pixels[x, y] = tuple(round(a + (b - a) * t) for a, b in zip(TOP_LEFT, BOTTOM_RIGHT))
    return image


def draw_icon(size, art=0.62):
    """``art`` is the share of the canvas the 24-unit drawing spans; 0.62 keeps the house
    inside the safe circle of a maskable icon."""
    scale = 4  # draw large, then shrink, for smooth edges
    big = size * scale
    image = gradient(big)
    draw = ImageDraw.Draw(image)
    unit = big * art / 24
    offset = (big - 24 * unit) / 2

    def pt(x, y):
        return (offset + x * unit, offset + y * unit)

    house = [pt(x, y) for x, y in HOUSE]
    draw.polygon(house, fill="white")
    draw.line(house + [house[0]], fill="white", width=round(unit * 0.9), joint="curve")
    for x0, y0, x1, y1 in BARS:
        draw.rounded_rectangle([pt(x0, y0), pt(x1, y1)], radius=unit * 0.35, fill=BAR)
    return image.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    for name, size in (("icon-192.png", 192), ("icon-512.png", 512), ("apple-touch-icon.png", 180)):
        draw_icon(size).save(STATIC / name, optimize=True)
        print("wrote", name)
