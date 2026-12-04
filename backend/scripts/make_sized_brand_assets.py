"""Make the sized logo and favicon from the full-size storefront logo.

Plan 24-H part 2: every hub page used the 742x506, 549 KB
``storefront-logo.png`` both as its favicon and as a logo never drawn taller
than 130 CSS pixels. This writes, next to it:

- ``storefront-logo-458.webp``: 458x312 (three times the tallest phone use,
  2.4 times the tallest desktop use), WebP quality 92 with transparency;
- ``favicon-64.png``: the same picture centred on a transparent 64x64 square;
- ``app-icon-192.png`` and ``app-icon-512.png`` (plan 24-H part 3): the same
  picture centred on the brand navy, for the web manifest.

The original stays for link previews (``og:image``) and anything outside the
app that points at it. Run from the repository root; needs Pillow, which is
already a runtime requirement. The outputs are committed, so the Docker build
does not run this.
"""
from pathlib import Path

from PIL import Image

BRAND = Path(__file__).resolve().parents[1] / "app" / "static" / "brand-assets"


def main() -> None:
    source = Image.open(BRAND / "storefront-logo.png").convert("RGBA")
    height = 312
    width = round(source.width * height / source.height)
    source.resize((width, height), Image.LANCZOS).save(
        BRAND / f"storefront-logo-{width}.webp", "WEBP", quality=92, method=6)
    side = 64
    icon_height = round(side * source.height / source.width)
    icon = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    small = source.resize((side, icon_height), Image.LANCZOS)
    icon.paste(small, (0, (side - icon_height) // 2), small)
    icon.save(BRAND / "favicon-64.png", "PNG", optimize=True)
    for side in (192, 512):
        # Kept inside the middle 80% so a rounded or circular mask does not clip it.
        width = round(side * 0.8)
        height = round(width * source.height / source.width)
        tile = Image.new("RGBA", (side, side), (7, 27, 63, 255))
        scaled = source.resize((width, height), Image.LANCZOS)
        tile.paste(scaled, ((side - width) // 2, (side - height) // 2), scaled)
        tile.convert("RGB").save(BRAND / f"app-icon-{side}.png", "PNG", optimize=True)


if __name__ == "__main__":
    main()
