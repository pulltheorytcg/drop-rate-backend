"""Fix 5 (3 Dec 2026): HTML entities in card names.

"Kid &amp; Killer" (Punk Records) and "Babidi&#039;s Spaceship" (Bandai Fusion
World, double-encoded alt text) were stored as names. Names are decoded at
ingest and before every name comparison; the stored rows are repaired by
migration 20261203153500 (PGlite test: tests/html_entity_names_pglite.mjs).
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from app.html_text import decode_entities

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database" / "migrations" / "20261203153500_decode_html_entities_in_card_names.sql"


# ---------------------------------------------------------------- the helper

@pytest.mark.parametrize("raw, expected", [
    ("Kid &amp; Killer", "Kid & Killer"),
    ("Babidi&#039;s Spaceship", "Babidi's Spaceship"),
    ("Babidi&#39;s", "Babidi's"),
    ("Babidi&#x27;s", "Babidi's"),
    ("&quot;Q&quot; &lt;x&gt;", '"Q" <x>'),
    ("Kid &amp;amp; Killer", "Kid & Killer"),          # double encoded
    ("Babidi&amp;#039;s", "Babidi's"),
    ("Kid & Killer", "Kid & Killer"),                 # already plain: unchanged
    ("ヨサク&amp;ジョニー", "ヨサク&ジョニー"),
    ("", ""),
])
def test_decode_entities(raw, expected):
    assert decode_entities(raw) == expected
    assert decode_entities(decode_entities(raw)) == expected  # idempotent


def test_decode_entities_leaves_non_strings_alone():
    assert decode_entities(None) is None
    assert decode_entities(12) == 12


# ---------------------------------------------------------------- matching

def test_engine_treats_encoded_and_plain_names_as_equal():
    from app.recognition_engine import NAME_CONFLICT_MIN_CONFIDENCE, _name_aliases, _name_similarity, _ratio
    from app.recognition_cardsight import NAME_AGREEMENT

    assert _name_similarity("Kid & Killer", "Kid &amp; Killer") == 1.0
    assert _name_similarity("Kid & Killer", "Kid &amp; Killer") >= NAME_AGREEMENT
    assert _name_similarity("Babidi's Spaceship", "Babidi&#039;s Spaceship") == 1.0
    assert _ratio("Kid & Killer", "Kid &amp; Killer") == 1.0
    assert _name_aliases("Kid &amp; Killer") == _name_aliases("Kid & Killer")
    # Different names still differ.
    assert _name_similarity("Kid & Killer", "Chaka &amp; Pell") < 0.5
    assert NAME_CONFLICT_MIN_CONFIDENCE > 0


def test_punk_records_client_name_keys_decode():
    from app.punk_records_client import _name_alias_keys, _name_key, _norm

    assert _name_key("Kid &amp; Killer") == _name_key("Kid & Killer")
    assert _name_alias_keys("Kid &amp; Killer") == _name_alias_keys("Kid & Killer")
    assert _norm("Kid &amp; Killer") == "kid & killer"


def test_cardtrader_recognition_norm_decodes():
    from app.cardtrader_recognition import _compact, _norm

    assert _norm("Kid &amp; Killer") == _norm("Kid & Killer")
    assert _compact("Babidi&#039;s Spaceship") == _compact("Babidi's Spaceship")


def test_price_name_matchers_are_unchanged():
    """Cardmarket price matching keeps its reviewed one-layer decoding (see
    test_fusion_numbered_market: double-encoded names must not match); the
    stored names are fixed at ingest and by the migration instead."""
    from app.r2_first_cardmarket import normalized as r2_normalized

    assert r2_normalized("Babidi&#039;s Spaceship") != r2_normalized("Babidi's Spaceship")


# ---------------------------------------------------------------- ingest

def _punk_card(ident="EB01-003", name="Kid &amp; Killer"):
    return dict(id=ident, pack_id="569901", name=name,
                img_full_url=f"https://en.onepiece-cardgame.com/images/cardlist/card/{ident}.png")


def test_punk_pack_artwork_decodes_and_still_matches_index():
    from app.reference_artwork import match_existing_artwork, punk_pack_artwork

    art, _ = punk_pack_artwork([_punk_card()], language="English", set_id="569901")
    assert art["EB01-003"]["name"] == "Kid & Killer"
    assert match_existing_artwork([{"provider_id": "EB01-003", "name": "Kid & Killer"}], art)


def test_punk_feed_decodes_card_and_pack_names():
    from app.reference_feeds import ReferenceFeeds

    async def run():
        feed = ReferenceFeeds()

        async def get(url):
            if url.endswith("cards_by_id.json"):
                return {"EB01-003": {"name": "Kid &amp; Killer", "pack_id": "569901"}}
            if url.endswith("packs.json"):
                return [{"id": "569901", "name": "Promotion &amp; Events"}]
            return [_punk_card()] if "/english/" in url else []

        feed.get = get
        try:
            return [entry async for entry in feed.punk()]
        finally:
            await feed.close()

    entries = asyncio.run(run())
    record, cards = entries[0]
    assert record["name"] == "Promotion & Events"
    assert cards[0]["name"] == "Kid & Killer"
    # The decoded index name still matches the decoded pack art, so the image is kept.
    assert cards[0]["image_url"].startswith("https://en.onepiece-cardgame.com/")
    assert entries[1][1][0]["name"] == "Kid & Killer"


FUSION_HTML = """
<a class="cardStr" data-src="detail.php?card_no=FB03-101">
  <img alt="FB03-101 Babidi&amp;#039;s Spaceship" data-src="/fw/images/cards/card/en/FB03-101.webp">
</a>
<a class="cardStr" data-src="detail.php?card_no=FB01-001&amp;p=_p1">
  <img alt="FB01-001 Son Goku &amp;amp; Vegeta" data-src="/fw/images/cards/card/en/FB01-001_p1.webp">
</a>
"""


def test_fusion_checklist_decodes_double_encoded_alt_text():
    from app.reference_public import bandai_cards

    cards = bandai_cards(FUSION_HTML, fusion=True, url="https://www.dbs-cardgame.com/fw/en/cardlist/",
                         set_id="583003")
    assert [c["name"] for c in cards] == ["Babidi's Spaceship", "Son Goku & Vegeta"]


def test_masters_checklist_and_set_names_decode():
    from app.reference_public import bandai_cards, bandai_sets

    html = """
    <dl class="cardListCol"><dt class="cardNumber">BT1-001</dt><dd class="cardName">Kid &amp;amp; Killer</dd>
    <img class="zoomcard" src="/images/BT1-001.png"></dl>"""
    cards = bandai_cards(html, fusion=False, url="https://www.dbs-cardgame.com/us-en/cardlist/", set_id="428001")
    assert cards[0]["name"] == "Kid & Killer"
    sets = bandai_sets('<a data-val="583003">Set &amp;amp; Friends</a>', fusion=True)
    assert sets == {"583003": "Set & Friends"}


def test_fusion_rarity_receipt_matches_decoded_names():
    """Filtered rarity pages go through the same parser, so receipts still bind."""
    from app.fusion_official_rarity import attach_rarities, verified_base_reference
    from app.reference_public import bandai_cards

    url = "https://www.dbs-cardgame.com/fw/en/cardlist/"
    html = FUSION_HTML.split("</a>")[0] + "</a>"
    cards = bandai_cards(html, fusion=True, url=url, set_id="583003")
    sources = [dict(card, rarity="UC", rarity_source_url=url + "?rarity", source_sha256="0" * 64)
               for card in bandai_cards(html, fusion=True, url=url, set_id="583003")]
    attached = attach_rarities(cards, sources, set_id="583003", language="English")[0]
    assert attached["rarity"] == "UC"
    receipt = attached["evidence"]["rarity_reference"]
    assert receipt["reference_identity"]["name"] == "Babidi's Spaceship"
    row = dict(attached, provider="Bandai Official", system_code="DRAGON_BALL_SUPER_FUSION_WORLD",
               language="English", set_id="583003")
    assert verified_base_reference(row)


def test_save_reference_set_decodes_as_a_backstop():
    from app.reference_library import save_reference_set

    class Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Connection:
        def __init__(self):
            self.set_args = None
            self.card_args = None

        def transaction(self):
            return Tx()

        async def execute(self, sql, *args):
            self.set_args = args

        async def executemany(self, sql, rows):
            self.card_args = list(rows)

    connection = Connection()
    record = {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
              "set_id": "569901", "name": "Promo &amp; Events", "source_url": "https://example.test/packs.json"}
    cards = [{"provider_id": "EB01-003_p2", "name": "Kid &amp; Killer", "card_number": "EB01-003",
              "source_url": "https://example.test/card.json"}]
    asyncio.run(save_reference_set(connection, record, cards))
    assert connection.set_args[4] == "Promo & Events"
    assert connection.card_args[0][5] == "Kid & Killer"
    # Inputs are not mutated.
    assert record["name"] == "Promo &amp; Events" and cards[0]["name"] == "Kid &amp; Killer"


# ---------------------------------------------------------------- migration rules

def _statements(sql: str) -> str:
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


def test_migration_is_exact_idempotent_audited_and_grant_free():
    sql = MIGRATION.read_text(encoding="utf-8")
    body = _statements(sql)
    assert body.strip().startswith("begin;") and body.rstrip().endswith("commit;")
    # Only rows whose text still changes when decoded.
    assert "c.name <> pg_temp.fix5_decode_entities(c.name)" in body
    assert "r.name <> pg_temp.fix5_decode_entities(r.name)" in body
    # Only the tables and columns named in the header.
    updated = set(re.findall(r"update\s+(tcg\.\w+)", body, flags=re.IGNORECASE))
    assert updated == {"tcg.catalogue_products", "tcg.reference_cards"}
    assert "insert into tcg.audit_events" in body
    assert "refreshed_at" not in body
    # No schema, grant, RLS or permanent function change; no deletes.
    for forbidden in (r"\bgrant\b", r"\brevoke\b", r"\bdelete\s+from\b", r"\btruncate\b", r"\balter\s+table\b",
                      r"\bdrop\s+table\b", r"create\s+(or\s+replace\s+)?function\s+(?!pg_temp\.)", r"\btcg_api\b",
                      r"row\s+level\s+security"):
        assert not re.search(forbidden, body, flags=re.IGNORECASE), forbidden
    assert "drop function pg_temp.fix5_decode_entities(text);" in body
    # A dry-run SELECT is documented in the comments.
    assert "-- Dry run" in sql and "--   rollback;" in sql


def test_migration_is_numbered_after_label_provenance_and_unique():
    names = sorted(p.name for p in MIGRATION.parent.glob("*.sql"))
    stamps = [n.split("_", 1)[0] for n in names]
    assert MIGRATION.name.split("_", 1)[0] > "20261203090000"
    assert stamps.count(MIGRATION.name.split("_", 1)[0]) == 1
