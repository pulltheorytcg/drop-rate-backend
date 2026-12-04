"""Lorcana pictures are linked from Lorcast's picture host (owner, 4 Dec 2026)."""
from app import recognition_images
from app.r2_first_service import _view, lorcast_image
from pathlib import Path

GOOD = "crd_46402c967ba24a1ca2ea62cb69f3b243"
CARD = {"provider": "lorcast", "system_code": "DISNEY_LORCANA", "provider_id": "lorcast:" + GOOD,
        "language": "English", "name": "Mickey Mouse - Amber Champion", "set_id": "10",
        "set_name": "Whispers in the Well", "card_number": "23", "details": {}}


def test_picture_is_built_from_the_exact_lorcast_printing_id_only():
    assert lorcast_image(CARD) == f"https://cards.lorcast.io/card/digital/normal/{GOOD}.avif"
    assert lorcast_image({**CARD, "system_code": "MAGIC_THE_GATHERING"}) is None
    assert lorcast_image({**CARD, "provider": "ygoprodeck"}) is None
    for bad in ("lorcast:crd_../../x", "lorcast:" + GOOD + "?x=1", "crd_" + "0" * 32, "", None,
                "lorcast:crd_" + "A" * 32, "https://evil.example/" + GOOD):
        assert lorcast_image({**CARD, "provider_id": bad}) is None, bad


def test_catalogue_row_carries_the_picture_and_credits_lorcast():
    row = _view(CARD, "a" * 64)
    assert row["image_url"].startswith("https://cards.lorcast.io/card/digital/normal/")
    assert row["image_source"] == "LORCAST"
    assert "Lorcast" in row["source_attribution"]["coverage"]


def test_only_the_catalogue_page_may_load_it_not_recognition():
    main = (Path(__file__).resolve().parents[1] / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    assert "https://cards.lorcast.io " in main
    # Shown to the seller only; scan picture comparison keeps its own short list.
    assert "cards.lorcast.io" not in recognition_images.TRUSTED_REFERENCE_HOSTS
