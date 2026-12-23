"""iPhone home-screen icon (23 Dec 2026).

Safari's "Add to Home Screen" does not read the web manifest's icons. With no apple-touch-icon link it
shows a letter tile (the owner's phone showed a "D"). Every page names one 180 x 180 picture with no
transparency, because iOS paints transparent pixels black.
"""
from pathlib import Path

from PIL import Image

STATIC = Path(__file__).resolve().parents[1] / "backend/app/static"
ICON = STATIC / "brand-assets/apple-touch-icon.png"
LINK = '<link rel="apple-touch-icon" sizes="180x180" href="/assets/brand-assets/apple-touch-icon.png">'
PAGES = ["index.html", "owner.html", "owner-join.html", "join.html", "storage-notice.html", "seller-hub-launch.html"]


def test_every_page_names_the_home_screen_icon_once():
    for name in PAGES:
        html = (STATIC / name).read_text(encoding="utf-8")
        assert html.count(LINK) == 1, name
        assert html.count('rel="apple-touch-icon"') == 1, name
        assert '<meta name="apple-mobile-web-app-title" content="Drop Rate">' in html, name
        assert html.index(LINK) < html.index("</head>"), name


def test_no_other_page_is_left_without_it():
    pages = {path.name for path in STATIC.glob("*.html")}
    # A probe page and the style reference are not screens anyone adds to a home screen.
    assert pages - set(PAGES) <= {"stream-probe.html", "dr-ui-reference.html"}


def test_the_icon_is_180_square_opaque_and_on_the_brand_navy():
    with Image.open(ICON) as image:
        assert image.format == "PNG" and image.size == (180, 180)
        assert image.mode == "RGB"                       # no alpha channel for iOS to paint black
        for corner in [(0, 0), (179, 0), (0, 179), (179, 179)]:
            assert image.getpixel(corner) == (7, 27, 63)  # #071b3f, the manifest's background colour
    assert ICON.stat().st_size < 60 * 1024
