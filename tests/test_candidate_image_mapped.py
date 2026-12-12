"""A catalogue candidate with no picture of its own shows its verified library printing's picture (12 Dec 2026).

Owner scan 7488eec2 (EB01-003): catalogue rows mapped to Punk Records _p3 and _p4 showed no picture on their version
tiles, though the card library holds both. The image route now falls back to the verified mapping's library picture."""
from __future__ import annotations

import inspect

from app import recognition


def test_the_image_route_falls_back_to_the_verified_mapping_picture():
    source = inspect.getsource(recognition.recognition_candidate_image)
    assert "nullif(mapped.image_url,'')" in source
    assert "m.match_status='VERIFIED'" in source and "m.provider_entity_type='CARD_PRINTING'" in source
    assert "lib.image_url like 'https://%'" in source
    # The card's own picture and the seller-picked printing's picture still come first.
    order = [source.index(token) for token in ("reference_image_url", "nullif(ref.image_url,'')", "nullif(mapped.image_url,'')")]
    assert order == sorted(order)
