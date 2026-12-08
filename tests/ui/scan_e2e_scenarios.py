"""Synthetic answers for the headless scanner end-to-end test: shaped on the live EB01-003 scan of 8 Dec 2026,
with made-up ids. The pictures are our own proxy paths (the stubbed server answers them with a 1×1 PNG)."""
from __future__ import annotations

RUN_ID = "20000000-0000-4000-8000-0000000e2e01"


def _tile(provider_id: str, label: str, set_name: str, rarity: str) -> dict:
    return {"provider": "Punk Records", "provider_id": provider_id, "language": "English", "printing_label": label,
            "set_name": set_name, "set_id": "569901", "rarity": rarity,
            "image_url": f"https://en.onepiece-cardgame.com/images/cardlist/card/{provider_id}.png",
            "reference_image_path": "/api/v1/catalogue-browser/reference-image?provider=Punk+Records"
                                    f"&language=English&provider_id={provider_id}&v=e2e"}


KID_FREE = {"card": {"number": "EB01-003", "name": "Kid & Killer"}, "by": "NAME", "printings": [
    _tile("EB01-003", "Base", "EXTRA BOOSTER -MEMORIAL COLLECTION- [EB-01]", "Rare"),
    _tile("EB01-003_p1", "Alt art – BOOSTER PACK -THE AZURE SEA’S SEVEN- [OP14-EB04]",
          "BOOSTER PACK -THE AZURE SEA’S SEVEN- [OP14-EB04]", "Special"),
    _tile("EB01-003_p2", "Same art, different release", "Promotion card", "Rare"),
    _tile("EB01-003_p3", "Same art, different release", "Promotion card", "Rare")]}


def _candidate(n: int, **snapshot) -> dict:
    card = {"name": "Kid & Killer", "game": "One Piece", "set_name": "EXTRA BOOSTER -MEMORIAL COLLECTION-",
            "card_number": "EB01-003", "language": "English", "variant": "Foil", "rarity": "Rare", "product_type": "CARD",
            "image_url": None, **snapshot}
    return {"id": f"30000000-0000-4000-8000-00000000e2{n:02d}", "catalogue_id": f"40000000-0000-4000-8000-00000000e2{n:02d}",
            "rank": n, "score": round(0.97 - n * 0.002, 3), "source_kind": "CATALOGUE", "image_url": None,
            "market_value_minor": None, "candidate_snapshot": card}


def kid_result(run_id: str = RUN_ID, *, agree: bool = True) -> dict:
    """Today's answer: the same card (agree) or another card first (disagree)."""
    first = _candidate(1) if agree else _candidate(1, name="Eustass Kid", card_number="OP01-051", set_name="ROMANCE DAWN")
    return {"run": {"id": run_id, "decision": "NEEDS_REVIEW", "top_catalogue_id": first["catalogue_id"], "risk_flags": [],
                    "ai_observation": {"object_type": "CARD", "game": "One Piece", "language": "English",
                                       "name_guess": first["candidate_snapshot"]["name"],
                                       "card_number": first["candidate_snapshot"]["card_number"]}},
            "candidates": [first, _candidate(2, set_name="Promotion card")]}
