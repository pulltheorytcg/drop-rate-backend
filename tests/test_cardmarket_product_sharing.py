"""24-F F1 step 2: one Cardmarket product never prices different printings.

Fixtures are the 2 Dec 2026 report's own example groups, as stored on
production (read-only check, 4 Dec 2026).
"""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import cardmarket_product_sharing as sharing
from app.price_accuracy import DIFFERENT_PRINTING, FACES_OF_ONE_CARD, FINISH_FIELDS, LANGUAGE_ONLY, sharing_kind
from app.r2_first_cardmarket import mtg_links

PROVEN = sharing.PROVEN_BASIS


def card(provider_id, name, number, *, set_id, rarity="Rare", language="English", system="POKEMON_TCG",
         table="market", quotes=None, finish=None):
    return {"provider": "TCGDEX", "system_code": system, "language": language, "provider_id": provider_id,
            "name": name, "set_id": set_id, "card_number": number, "finish": finish, "rarity": rarity,
            "table": table, "quotes": quotes or []}


def tcgdex(product, field="trend"):
    return [{"source": "TCGDEX_CARDMARKET", "product_id": product, "source_field": field}]


def cardtrader(product, name, number, set_id, *, basis=PROVEN):
    identity = {"name": name, "set_id": set_id, "card_number": number}
    return [{"source": "CARDMARKET_CATALOGUE", "product_id": product, "source_field": field,
             "match_basis": basis, "reference_identity": identity} for field in ("trend", "trend-holo")]


ARCEUS = [card(f"pl4-AR{n}", "Arceus", f"AR{n}/99", set_id="pl4", quotes=tcgdex("278861")) for n in range(1, 10)]
BROCK_NAMES = {"15": ("Brock", "Holo Rare"), "66": ("Brock's Geodude", "Common"), "68": ("Brock's Mankey", "Common"),
               "69": ("Brock's Onix", "Common"), "70": ("Brock's Rhyhorn", "Common"),
               "72": ("Brock's Sandshrew", "Common"), "74": ("Brock's Zubat", "Common"), "98": ("Brock", "Rare")}
BROCK = [card(f"gym1-{n}", name, f"{n}/132", set_id="gym1", rarity=rarity, quotes=tcgdex("274151"))
         for n, (name, rarity) in BROCK_NAMES.items()]
BROCK.append(card("gym1-15", "Brock", "15/132", set_id="gym1", rarity="Holo Rare", table="catalogue",
                  quotes=cardtrader("274151", "Brock", "15/132", "gym1")))
EEVEE = [card(f"smp-SM{n}", "Eevee GX", f"SM{n}/248", set_id="smp", rarity="Promo", quotes=tcgdex("369353"))
         for n in (174, 175, 176, 233, 242)]
EEVEE.append(card("smp-SM174", "Eevee GX", "SM174/248", set_id="smp", rarity="Promo", table="catalogue",
                  quotes=cardtrader("369353", "Eevee GX", "SM174/248", "smp")))


def ids(cards):
    return sorted(c["provider_id"] for c in cards)


def test_arceus_ar1_to_ar9_on_one_product_none_keeps_the_price():
    [decision] = sharing.plan_reference_cards(ARCEUS)
    assert decision["cardmarket_product_id"] == "278861" and decision["kind"] == sharing.DIFFERENT_PRINTING
    assert decision["keep"] is None
    assert ids(decision["clear"]) == sorted(f"pl4-AR{n}" for n in range(1, 10))
    assert len(decision["rows"]) == 9


def test_brock_keeps_its_exact_number_link_and_his_pokemon_lose_it():
    decisions = sharing.plan_reference_cards(BROCK)
    trend = next(d for d in decisions if d["source_field"] == "trend")
    assert trend["keep"]["provider_id"] == "gym1-15"
    assert ids(trend["clear"]) == ["gym1-66", "gym1-68", "gym1-69", "gym1-70", "gym1-72", "gym1-74", "gym1-98"]
    assert all(key[3] != "gym1-15" for key, _ in trend["rows"]), "the proven card keeps both of its rows"
    # The holo field is held only by Brock himself: no share, no decision.
    assert [d["source_field"] for d in decisions] == ["trend"]


def test_eevee_gx_promos_keep_only_sm174():
    [decision] = sharing.plan_reference_cards(EEVEE)
    assert decision["keep"]["provider_id"] == "smp-SM174"
    assert ids(decision["clear"]) == ["smp-SM175", "smp-SM176", "smp-SM233", "smp-SM242"]


def test_summary_counts_cards_not_rows_and_a_kept_card_keeps_its_proven_row():
    reference = sharing.plan_reference_cards(ARCEUS + BROCK + EEVEE)
    totals = sharing.summary(reference, [])
    assert totals["products"] == 3
    assert totals["cards_lose_price"] == 9 + 7 + 4
    assert totals["cards_keep_corrected_price"] == 2
    # Brock 15/132 also carries a TCGdex share of another card's product.
    other = card("gym1-16", "Erika", "16/132", set_id="gym1", quotes=tcgdex("274151", "trend-holo"))
    tangled = BROCK + [other]
    brock_tcgdex = next(c for c in tangled if c["provider_id"] == "gym1-15" and c["table"] == "market")
    brock_tcgdex["quotes"] = brock_tcgdex["quotes"] + tcgdex("274152")
    erika = card("gym1-17", "Erika", "17/132", set_id="gym1", quotes=tcgdex("274152"))
    decisions = sharing.plan_reference_cards(tangled + [erika])
    totals = sharing.summary(decisions, [])
    assert totals["cards_keep_corrected_price"] == 1, "Brock keeps his catalogue row"
    erika_share = next(d for d in decisions if d["cardmarket_product_id"] == "274152")
    assert ((("TCGDEX", "POKEMON_TCG", "English", "gym1-15"), "market")) in erika_share["rows"]
    brock_share = next(d for d in decisions if d["cardmarket_product_id"] == "274151" and d["source_field"] == "trend")
    assert all(key[3] != "gym1-15" for key, _ in brock_share["rows"]), "his proven catalogue row is never withheld"


def test_faces_languages_and_finish_fields_are_not_wrong_shares():
    front = card("428001:BT1-084.png", "Frieza", "BT1-084", set_id="428001", rarity="Uncommon[UC]",
                 system="DRAGON_BALL_SUPER_MASTERS", quotes=tcgdex("316548"))
    back = card("428001:BT1-084_b.png", "Frieza, The Galactic Emperor", "BT1-084", set_id="428001",
                rarity="Uncommon[UC]", system="DRAGON_BALL_SUPER_MASTERS", quotes=tcgdex("316548"))
    english = card("sv1-1", "Sprigatito", "1/198", set_id="sv1", quotes=tcgdex("700001"))
    japanese = card("SV1S-1", "Nyahoja", "1/198", set_id="SV1S", language="Japanese", quotes=tcgdex("700001"))
    normal = card("x-1", "Card", "1/10", set_id="x", quotes=tcgdex("800001", "trend"))
    holo = card("x-1h", "Card", "1h/10", set_id="x", quotes=tcgdex("800001", "trend-holo"))
    assert sharing.plan_reference_cards([front, back, english, japanese, normal, holo]) == []
    assert sharing.kind_of([front, back]) == sharing.FACES_OF_ONE_CARD
    assert sharing.kind_of([english, japanese]) == sharing.LANGUAGE_ONLY
    # A different number on the "back" is not a face of the same card.
    other = dict(back, card_number="BT1-085")
    assert sharing.kind_of([front, other]) == sharing.DIFFERENT_PRINTING


def test_name_only_links_and_two_proven_cards_keep_nothing():
    name_only = [card("a-1", "Pikachu", "1/10", set_id="a", quotes=tcgdex("900001")),
                 card("a-2", "Pikachu", "2/10", set_id="a", table="catalogue",
                      quotes=cardtrader("900001", "Pikachu", "2/10", "a", basis="UNIQUE_NAME_IN_COMPLETE_RELEASE_CHECKLISTS"))]
    [decision] = sharing.plan_reference_cards(name_only)
    assert decision["keep"] is None
    both = [card("b-1", "Mew", "1/10", set_id="b", table="catalogue", quotes=cardtrader("900002", "Mew", "1/10", "b")),
            card("b-2", "Mew", "2/10", set_id="b", table="catalogue", quotes=cardtrader("900002", "Mew", "2/10", "b"))]
    decisions = sharing.plan_reference_cards(both)
    assert [d["source_field"] for d in decisions] == ["trend", "trend-holo"]
    assert all(d["keep"] is None and ids(d["clear"]) == ["b-1", "b-2"] for d in decisions)
    # A link whose stored identity names another card proves nothing.
    lying = [card("c-1", "Mew", "1/10", set_id="c", table="catalogue", quotes=cardtrader("900003", "Mew", "9/10", "c")),
             card("c-2", "Mewtwo", "2/10", set_id="c", quotes=tcgdex("900003"))]
    assert sharing.plan_reference_cards(lying)[0]["keep"] is None


@pytest.mark.parametrize("quotes", [
    [{"source": "TCGDEX_CARDMARKET", "product_id": "0", "source_field": "trend"}],
    [{"source": "TCGDEX_CARDMARKET", "product_id": "abc", "source_field": "trend"}],
    [{"source": "TCGDEX_CARDMARKET", "product_id": None}],
    [{"source": "TCGDEX_TCGPLAYER", "product_id": "278861", "source_field": "market"}],
    ["not a quote"],
    "not a list",
])
def test_invalid_provider_data_never_forms_a_group(quotes):
    rows = [card("d-1", "A", "1/2", set_id="d", quotes=quotes), card("d-2", "B", "2/2", set_id="d", quotes=quotes)]
    assert sharing.plan_reference_cards(rows) == []


def test_magic_rows_that_tell_nothing_apart_all_lose_and_foil_fields_stay():
    rows = [{"reference_key": f"x:{i}", "system_code": "MAGIC_THE_GATHERING", "cardmarket_product_id": 16935,
             "source_field": "trend"} for i in range(3)]
    rows += [{"reference_key": "x:a", "system_code": "MAGIC_THE_GATHERING", "cardmarket_product_id": 830163, "source_field": "trend"},
             {"reference_key": "x:b", "system_code": "MAGIC_THE_GATHERING", "cardmarket_product_id": 830163, "source_field": "trend-foil"}]
    [decision] = sharing.plan_storage_guides(rows)
    assert decision["cardmarket_product_id"] == "16935" and decision["reference_keys"] == ["x:0", "x:1", "x:2"]
    assert sharing.summary([], [decision])["cards_lose_price"] == 3


def test_mtg_links_drops_a_product_field_held_by_two_printings():
    products = {"16935": {"categoryName": "Magic Single", "name": "Underground Sea"},
                "830163": {"categoryName": "Magic Single", "name": "The One Ring"}}
    rows = [{"key": "x:1", "name": "Underground Sea", "set_id": "3ED", "finish": "nonfoil", "details": {"cardmarket_product_id": "16935"}},
            {"key": "x:2", "name": "Underground Sea", "set_id": "3ED", "finish": "nonfoil", "details": {"cardmarket_product_id": "16935"}},
            {"key": "x:3", "name": "The One Ring", "set_id": "LTR", "finish": "nonfoil", "details": {"cardmarket_product_id": "830163"}},
            {"key": "x:4", "name": "The One Ring", "set_id": "LTR", "finish": "foil", "details": {"cardmarket_product_id": "830163"}}]
    links = mtg_links(rows, products)
    assert "x:1" not in links and "x:2" not in links
    assert links["x:3"][0] == links["x:4"][0] == 830163 and links["x:3"][1] != links["x:4"][1]


def test_report_counts_faces_of_one_card_as_expected():
    def label(reference, name, language="English"):
        return {"language": language, "name": name, "set_name": "Galactic Battle", "card_number": "BT1-084",
                "finish": None, "rarity": "Uncommon[UC]", "reference": reference}
    pair = [label("428001:BT1-084.png", "Frieza"), label("428001:BT1-084_b.png", "Frieza, The Galactic Emperor")]
    assert sharing_kind({"trend": pair}) == FACES_OF_ONE_CARD
    assert sharing_kind({"trend": [pair[0], dict(pair[1], card_number="BT1-085")]}) == DIFFERENT_PRINTING
    assert sharing_kind({"trend": [pair[0], dict(pair[0], language="Japanese", reference="j")]}) == LANGUAGE_ONLY
    assert sharing_kind({"trend": [pair[0]], "trend-foil": [pair[1]]}) == FINISH_FIELDS


def test_applying_needs_the_confirm_word_and_never_touches_the_database_without_it():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))
    for confirm in (None, "yes", "clear wrong shared prices"):
        with pytest.raises(HTTPException) as error:
            asyncio.run(sharing.repair_shared_products(sharing.RepairRequest(dry_run=False, confirm=confirm),
                                                       request, SimpleNamespace(user_id="u")))
        assert error.value.status_code == 422 and sharing.CONFIRM_WORD in error.value.detail
    with pytest.raises(Exception):
        sharing.RepairRequest(dry_run=False, confirm="x", extra=True)


class FakeConnection:
    """Records statements; the block insert answers like ON CONFLICT DO NOTHING."""

    def __init__(self, existing_blocks=()):
        self.blocks = set(existing_blocks)
        self.statements = []

    def transaction(self):
        connection = self

        class Transaction:
            async def __aenter__(self):
                return connection

            async def __aexit__(self, *exc):
                return False
        return Transaction()

    async def fetchval(self, sql, *args):
        self.statements.append((sql.split()[0], args))
        if "cardmarket_product_blocks" in sql:
            key = args[:3]
            if key in self.blocks:
                return None
            self.blocks.add(key)
            return 1
        return 999

    async def execute(self, sql, *args):
        self.statements.append((sql.split()[0], args))
        return "UPDATE 1"


def test_apply_withholds_only_losing_rows_and_a_retry_writes_no_second_block():
    reference = sharing.plan_reference_cards(BROCK)
    connection = FakeConnection()
    written = asyncio.run(sharing.apply_plan(connection, reference, [], actor="founder"))
    assert written == {"blocks": 1, "rows_withheld": 7, "storage_rows_expired": 0}
    withheld = [args[3] for verb, args in connection.statements if verb == "update"]
    assert sorted(withheld) == ["gym1-66", "gym1-68", "gym1-69", "gym1-70", "gym1-72", "gym1-74", "gym1-98"]
    again = FakeConnection(existing_blocks=connection.blocks)
    assert asyncio.run(sharing.apply_plan(again, reference, [], actor="founder"))["blocks"] == 0


def test_grants_snapshot_matches_the_migration():
    """The app inserts blocks as tcg_api; the snapshot lists the migration's grants until refreshed."""
    import json as _json
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    grants = _json.loads((root / "tests/fixtures/tcg_api_production_grants.json").read_text(encoding="utf-8"))
    migration = (root / "database/migrations/20261204150000_cardmarket_shared_product_blocks.sql").read_text(encoding="utf-8")
    assert "grant select, insert on tcg.cardmarket_product_blocks to tcg_api;" in migration
    assert grants["tcg.cardmarket_product_blocks"] == "s i"
    assert "update on tcg.cardmarket_product_blocks" not in migration and "delete on tcg.cardmarket_product_blocks" not in migration
