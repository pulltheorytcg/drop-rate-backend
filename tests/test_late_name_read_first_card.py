"""The late name read's own scans (NAME_BAND_REPLAY at 7431803, 8 Dec 2026): the card shown first, and early.

The 9 scans the whole-card late read newly got right (the five printing-unknown cards excluded, Fable's data rule):
its real read text, against each card's stored paid suggestions (public card data; synthetic ids). The server's
answer is the real free_first.apply with the late read's record; the first card must be the seller's card, and the
early sheet must name the same card. In all nine the paid list already had that card first, so the order seen
does not change: the late read's gain is the free reader answering (and the early sheet), not a re-order.

FP-047 found a gap fixed here: its only same-number suggestion was named "Vegeta (Mini) : DA - FP-047 (Tournament
Pack 07)", which no card prints, so choose() found nothing to put first; core_name() drops such a suffix.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app import free_first

ON = SimpleNamespace(ocr_free_first_number_name=True, ocr_free_first_number_picture=True)


def cand(i, number, name, rejected=False, set_name=None):
    return {"id": f"c{i}", "rank": i, "hard_rejected": rejected, "catalogue_id": f"cat{i}" if number else None,
            "candidate_snapshot": {"card_number": number, "name": name, "set_name": set_name}}


PAID = {
    "BT18-097": [cand(1, "BT18-097", "Bulma, Searching for Adventure"), cand(2, None, "Bulla, Shopping With Dad"),
                 cand(3, None, "Chain Attack Borgos", True)],
    "BT23-048": [cand(1, "BT23-048", "Piccolo, Combo With an Old Enemy"), cand(2, None, "Piccolo, Combo With an Old Enemy"),
                 cand(3, None, "Indomitable SS Son Goku Jr.", True)],
    "BT18-025": [cand(1, "BT18-025", "Rage Shenron, Impenetrable Evil", set_name="Z01 Booster"),
                 cand(2, "BT18-025", "Rage Shenron, Impenetrable Evil", set_name="Pre-Release"),
                 cand(3, None, "SS Son Goten, Released Power", True)],
    "FP-047": [cand(1, "FP-047", "Vegeta (Mini) : DA - FP-047 (Tournament Pack 07)"), cand(2, None, "Vegeta (Mini) : DA"),
               cand(3, None, "Vegeta")],
    "FP-046": [cand(1, "FP-046", "Nappa"), cand(2, "FP-046", "Nappa - FP-046 (Tournament Pack 07)"), cand(3, None, "Nappa")],
}
# (truth number, the late read's whole-card text, the strip's name text) as read on the 9 scans.
SCANS = [
    ("BT18-097", "Bulma, Searching for Adventure | 1 | BRTTLE | 5000 | i+0 | BULMA", "SaaccbingfnrAdventure | BRTTLE"),
    ("BT23-048", "Piccolo, ComboWith an Old Enemy | 6 | BRTTLE | 0009", "PiccoloCoWithnOldey | 6 | BRTTLE"),
    ("BT18-025", "Rage Shenron,Impenetrable Evil | ATTLE | 5000 | Unicue", "Rage Shenron,mpenetrable Evi | SAYTLE"),
    ("BT18-025", "Rage Shenron, Impenetrable Evil | BATTLE | 000 | + | Unigue", "RageShenronmpenetrableEvil | BRTTLE"),
    ("FP-047", "in Rest Mode,your <Vegeta (Mini):DA> Leader | 20000 | 3 | 00000", ""),
    ("FP-046", "Nappa | 25000 | 3 | OBS7S | On Play lf your Leader is <Vegeta>", ""),
    ("BT18-097", "Bulma,Searching forAdventure | 1 | BAITTLE | 0+5000 | BULMA", ""),
    ("BT18-097", "Bulma, Searching for Adventure | 1 | BATTLE | 5000 | +0 | BULMA", "Bulmaearchingfordventre | 1 | BATTLE"),
    ("BT18-025", "Rage Shenron,Impenetrable Evil | BATTLE | 5000 | +0 | Unigue Critical  Blocker", "RageShenronenetrablevi | BATTLE"),
]


def record(number, band, name_text):
    return {"would_accept": True, "accepted_by": "NAME_BAND", "snapped_number": number, "name_text": name_text,
            "strip_text": number, "name_band_text": band, "name_agrees": True}


@pytest.mark.parametrize("number,band,name_text", SCANS)
def test_the_late_reads_card_is_shown_first(number, band, name_text):
    paid = {"run": {"id": "run"}, "candidates": [dict(c) for c in PAID[number]]}
    served = free_first.apply(paid, record(number, band, name_text), ON)
    assert served["free_reader"]["shown_first"] is True and served["free_reader"]["by"] == "NAME_BAND"
    first = served["candidates"][0]
    assert first["candidate_snapshot"]["card_number"] == number and first["id"] == "c1"   # the paid first: unchanged
    assert [c["rank"] for c in served["candidates"]] == list(range(1, len(served["candidates"]) + 1))


class _Library:
    def __init__(self, number):
        self.number = number

    async def fetch(self, sql, *args):
        return [{"provider": "x", "provider_id": c["id"], "name": c["candidate_snapshot"]["name"], "card_number": self.number,
                 "language": "English", "set_id": None, "rarity": None, "image_url": f"https://example.test/{c['id']}.png"}
                for c in PAID[self.number] if c["candidate_snapshot"]["card_number"] == self.number]


@pytest.mark.parametrize("number,band,name_text", SCANS)
def test_the_early_sheet_names_the_same_card(number, band, name_text, monkeypatch):
    async def candidates(connection, reads):
        names = {c["candidate_snapshot"]["name"] for c in PAID[number] if c["candidate_snapshot"]["card_number"] == number}
        return {number: names | {free_first.core_name(n, number) for n in names}}    # the library holds the short name too
    monkeypatch.setattr("app.free_number_reader._candidates", candidates)
    early = asyncio.run(free_first.early_card(_Library(number), record(number, band, name_text)))
    assert early is not None and early["by"] == "NAME_BAND" and early["card"]["number"] == number
    chosen = free_first.choose(record(number, band, name_text), PAID[number])
    assert free_first.core_name(chosen["candidate_snapshot"]["name"], number) == early["card"]["name"]
