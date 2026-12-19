"""Render the Choremeleon app icons from the SVG masters (dev-only script).

    pip install resvg-py pillow && python app/static/icons/generate.py

Masters (edit these, then re-run):
  choremeleon.svg         rounded tile, used for the PWA icons and favicon
  choremeleon-square.svg  full-bleed square for iOS (iOS rounds the corners)

Writes icon-512.png, icon-192.png, apple-touch-icon.png (180) and
favicon-32.png next to this file.
"""
from __future__ import annotations

import io
from pathlib import Path

import resvg_py
from PIL import Image

HERE = Path(__file__).resolve().parent


def render(svg_file: str) -> Image.Image:
    svg = (HERE / svg_file).read_text(encoding="utf-8")
    return Image.open(io.BytesIO(bytes(resvg_py.svg_to_bytes(svg_string=svg)))).convert("RGBA")


def main() -> None:
    tile = render("choremeleon.svg")
    square = render("choremeleon-square.svg")
    for size, name in ((512, "icon-512.png"), (192, "icon-192.png"), (32, "favicon-32.png")):
        tile.resize((size, size), Image.LANCZOS).save(HERE / name, optimize=True)
        print("wrote", name)
    square.convert("RGB").resize((180, 180), Image.LANCZOS).save(HERE / "apple-touch-icon.png", optimize=True)
    print("wrote apple-touch-icon.png")


if __name__ == "__main__":
    main()
