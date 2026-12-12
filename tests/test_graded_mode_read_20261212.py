"""12 Dec 2026, Graded mode (owner session 12:23; SLAB-SCAN-REVIEW-2026-12-12.md item 4)."""
from __future__ import annotations


def test_graded_mode_catalogue_suggestion_shows_its_mapped_library_picture():
    """12 Dec 2026, Graded mode (run a7ba3108): the Eevee's catalogue suggestion 77f8f57c has a verified mapping to
    TCGdex SV5a-078, which has a picture, yet the slab sheet said "No verified reference artwork"."""
    from app.catalogue_browser import SLAB_CATALOGUE_SQL, with_artwork_path

    assert "mapped.image_url as mapped_image_url" in SLAB_CATALOGUE_SQL
    assert "m.match_status='VERIFIED' and m.provider_entity_type='CARD_PRINTING'" in SLAB_CATALOGUE_SQL
    row = {"key": "c:77f8f57c", "catalogue_id": "77f8f57c", "source_kind": "CATALOGUE", "system_code": "POKEMON_TCG",
           "display_image_url": None, "mapped_provider": "TCGdex", "mapped_language": "Japanese",
           "mapped_provider_id": "SV5a-078", "mapped_image_url": "https://assets.tcgdex.net/ja/SV/SV5a/078/high.webp"}
    out = with_artwork_path(row)
    assert out["reference_image_path"].startswith("/api/v1/catalogue-browser/reference-image?")
    assert "provider_id=SV5a-078" in out["reference_image_path"] and "provider=TCGdex" in out["reference_image_path"]
    assert not any(key.startswith("mapped_") for key in out)
    # Its own approved photo wins; a host the library route would refuse gives no picture.
    assert "reference_image_path" not in with_artwork_path({**row, "display_image_url": "https://cdn.shopify.com/x.png"})
    assert "reference_image_path" not in with_artwork_path({**row, "mapped_image_url": "https://example.com/x.png"})
