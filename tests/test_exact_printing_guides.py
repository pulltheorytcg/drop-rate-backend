"""One Piece and Fusion World guides by exact printing (exact_printing_guides.py, flag off).

Every case builds a tiny library, CardTrader export and pair of Cardmarket files in memory.
"""
import asyncio
import gzip
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app import exact_printing_guides as x
from app import market_price as mp

NOW = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
FX = SimpleNamespace(rate=Decimal("0.85"), source="ECB_EURO_REFERENCE_RATES", effective_at=NOW, retrieved_at=NOW)
OP, FW = x.ONE_PIECE, x.FUSION
EN_EXP, JP_EXP, MIXED_EXP = 5229, 5484, 6696
ALL = ["en", "jp", "zh-CN", "kr", "fr"]


def ref(printing, name="Shanks", rarity="SecretRare", language="English", set_id=None, set_name=None,
        provider="Punk Records", system=OP):
    number = printing.split("_")[0]
    english = language == "English"
    return {"provider": provider, "system_code": system, "language": language, "provider_id": printing,
            "set_id": set_id or ("569101" if english else "550101"), "name": name, "card_number": number,
            "rarity": rarity,
            "set_name": set_name or ("BOOSTER PACK -ROMANCE DAWN- [OP-01]" if english
                                     else "ブースターパック ROMANCE DAWN【OP-01】")}


def bp(number, ids, rarity="Secret Rare", version="", name="Shanks", languages=ALL, expansion=3332):
    return [expansion, name, number, rarity, version, list(ids), list(languages)]


def single(pid, expansion, name="Shanks (OP01-120)", category=(1621, "One Piece Single")):
    return {"idProduct": pid, "name": name, "idExpansion": expansion,
            "idCategory": category[0], "categoryName": category[1]}


def files(*products, packs=None):
    singles = {str(p["idProduct"]): p for p in products}
    packs = packs if packs is not None else [
        (EN_EXP, "Romance Dawn Booster"), (EN_EXP, "Romance Dawn Booster Box"),
        (JP_EXP, "Romance Dawn Booster (Non-English)"), (JP_EXP, "Romance Dawn Booster Box (Non-English)")]
    packaging = {str(9000 + i): {"idProduct": 9000 + i, "name": name, "idExpansion": expansion,
                                 "categoryName": "One Piece Booster"} for i, (expansion, name) in enumerate(packs)}
    return singles, packaging


EXPANSIONS = {"3332": "op01", "3847": "prb01"}


def link(refs, blueprints, singles, packaging, expansions=EXPANSIONS, system=OP):
    return x.exact_links(system, refs, blueprints, expansions, singles, packaging)


def pid(links, printing, language="English", provider="Punk Records"):
    found = links.get((provider, language, printing))
    return found and found["product"]["idProduct"]


# ------------------------------------------------------------------ set and expansion codes
@pytest.mark.parametrize("name,codes", [
    ("BOOSTER PACK -ROMANCE DAWN- [OP-01]", ("OP01",)),
    ("ブースターパック ROMANCE DAWN【OP-01】", ("OP01",)),
    ("BOOSTER PACK -ADVENTURE ON KAMI’S ISLAND- [OP15-EB04]", ("OP15", "EB04")),
    ("STARTER DECK -Straw Hat Crew- [ST-01]", ("ST01",)),
    ("Promotion card", ()), ("Other Product Card", ()), ("", ()), (None, ()),
    ("BOOSTER [OP-01] reprint", ()),      # the code must end the name
    ("BOOSTER [OP01-OP02]", ()),          # a range of one kind is not a two-release booster
])
def test_set_codes(name, codes):
    assert x.set_codes(OP, name) == codes


def test_fusion_event_pack_ranges_are_not_a_release():
    assert x.set_codes(FW, "BOOSTER PACK -AWAKENED PULSE- [FB01]") == ("FB01",)
    assert x.set_codes(FW, "ブースターパック 覚醒の鼓動[FB01]") == ("FB01",)
    assert x.set_codes(FW, "Release Event Pack [FB01 - FB05]") == ()
    assert x.set_codes(FW, "Release Event Pack [SB01/SB02]") == ()
    assert x.set_codes(FW, "Promotion Card") == ()
    assert x.set_codes(FW, "X [OP-01]") == ()  # another game's code


def test_expansion_code():
    assert x.expansion_code(OP, "op01") == "OP01" and x.expansion_code(OP, "eb-01") == "EB01"
    assert x.expansion_code(OP, "op01p") is None and x.expansion_code(OP, "promo") is None
    assert x.expansion_code(FW, "bt1") is None and x.expansion_code(FW, "fb07") == "FB07"


# ------------------------------------------------------------------ happy path
def world():
    refs = [ref("OP01-120"), ref("OP01-120_p1"),
            ref("OP01-120", "シャンクス", language="Japanese"), ref("OP01-120_p1", "シャンクス", language="Japanese")]
    blueprints = [bp("OP01-120", [690957, 768386], version="Secret Rare"),
                  bp("OP01-120a", [690958, 768387], rarity="Alternate Art", version="Alternate Art")]
    singles, packaging = files(single(690957, EN_EXP), single(690958, EN_EXP),
                               single(768386, JP_EXP), single(768387, JP_EXP))
    return refs, blueprints, singles, packaging


def test_base_and_single_parallel_link_in_each_language():
    links, report = link(*world())
    assert pid(links, "OP01-120") == 690957 and pid(links, "OP01-120_p1") == 690958
    assert pid(links, "OP01-120", "Japanese") == 768386 and pid(links, "OP01-120_p1", "Japanese") == 768387
    assert links[("Punk Records", "Japanese", "OP01-120")]["cardmarket_region"] == "Japanese"
    assert links[("Punk Records", "English", "OP01-120_p1")]["kind"] == "other"
    assert report["English"]["linked"] == 2 and report["Japanese"]["linked"] == 2


def test_same_input_twice_gives_the_same_links():
    assert link(*world()) == link(*world())


def test_japanese_printing_never_takes_the_english_product():
    refs, blueprints, singles, packaging = world()
    blueprints = [bp("OP01-120", [690957], version="Secret Rare")]  # CardTrader lists only the English ID
    links, report = link(refs[:1] + refs[2:3], blueprints, singles, packaging)
    assert pid(links, "OP01-120") == 690957 and pid(links, "OP01-120", "Japanese") is None
    assert report["Japanese"]["not_linked"] == {"no_single_product_in_language": 1}


def test_two_release_booster_reads_both_expansions():
    refs = [ref("EB04-001", "Jewelry Bonney", "L", set_id="569115",
                set_name="BOOSTER PACK -ADVENTURE ON KAMI’S ISLAND- [OP15-EB04]", provider="Bandai Official")]
    blueprints = [bp("EB04-001", [900], rarity="Leader", name="Jewelry Bonney", expansion=4446)]
    singles, packaging = files(single(900, 6456, "Jewelry Bonney (EB04-001)"),
                               packs=[(6456, "Adventure on Kami’s Island Booster")])
    links, _ = link(refs, blueprints, singles, packaging, {"4454": "op15", "4446": "eb04"})
    assert pid(links, "EB04-001", provider="Bandai Official") == 900
    # One of the two codes has no CardTrader expansion: the set is not tied at all.
    assert link(refs, blueprints, singles, packaging, {"4446": "eb04"})[0] == {}


def joint_world(holders=(4454,)):
    english = ref("EB04-009", "Farewell", "Rare", set_id="569115",
                  set_name="BOOSTER PACK -ADVENTURE ON KAMI’S ISLAND- [OP15-EB04]", provider="Bandai Official")
    other = ref("EB04-010", "Other", "Rare", set_id="569114",
                set_name="BOOSTER PACK -THE AZURE SEA’S SEVEN- [OP14-EB04]", provider="Bandai Official")
    japanese = ref("EB04-009", "別れ", "Rare", language="Japanese", set_id="550204",
                   set_name="エクストラブースター EGGHEAD CRISIS【EB-04】")
    blueprints = [bp("EB04-009", [879514, 870590], rarity="Rare", name="Farewell", expansion=e) for e in holders]
    singles, packaging = files(
        single(879514, 6456, "Farewell (EB04-009)"), single(870590, 6478, "Farewell (EB04-009)"),
        packs=[(6456, "Adventure on Kami’s Island Booster"), (6478, "Egghead Crisis Booster (Asia Region Legal)")])
    return [english, other, japanese], blueprints, singles, packaging


JOINT = {"4426": "op14", "4454": "op15", "4446": "eb04"}


def test_release_sold_apart_in_japan_is_read_from_the_joint_release():
    """CardTrader files EB04 cards under the English joint booster; the Japanese EB-04 set
    still gets only the product in Cardmarket's Japanese expansion."""
    links, _ = link(*joint_world(), JOINT)
    assert pid(links, "EB04-009", "Japanese") == 870590
    assert pid(links, "EB04-009", provider="Bandai Official") == 879514


def test_number_held_by_two_joint_releases_is_not_linked():
    links, report = link(*joint_world(holders=(4454, 4426)), JOINT)
    assert pid(links, "EB04-009", "Japanese") is None
    assert report["Japanese"]["not_linked"] == {"no_cardtrader_printing": 1}


def test_no_joint_release_in_the_library_means_no_wider_search():
    refs, blueprints, singles, packaging = joint_world()
    links, report = link(refs[2:], blueprints, singles, packaging, JOINT)
    assert links == {} and report["Japanese"]["not_linked"] == {"no_cardtrader_printing": 1}


# ------------------------------------------------------------------ fail closed
def test_several_parallels_price_only_the_base():
    refs, blueprints, singles, packaging = world()
    refs = refs[:2] + [ref("OP01-120_p2")]
    blueprints.append(bp("OP01-120m", [690959], rarity="Alternate Art", version="Manga Panel Alternate Art"))
    singles["690959"] = single(690959, EN_EXP)
    links, report = link(refs, blueprints, singles, packaging)
    assert set(links) == {("Punk Records", "English", "OP01-120")}
    assert report["English"]["not_linked"] == {"several_printings_of_one_number": 2}


def test_one_library_parallel_against_two_cardtrader_parallels_is_not_linked():
    refs, blueprints, singles, packaging = world()
    blueprints.append(bp("OP01-120m", [690959], rarity="Alternate Art", version="Manga Panel Alternate Art"))
    singles["690959"] = single(690959, EN_EXP)
    links, _ = link(refs[:2], blueprints, singles, packaging)
    assert set(links) == {("Punk Records", "English", "OP01-120")}


@pytest.mark.parametrize("version", ["Pre-Release Stamp", "Super Pre-Release Stamp", "Winner Pack Vol. 5",
                                     "Judge", "Gold Signed", "Limited Serial Numbered", "Championship 2024",
                                     "2nd Anniversary Set", "Tournament Pack Vol. 5", "Shonen Jump Promo"])
def test_event_version_is_never_taken_for_the_parallel(version):
    refs, blueprints, singles, packaging = world()
    blueprints[1] = bp("OP01-120p", [690958], rarity="Secret Rare", version=version)
    links, report = link(refs[:2], blueprints, singles, packaging)
    assert set(links) == {("Punk Records", "English", "OP01-120")}
    assert report["English"]["not_linked"] == {"no_cardtrader_printing": 1}


def test_promo_rarity_is_never_a_parallel():
    refs, blueprints, singles, packaging = world()
    blueprints[1] = bp("OP01-120", [690958], rarity="Promo", version="")
    assert set(link(refs[:2], blueprints, singles, packaging)[0]) == {("Punk Records", "English", "OP01-120")}


def test_base_rarity_must_agree():
    refs, blueprints, singles, packaging = world()
    refs[0]["rarity"] = "SuperRare"
    links, report = link(refs[:1], blueprints, singles, packaging)
    assert links == {} and report["English"]["not_linked"] == {"rarity_differs": 1}
    refs[0]["rarity"] = None  # One Piece needs a known rarity
    assert link(refs[:1], blueprints, singles, packaging)[0] == {}


def test_language_must_be_offered_by_cardtrader():
    refs, blueprints, singles, packaging = world()
    blueprints[0] = bp("OP01-120", [690957, 768386], version="Secret Rare", languages=["en", "fr"])
    links, report = link([refs[0], refs[2]], blueprints, singles, packaging)
    assert set(links) == {("Punk Records", "English", "OP01-120")}
    assert report["Japanese"]["not_linked"] == {"language_not_offered": 1}


def test_set_without_a_release_code_or_with_a_doubled_expansion_code_is_not_tied():
    refs, blueprints, singles, packaging = world()
    promo = [dict(refs[0], set_name="Promotion card", set_id="569901")]
    assert link(promo, blueprints, singles, packaging)[1]["English"]["not_linked"] == {"set_not_tied": 1}
    doubled = {"3332": "op01", "9999": "OP-01"}
    assert link(refs[:1], blueprints, singles, packaging, doubled)[1]["English"]["not_linked"] == {"set_not_tied": 1}


def test_cardmarket_name_number_and_category_must_agree():
    refs, blueprints, singles, packaging = world()
    for wrong, reason in ((single(690957, EN_EXP, "Shanks (OP01-121)"), "cardmarket_name_or_number_differs"),
                          (single(690957, EN_EXP, "Buggy (OP01-120)"), "cardmarket_name_or_number_differs"),
                          (single(690957, EN_EXP, "Shanks"), "cardmarket_name_or_number_differs"),
                          (single(690957, EN_EXP, category=(1622, "One Piece Booster")), "product_not_in_cardmarket_file")):
        links, report = link(refs[:1], blueprints, {**singles, "690957": wrong}, packaging)
        assert links == {} and report["English"]["not_linked"] == {reason: 1}


def test_library_name_must_agree_and_html_entities_are_read():
    refs, blueprints, singles, packaging = world()
    wrong = [dict(refs[0], name="Buggy")]
    assert link(wrong, blueprints, singles, packaging)[1]["English"]["not_linked"] == {"name_differs": 1}
    amp = [ref("OP01-120", "Zoro &amp; Sanji")]
    blueprints = [bp("OP01-120", [690957], version="", name="Zoro & Sanji")]
    singles["690957"] = single(690957, EN_EXP, "Zoro & Sanji (OP01-120)")
    assert pid(link(amp, blueprints, singles, packaging)[0], "OP01-120") == 690957


def test_japanese_name_is_checked_through_the_english_row_of_the_same_number():
    refs, blueprints, singles, packaging = world()
    refs[0]["name"] = "Buggy"  # the library's English row disagrees with CardTrader and Cardmarket
    links, report = link([refs[0], refs[2]], blueprints, singles, packaging)
    assert links == {} and report["Japanese"]["not_linked"] == {"name_differs": 1}
    # No English row for the number at all: the printed number identifies the Japanese printing.
    assert pid(link([refs[2]], blueprints, singles, packaging)[0], "OP01-120", "Japanese") == 768386


def test_product_claimed_by_two_rows_prices_neither():
    refs, blueprints, singles, packaging = world()
    twice = [refs[0], dict(refs[0], provider="Bandai Official")]
    links, report = link(twice, blueprints, singles, packaging)
    assert links == {} and report["English"]["not_linked"] == {"cardmarket_product_shared": 2}


def test_id_missing_from_cardmarket_file_fails_closed():
    refs, blueprints, singles, packaging = world()
    blueprints[0] = bp("OP01-120", [690957, 768386, 111], version="Secret Rare")
    assert link(refs[:1], blueprints, singles, packaging)[1]["English"]["not_linked"] == {
        "product_not_in_cardmarket_file": 1}


def test_two_english_products_on_one_printing_is_not_a_link():
    refs, blueprints, singles, packaging = world()
    blueprints[0] = bp("OP01-120", [690957, 690958], version="Secret Rare")
    assert link(refs[:1], blueprints, singles, packaging)[1]["English"]["not_linked"] == {
        "no_single_product_in_language": 1}


def test_expansion_sold_in_both_regions_is_never_japanese():
    refs, blueprints, singles, packaging = world()
    packs = [(MIXED_EXP, "Story Booster"), (MIXED_EXP, "Story Booster (Asia Region Legal)")]
    singles = {"1": single(1, MIXED_EXP)}
    packaging = files(packs=packs)[1]
    assert x.expansion_regions(OP, packaging) == {MIXED_EXP: "English"}
    blueprints = [bp("OP01-120", [1], version="")]
    links, report = link([refs[0], refs[2]], blueprints, singles, packaging)
    assert set(links) == {("Punk Records", "English", "OP01-120")}
    assert report["Japanese"]["not_linked"] == {"no_single_product_in_language": 1}


def test_expansion_without_booster_or_deck_products_has_no_language():
    refs, blueprints, singles, _ = world()
    assert link(refs[:1], blueprints, singles, {})[1]["English"]["not_linked"] == {
        "no_single_product_in_language": 1}


# ------------------------------------------------------------------ Cardmarket's Japanese twin
def twin_world(extra=()):
    refs = [ref("OP01-005", "Uta", "Rare"), ref("OP01-005", "ウタ", "Rare", language="Japanese")]
    blueprints = [bp("OP01-005", [500], rarity="Rare", name="Uta")]
    singles, packaging = files(single(500, EN_EXP, "Uta (OP01-005)"), single(600, JP_EXP, "Uta (OP01-005)"), *extra)
    return refs, blueprints, singles, packaging


def test_japanese_base_through_the_japanese_twin_expansion():
    links, _ = link(*twin_world())
    found = links[("Punk Records", "Japanese", "OP01-005")]
    assert found["product"]["idProduct"] == 600 and found["route"] == "CARDMARKET_REGIONAL_TWIN_UNIQUE_NUMBER"
    assert links[("Punk Records", "English", "OP01-005")]["route"] == "CARDTRADER_CARDMARKET_ID"


def test_twin_needs_one_product_with_the_number():
    refs, blueprints, singles, packaging = twin_world([single(601, JP_EXP, "Uta (OP01-005)")])
    assert pid(link(refs, blueprints, singles, packaging)[0], "OP01-005", "Japanese") is None
    refs, blueprints, singles, packaging = twin_world()
    singles["600"] = single(600, JP_EXP, "Nami (OP01-005)")
    assert pid(link(refs, blueprints, singles, packaging)[0], "OP01-005", "Japanese") is None


def test_twin_is_not_used_when_the_number_has_another_printing():
    refs, blueprints, singles, packaging = twin_world()
    with_parallel = refs + [ref("OP01-005_p1", "ウタ", "Rare", language="Japanese")]
    assert pid(link(with_parallel, blueprints, singles, packaging)[0], "OP01-005", "Japanese") is None
    blueprints.append(bp("OP01-005a", [], rarity="Alternate Art", version="Alternate Art", name="Uta"))
    assert pid(link(refs, blueprints, singles, packaging)[0], "OP01-005", "Japanese") is None


def test_twin_needs_identical_product_names_and_one_partner():
    _, packaging = files(packs=[(EN_EXP, "Starter Deck: Smoker"), (JP_EXP, "Starter Deck: Purple Smoker (Non-English)")])
    assert x.regional_twins(OP, packaging, x.expansion_regions(OP, packaging)) == {}
    _, packaging = files(packs=[(EN_EXP, "Romance Dawn Booster"), (JP_EXP, "Romance Dawn Booster (Non-English)"),
                                (7000, "Romance Dawn Booster (Japanese)")])
    assert x.regional_twins(OP, packaging, x.expansion_regions(OP, packaging)) == {}
    _, packaging = files()
    assert x.regional_twins(OP, packaging, x.expansion_regions(OP, packaging)) == {EN_EXP: JP_EXP}


# ------------------------------------------------------------------ Fusion World
def fusion_world():
    def fref(printing, language, name, set_id):
        number = printing.split("_")[0]
        return {"provider": "Bandai Official", "system_code": FW, "language": language,
                "provider_id": f"{set_id}:{printing}", "set_id": set_id, "name": name, "card_number": number,
                "rarity": None, "set_name": "BOOSTER PACK -AWAKENED PULSE- [FB01]" if language == "English"
                else "ブースターパック 覚醒の鼓動[FB01]"}
    refs = [fref("FB01-001", "English", "Son Goku", "583001"), fref("FB01-001_p1", "English", "Son Goku", "583001"),
            fref("FB01-001", "Japanese", "孫悟空", "584001")]
    blueprints = [[3602, "Son Goku", "FB01-001", "Leader", "", [756834, 768550], ["en", "fr", "jp"]],
                  [3602, "Son Goku", "FB01-001a", "Alternate Art", "Alternate Art", [756835, 768551], ["en", "jp"]]]
    category = (1049, "Dragon Ball Super Singles")
    name = "Son Goku // Son Goku (FB01-001) [Fusion World]"
    singles = {str(p): single(p, e, name, category) for p, e in
               ((756834, 5552), (756835, 5552), (768550, 5731), (768551, 5731))}
    packaging = {"1": {"idProduct": 1, "name": "Awakened Pulse Booster [Fusion World]", "idExpansion": 5552,
                       "categoryName": "Dragon Ball Super Boosters"},
                 "2": {"idProduct": 2, "name": "Awakened Pulse Booster [Fusion World] (Non-English)",
                       "idExpansion": 5731, "categoryName": "Dragon Ball Super Boosters"}}
    return refs, blueprints, singles, packaging


def test_fusion_world_links_by_number_and_name_without_a_library_rarity():
    refs, blueprints, singles, packaging = fusion_world()
    links, _ = link(refs, blueprints, singles, packaging, {"3602": "fb01", "2647": "bt1"}, system=FW)
    assert {k[2]: v["product"]["idProduct"] for k, v in links.items() if k[1] == "English"} == {
        "583001:FB01-001": 756834, "583001:FB01-001_p1": 756835}
    assert links[("Bandai Official", "Japanese", "584001:FB01-001")]["product"]["idProduct"] == 768550


def test_fusion_quotes_two_finishes_for_a_base_and_foil_only_for_a_parallel():
    refs, blueprints, singles, packaging = fusion_world()
    links, _ = link(refs, blueprints, singles, packaging, {"3602": "fb01"}, system=FW)
    price = {"idProduct": 756834, "idCategory": 1049, "trend": 0.5, "trend-foil": 2}
    base = x.quotes_for(refs[0], links[("Bandai Official", "English", "583001:FB01-001")], price, NOW, FX)
    assert [(q["finish"], q["source_field"], q["price_gbp_minor"]) for q in base] == [
        ("Normal", "trend", 43), ("Holofoil", "trend-foil", 170)]
    price = {"idProduct": 756835, "idCategory": 1049, "trend": 0.02, "trend-foil": 30}
    other = x.quotes_for(refs[1], links[("Bandai Official", "English", "583001:FB01-001_p1")], price, NOW, FX)
    assert [(q["finish"], q["price_gbp_minor"]) for q in other] == [("Holofoil", 2550)]


# ------------------------------------------------------------------ quotes
def test_quote_shape_and_language():
    refs, blueprints, singles, packaging = world()
    links, _ = link(refs, blueprints, singles, packaging)
    price = {"idProduct": 768387, "idCategory": 1621, "trend": 100, "avg30": 5}
    [quote] = x.quotes_for(refs[3], links[("Punk Records", "Japanese", "OP01-120_p1")], price, NOW, FX)
    assert quote["product_id"] == "768387" and quote["expansion_id"] == JP_EXP
    assert quote["price_gbp_minor"] == 8500 and quote["original_minor"] == 10000
    assert quote["reference_language"] == "Japanese" and quote["source"] == "CARDMARKET_BULK_SINGLES"
    assert quote["finish"] == "Non-English regional printing guide"
    assert quote["match_basis"] == quote["exact_printing_basis"] == x.BASIS
    assert quote["physical_valuation_eligible"] is False and quote["source_field"] == "trend"
    assert quote["reference_printing_id"] == "OP01-120_p1" and quote["exact_printing_kind"] == "other"
    [english] = x.quotes_for(refs[0], links[("Punk Records", "English", "OP01-120")],
                             {"idProduct": 690957, "idCategory": 1621, "trend": 1}, NOW, FX)
    assert english["finish"] == "Printing guide" and english["reference_language"] == "English"


@pytest.mark.parametrize("price", [
    None, {}, {"idProduct": 690957, "idCategory": 1621, "trend": 0, "avg30": 9},   # no 30-day fallback
    {"idProduct": 690957, "idCategory": 1621, "trend": None}, {"idProduct": 690957, "idCategory": 1621, "trend": True},
    {"idProduct": 690957, "idCategory": 1621, "trend": "abc"}, {"idProduct": 690957, "idCategory": 1621, "trend": -1},
    {"idProduct": 690957, "idCategory": 1621, "trend": float("nan")},
    {"idProduct": 690957, "idCategory": 1621, "trend": 0.001},                     # rounds to nothing
    {"idProduct": 1, "idCategory": 1621, "trend": 5},                              # another product's row
    {"idProduct": 690957, "idCategory": 1049, "trend": 5},                         # another game's row
])
def test_invalid_or_missing_trend_gives_no_quote(price):
    refs, blueprints, singles, packaging = world()
    links, _ = link(refs, blueprints, singles, packaging)
    assert x.quotes_for(refs[0], links[("Punk Records", "English", "OP01-120")], price, NOW, FX) == []


def test_reconcile_outcomes():
    refs, blueprints, singles, packaging = world()
    links, _ = link(refs, blueprints, singles, packaging)
    found = links[("Punk Records", "English", "OP01-120")]
    price = {"idProduct": 690957, "idCategory": 1621, "trend": 2}
    legacy = {"product_id": "690957", "match_basis": "OLD", "physical_valuation_eligible": False, "source_field": "trend"}
    assert x.reconcile(refs[0], [legacy], None, None, NOW, FX) == ([legacy], "legacy")
    added, outcome = x.reconcile(refs[0], [], found, price, NOW, FX)
    assert outcome == "added" and added[0]["match_basis"] == x.BASIS
    assert x.reconcile(refs[0], [], found, None, NOW, FX) == ([], "no_trend")
    confirmed, outcome = x.reconcile(refs[0], [legacy], found, price, NOW, FX)
    assert outcome == "confirmed" and confirmed[0]["match_basis"] == "OLD"
    assert confirmed[0]["exact_printing_basis"] == x.BASIS and "exact_printing_basis" not in legacy
    # A second run over its own output changes nothing more.
    assert x.reconcile(refs[0], confirmed, found, price, NOW, FX) == (confirmed, "confirmed")
    assert x.reconcile(refs[0], [dict(legacy, product_id="5")], found, price, NOW, FX) == ([], "disagree")


def test_withhold_shared_clears_only_rows_added_here():
    def row(language, printing, quotes, set_id="569101"):
        return ("Punk Records", OP, language, printing, quotes, 1, 1, NOW, NOW, NOW, "n", set_id, "c", "s")
    old = {"product_id": "7", "match_basis": "OLD", "source_field": "trend"}
    new = {"product_id": "7", "match_basis": x.BASIS, "source_field": "trend"}
    alone = {"product_id": "8", "match_basis": x.BASIS, "source_field": "trend"}
    values = [row("English", "OP01-001", [old]), row("English", "OP01-001_p1", [new]),
              row("English", "OP01-002", [alone])]
    assert x.withhold_shared(values, NOW) == 1
    assert values[0][4] == [old] and values[1][4] == [] and values[1][5] is None and values[2][4] == [alone]
    assert values[1][9] == NOW + timedelta(days=1) and values[1][10:] == ("n", "569101", "c", "s")
    # The same printing in two languages on one product is one printing.
    values = [row("English", "583001:FB01-001", [new], "583001"), row("Japanese", "584001:FB01-001", [old], "584001")]
    assert x.withhold_shared(values, NOW) == 0


# ------------------------------------------------------------------ invalid provider data
def test_reduce_blueprints_drops_invalid_rows_and_ids():
    def raw(**changes):
        row = {"expansion_id": 3332, "name": "Shanks", "version": "Secret Rare", "card_market_ids": [1, 2],
               "fixed_properties": {"collector_number": "OP01-120", "onepiece_rarity": "Secret Rare"},
               "editable_properties": [{"name": "onepiece_language", "possible_values": ["en", "jp"]},
                                       {"name": "condition", "possible_values": ["Near Mint"]}]}
        row.update(changes)
        return row
    assert x.reduce_blueprints(OP, [raw()]) == [[3332, "Shanks", "OP01-120", "Secret Rare", "Secret Rare", [1, 2], ["en", "jp"]]]
    for ids in (["1"], [True], [0], [-4], [1, None], "1", None, {"a": 1}):
        assert x.reduce_blueprints(OP, [raw(card_market_ids=ids)])[0][5] == []
    bad = [None, "x", raw(expansion_id="3332"), raw(expansion_id=True), raw(name=None),
           raw(fixed_properties=None), raw(fixed_properties={"collector_number": "P-001"}),
           raw(fixed_properties={"collector_number": "OP01-120abcd"})]
    assert x.reduce_blueprints(OP, bad) == []
    assert x.reduce_blueprints(OP, [raw(editable_properties="x")])[0][6] == []
    assert x.reduce_blueprints(OP, [raw(editable_properties=[{"name": "onepiece_language", "possible_values": None}])])[0][6] == []


def test_printing_without_ids_or_languages_is_not_linked():
    refs, blueprints, singles, packaging = world()
    blueprints[0] = bp("OP01-120", [], version="Secret Rare")
    assert link(refs[:1], blueprints, singles, packaging)[1]["English"]["not_linked"] == {"no_cardmarket_id": 1}
    blueprints[0] = bp("OP01-120", [690957], version="Secret Rare", languages=[])
    assert link(refs[:1], blueprints, singles, packaging)[1]["English"]["not_linked"] == {"language_not_offered": 1}


def test_other_languages_and_systems_are_ignored():
    refs, blueprints, singles, packaging = world()
    others = [dict(refs[0], language="Chinese"), dict(refs[0], language="Unknown"), dict(refs[0], system_code=FW)]
    assert link(others, blueprints, singles, packaging) == ({}, {})


# ------------------------------------------------------------------ stored export, provider failure
class Storage:
    def __init__(self, payload=None, fail_write=False, fail_read=False):
        self.payload, self.fail_write, self.fail_read, self.writes = payload, fail_write, fail_read, 0

    def read_job_state(self, name):
        assert name == "exact-printings-one-piece-card-game"
        if self.fail_read:
            raise RuntimeError("storage down")
        return self.payload

    def put_job_state(self, name, payload):
        if self.fail_write:
            raise RuntimeError("storage down")
        self.payload, self.writes = payload, self.writes + 1


class Client:
    def __init__(self, fail_at=None, expansions=None):
        self.fail_at, self.calls = fail_at, []
        self.expansions = expansions if expansions is not None else [
            {"id": 3332, "game_id": 15, "code": "op01"}, {"id": 3847, "game_id": 15, "code": "prb01"},
            {"id": 3324, "game_id": 15, "code": "promo"}, {"id": 2647, "game_id": 9, "code": "bt1"}]

    async def list_expansions(self):
        self.calls.append("expansions")
        if self.fail_at == "expansions":
            raise RuntimeError("CardTrader down")
        return self.expansions

    async def list_blueprints(self, *, expansion_id):
        self.calls.append(expansion_id)
        if self.fail_at == expansion_id:
            raise RuntimeError("CardTrader down")
        return [{"expansion_id": expansion_id, "name": "Shanks", "version": None, "card_market_ids": [690957, 768386],
                 "fixed_properties": {"collector_number": "OP01-120", "onepiece_rarity": "Secret Rare"},
                 "editable_properties": [{"name": "onepiece_language", "possible_values": ALL}]},
                {"expansion_id": 1, "name": "Other", "version": None, "card_market_ids": [5],
                 "fixed_properties": {"collector_number": "OP01-001", "onepiece_rarity": "Leader"}}]


async def nosleep(_):
    return None


def stored(age, **changes):
    state = {"schema": x.SCHEMA, "fetched_at": (NOW - age).isoformat(), "expansions": {"3332": "op01"},
             "blueprints": [bp("OP01-120", [690957, 768386])]}
    state.update(changes)
    return gzip.compress(json.dumps(state).encode())


def run(coroutine):
    return asyncio.run(coroutine)


def test_fetch_reads_only_release_expansions_of_the_game_and_keeps_their_own_rows():
    client, storage = Client(), Storage()
    printings, status = run(x.printings_for(OP, storage=storage, client=client, now=NOW, sleep=nosleep))
    assert status == "FETCHED" and client.calls == ["expansions", 3332, 3847]
    assert [row[0] for row in printings["blueprints"]] == [3332, 3847]
    assert printings["expansions"] == {"3332": "op01", "3847": "prb01", "3324": "promo"}
    assert storage.writes == 1
    again = Client()
    assert run(x.printings_for(OP, storage=storage, client=again, now=NOW + timedelta(days=6), sleep=nosleep))[1] == "STORED"
    assert again.calls == []
    assert run(x.printings_for(OP, storage=storage, client=again, now=NOW + timedelta(days=8), sleep=nosleep))[1] == "FETCHED"


def test_failed_refresh_keeps_the_stored_list_for_thirty_days_only():
    for fail_at in ("expansions", 3847):  # whole failure, and one expansion of several
        client, storage = Client(fail_at=fail_at), Storage(stored(timedelta(days=10)))
        printings, status = run(x.printings_for(OP, storage=storage, client=client, now=NOW, sleep=nosleep))
        assert status == "STORED_STALE" and printings["expansions"] == {"3332": "op01"} and storage.writes == 0
    client, storage = Client(fail_at="expansions"), Storage(stored(timedelta(days=31)))
    assert run(x.printings_for(OP, storage=storage, client=client, now=NOW, sleep=nosleep)) == (None, "UNAVAILABLE")
    assert run(x.printings_for(OP, storage=Storage(stored(timedelta(days=10))), client=None, now=NOW)) [1] == "STORED_STALE"
    assert run(x.printings_for(OP, storage=None, client=None, now=NOW)) == (None, "UNAVAILABLE")


@pytest.mark.parametrize("payload", [b"not gzip", gzip.compress(b"not json"), gzip.compress(b"[]"),
                                     stored(timedelta(days=1), schema=99), stored(timedelta(days=1), blueprints=[]),
                                     stored(timedelta(days=1), expansions=[]), stored(timedelta(days=-2)),
                                     stored(timedelta(days=1), fetched_at="2026-12-18T00:00:00")])
def test_damaged_stored_list_is_not_used(payload):
    assert run(x.printings_for(OP, storage=Storage(payload), client=None, now=NOW)) == (None, "UNAVAILABLE")
    assert run(x.printings_for(OP, storage=Storage(payload), client=Client(), now=NOW, sleep=nosleep))[1] == "FETCHED"


def test_storage_failures_do_not_stop_a_fresh_read():
    client = Client()
    printings, status = run(x.printings_for(OP, storage=Storage(fail_read=True, fail_write=True), client=client,
                                            now=NOW, sleep=nosleep))
    assert status == "FETCHED" and printings["blueprints"]


def test_unexpected_expansion_lists_fail():
    for expansions in ([], [{"id": 1, "game_id": 9, "code": "bt1"}], [{"id": 3324, "game_id": 15, "code": "promo"}]):
        assert run(x.printings_for(OP, storage=None, client=Client(expansions=expansions), now=NOW, sleep=nosleep)) == (
            None, "UNAVAILABLE")


def test_links_for_switch_off_asks_nothing(monkeypatch):
    monkeypatch.delenv(x.SETTING, raising=False)
    client = Client()
    refs, _, singles, packaging = world()
    assert run(x.links_for(OP, refs, singles, packaging, client=client, storage=Storage())) == ({}, {"status": "DISABLED"})
    assert client.calls == []


def test_links_for_switch_on_links_and_never_raises(monkeypatch):
    monkeypatch.setenv(x.SETTING, "true")
    refs, _, singles, packaging = world()
    links, report = run(x.links_for(OP, refs, singles, packaging, client=Client(), storage=Storage(), now=NOW, sleep=nosleep))
    assert report["status"] == "FETCHED" and pid(links, "OP01-120", "Japanese") == 768386
    assert run(x.links_for(OP, refs, singles, packaging, client=Client(fail_at="expansions"), storage=Storage(),
                           now=NOW, sleep=nosleep)) == ({}, {"status": "UNAVAILABLE"})
    assert run(x.links_for(OP, refs, singles, packaging, client=None, storage=Storage(), now=NOW)) == (
        {}, {"status": "UNAVAILABLE"})
    # Damaged Cardmarket data inside the matcher is a failure of this addition only.
    links, report = run(x.links_for(OP, refs, {"1": None}, packaging, client=Client(), storage=Storage(), now=NOW, sleep=nosleep))
    assert links == {} and report == {"status": "FAILED", "reason": "AttributeError"}


# ------------------------------------------------------------------ the one market price
def exact_quote(**changes):
    quote = {"source": "CARDMARKET_BULK_SINGLES", "match_basis": x.BASIS, "exact_printing_basis": x.BASIS,
             "source_field": "trend", "finish": "Printing guide", "price_gbp_minor": 8500,
             "physical_valuation_eligible": False, "reference_printing_id": "OP01-120_p1",
             "reference_language": "English"}
    quote.update(changes)
    return quote


def test_price_rule_ignores_exact_quotes_until_its_own_switch_is_on(monkeypatch):
    monkeypatch.delenv(mp.EXACT_PRINTING_SETTING, raising=False)
    assert mp.EXACT_PRINTING_BASIS == x.BASIS
    assert not mp.quote_usable(exact_quote())
    assert mp.cardmarket_quote([exact_quote()], finish="Foil", language="English", checked=NOW, now=NOW) is None
    monkeypatch.setenv(mp.EXACT_PRINTING_SETTING, "true")
    assert mp.quote_usable(exact_quote())
    assert mp.cardmarket_quote([exact_quote()], finish="Foil", language="English", checked=NOW, now=NOW) == 8500
    assert mp.cardmarket_verified([exact_quote()], "OP01-120_p1")


def test_price_rule_keeps_its_other_limits_with_the_switch_on(monkeypatch):
    monkeypatch.setenv(mp.EXACT_PRINTING_SETTING, "true")
    assert not mp.quote_usable(exact_quote(source_field="avg30", guide_window_days=30))
    assert not mp.quote_usable(exact_quote(exact_printing_basis="SOMETHING_ELSE", match_basis="SOMETHING_ELSE"))
    assert not mp.quote_usable(exact_quote(reference_printing_id=""))
    # An older parallel quote the exact rule did not confirm stays reference only.
    older = exact_quote(match_basis="CARDTRADER_ONE_PIECE_BLUEPRINT_ENGLISH_CARDMARKET_ID")
    del older["exact_printing_basis"]
    assert not mp.quote_usable(older) and not mp.cardmarket_verified([older], "OP01-120_p1")
    # Language and age still apply.
    japanese = exact_quote(reference_language="Japanese", finish="Non-English regional printing guide")
    assert mp.cardmarket_quote([japanese], finish="Normal", language="English", checked=NOW, now=NOW) is None
    assert mp.cardmarket_quote([japanese], finish="Normal", language="Japanese", checked=NOW, now=NOW) == 8500
    assert mp.cardmarket_quote([japanese], finish="Normal", language="Japanese",
                               checked=NOW - timedelta(days=8), now=NOW) is None
    assert mp.cardmarket_quote([japanese], finish="Unknown", language="Japanese", checked=NOW, now=NOW) is None
    two = [exact_quote(), exact_quote(price_gbp_minor=9000)]
    assert mp.cardmarket_quote(two, finish="Foil", language="English", checked=NOW, now=NOW) is None


def test_confirmed_older_quote_counts_with_the_switch_on(monkeypatch):
    older = {"source": "CARDMARKET_BULK_SINGLES", "match_basis": "OFFICIAL_JP_EN_BASE_ID_AND_UNIQUE_NONENGLISH_MARKET_PRODUCT",
             "source_field": "trend", "finish": "Non-English regional printing guide", "price_gbp_minor": 120,
             "physical_valuation_eligible": False, "reference_printing_id": "OP01-005", "reference_language": "Japanese",
             "product_id": "600"}
    refs, blueprints, singles, packaging = twin_world()
    found = link(refs, blueprints, singles, packaging)[0][("Punk Records", "Japanese", "OP01-005")]
    [confirmed], outcome = x.reconcile(refs[1], [older], found, None, NOW, FX)
    assert outcome == "confirmed"
    monkeypatch.delenv(mp.EXACT_PRINTING_SETTING, raising=False)
    assert not mp.quote_usable(confirmed)
    monkeypatch.setenv(mp.EXACT_PRINTING_SETTING, "true")
    assert not mp.quote_usable(older) and mp.quote_usable(confirmed)


def test_switches_default_off(monkeypatch):
    monkeypatch.delenv(x.SETTING, raising=False)
    monkeypatch.delenv(mp.EXACT_PRINTING_SETTING, raising=False)
    assert not x.enabled() and not mp.exact_printing_enabled()
    for value in ("0", "false", "off", "", "maybe"):
        monkeypatch.setenv(x.SETTING, value)
        monkeypatch.setenv(mp.EXACT_PRINTING_SETTING, value)
        assert not x.enabled() and not mp.exact_printing_enabled()


# ------------------------------------------------------------------ inside the two price refreshes
from contextlib import asynccontextmanager  # noqa: E402
from copy import deepcopy  # noqa: E402
from uuid import uuid4  # noqa: E402

from app import dragon_ball_market, one_piece_market  # noqa: E402
from app.fx import FxQuote  # noqa: E402


class RefreshFx:
    async def quote(self, **kwargs):
        now = datetime.now(timezone.utc)
        return FxQuote("EUR", "GBP", Decimal(".85"), now, now, "ECB_EURO_REFERENCE_RATES")


def harness(monkeypatch, module, refs, singles, packaging, prices, links_for):
    writes, queries = [], []

    class Connection:
        async def fetch(self, sql, *args):
            queries.append(sql)
            return deepcopy(refs)

        async def executemany(self, sql, values):
            assert "reference_market_prices" in sql and "inventory" not in sql
            writes.extend(values)

    @asynccontextmanager
    async def connection(*args):
        yield Connection()

    async def download(client, path, **kwargs):
        now = datetime.now(timezone.utc)
        return (packaging if "nonsingles" in path else singles if "singles" in path else prices), now

    monkeypatch.setattr(module, "download", download)
    monkeypatch.setattr(module, "user_connection", connection)
    monkeypatch.setattr(x, "links_for", links_for)
    return writes, queries


def one_piece_refresh_world():
    refs, blueprints, singles, packaging = world()
    for row in refs:
        row["evidence"] = {}
    prices = {str(p): {"idProduct": p, "idCategory": 1621, "trend": t} for p, t in
              ((690957, 10), (690958, 100), (768386, 8), (768387, 80))}
    return refs, blueprints, singles, packaging, prices


@pytest.mark.asyncio
async def test_one_piece_refresh_adds_exact_printings_only_with_the_switch(monkeypatch):
    refs, blueprints, singles, packaging, prices = one_piece_refresh_world()
    real = x.links_for

    async def links_for(system, references, s, p, *, client):
        return await real(system, references, s, p, client=Client(), storage=Storage(stored(
            timedelta(hours=1), blueprints=blueprints)), now=NOW, sleep=nosleep)  # the stored copy's own clock

    writes, _ = harness(monkeypatch, one_piece_market, refs, singles, packaging, prices, links_for)
    monkeypatch.delenv(x.SETTING, raising=False)
    report = await one_piece_market.refresh_one_piece_prices(object(), uuid4(), RefreshFx())
    # Switch off: the older adapters alone, which cannot tell a base from its parallel here.
    assert "exact_printings" not in report and report["provider_failures"] == 1 and not writes

    monkeypatch.setenv(x.SETTING, "true")
    report = await one_piece_market.refresh_one_piece_prices(object(), uuid4(), RefreshFx())
    assert report["provider_failures"] == 0 and report["priced"] == 4
    assert report["exact_printings"]["status"] == "STORED"
    assert report["exact_printings"]["outcomes"] == {"added": 4, "withheld_shared_product": 0}
    by_row = {(row[2], row[3]): row for row in writes}
    assert {key: row[4][0]["product_id"] for key, row in by_row.items()} == {
        ("English", "OP01-120"): "690957", ("English", "OP01-120_p1"): "690958",
        ("Japanese", "OP01-120"): "768386", ("Japanese", "OP01-120_p1"): "768387"}
    japanese = by_row[("Japanese", "OP01-120_p1")]
    assert japanese[5] == 6800 and japanese[4][0]["reference_language"] == "Japanese"
    assert all(row[4][0]["physical_valuation_eligible"] is False for row in writes)

    # Retry: the same rows again, nothing different.
    first = [(row[2], row[3], row[4][0]["product_id"], row[5]) for row in writes]
    writes.clear()
    await one_piece_market.refresh_one_piece_prices(object(), uuid4(), RefreshFx())
    assert [(row[2], row[3], row[4][0]["product_id"], row[5]) for row in writes] == first


@pytest.mark.asyncio
async def test_one_piece_refresh_survives_cardtrader_failure_and_partial_prices(monkeypatch):
    refs, blueprints, singles, packaging, prices = one_piece_refresh_world()
    refs = refs + [ref("OP01-005", "Uta", "Rare")]
    refs[-1]["evidence"] = {}
    singles["500"] = single(500, EN_EXP, "Uta (OP01-005)")
    packaging["77"] = {"idProduct": 77, "name": "Common Set - Romance Dawn (OP01)", "idExpansion": EN_EXP,
                       "categoryName": "One Piece Lots"}
    prices["500"] = {"idProduct": 500, "idCategory": 1621, "trend": 2}
    del prices["768387"]  # one exact printing has no guide row today

    async def unavailable(system, references, s, p, *, client):
        return {}, {"status": "UNAVAILABLE"}

    monkeypatch.setenv(x.SETTING, "true")
    writes, _ = harness(monkeypatch, one_piece_market, refs, singles, packaging, prices, unavailable)
    report = await one_piece_market.refresh_one_piece_prices(object(), uuid4(), RefreshFx())
    # CardTrader down: the older adapter's own match is written exactly as before.
    assert report["provider_failures"] == 0 and report["exact_printings"] == {"status": "UNAVAILABLE"}
    assert {row[3]: bool(row[4]) for row in writes if row[2] == "English"} == {
        "OP01-120": False, "OP01-120_p1": False, "OP01-005": True}

    real = x.exact_links

    async def linked(system, references, s, p, *, client):
        links, by_language = real(system, references, blueprints + [bp("OP01-005", [500], rarity="Rare", name="Uta")],
                                  EXPANSIONS, s, p)
        return links, {"status": "STORED", "by_language": by_language}

    writes, _ = harness(monkeypatch, one_piece_market, refs, singles, packaging, prices, linked)
    report = await one_piece_market.refresh_one_piece_prices(object(), uuid4(), RefreshFx())
    assert report["exact_printings"]["outcomes"] == {
        "added": 3, "confirmed": 1, "no_trend": 1, "withheld_shared_product": 0}
    by_row = {(row[2], row[3]): row for row in writes}
    assert by_row[("Japanese", "OP01-120_p1")][4] == [] and by_row[("Japanese", "OP01-120_p1")][5] is None
    confirmed = by_row[("English", "OP01-005")][4][0]
    assert confirmed["match_basis"] == "UNIQUE_RELEASE_NAME_NUMBER_IN_BOTH_CHECKLISTS"
    assert confirmed["exact_printing_basis"] == x.BASIS


@pytest.mark.asyncio
async def test_one_piece_refresh_prices_nothing_when_the_two_rules_disagree(monkeypatch):
    refs = [ref("OP01-005", "Uta", "Rare")]
    refs[0]["evidence"] = {}
    singles, packaging = files(single(500, EN_EXP, "Uta (OP01-005)"), single(501, 5262, "Uta (OP01-005)"))
    packaging["77"] = {"idProduct": 77, "name": "Common Set - Romance Dawn (OP01)", "idExpansion": EN_EXP,
                       "categoryName": "One Piece Lots"}
    prices = {"500": {"idProduct": 500, "idCategory": 1621, "trend": 2},
              "501": {"idProduct": 501, "idCategory": 1621, "trend": 900}}

    async def other_product(system, references, s, p, *, client):
        return {("Punk Records", "English", "OP01-005"): {
            "product": singles["501"], "kind": "base", "route": "CARDTRADER_CARDMARKET_ID",
            "cardtrader_expansion_id": 3332, "cardmarket_region": "English"}}, {"status": "STORED"}

    monkeypatch.setenv(x.SETTING, "true")
    writes, _ = harness(monkeypatch, one_piece_market, refs, singles, packaging, prices, other_product)
    report = await one_piece_market.refresh_one_piece_prices(object(), uuid4(), RefreshFx())
    assert report["exact_printings"]["outcomes"] == {"disagree": 1, "withheld_shared_product": 0}
    assert len(writes) == 1 and writes[0][4] == [] and writes[0][5] is None


@pytest.mark.asyncio
async def test_fusion_refresh_reads_every_japanese_set_and_adds_exact_printings_with_the_switch(monkeypatch):
    refs, blueprints, singles, packaging = fusion_world()
    for row in refs:
        row.update(evidence={}, existing_match_basis=None)
    prices = {str(p): {"idProduct": p, "idCategory": 1049, "trend": 1, "trend-foil": 4} for p in singles}
    real = x.exact_links

    async def linked(system, references, s, p, *, client):
        if not x.enabled():
            return {}, {"status": "DISABLED"}
        links, by_language = real(system, references, blueprints, {"3602": "fb01"}, s, p)
        return links, {"status": "STORED", "by_language": by_language}

    writes, queries = harness(monkeypatch, dragon_ball_market, refs, singles, packaging, prices, linked)
    monkeypatch.delenv(x.SETTING, raising=False)
    report = await dragon_ball_market.refresh_dragon_ball_prices(object(), uuid4(), RefreshFx())
    assert "exact_printings" not in report and "between '584001' and '584011'" in queries[-1]
    assert not any(q.get("match_basis") == x.BASIS for row in writes for q in row[4])

    writes.clear()
    monkeypatch.setenv(x.SETTING, "true")
    report = await dragon_ball_market.refresh_dragon_ball_prices(object(), uuid4(), RefreshFx())
    assert report["provider_failures"] == 0 and "between '584001' and '584011'" not in queries[-1]
    assert "language='Japanese'" in queries[-1] and "'Bandai Official'" in queries[-1]
    by_row = {(row[2], row[3]): row[4] for row in writes}
    parallel = by_row[("English", "583001:FB01-001_p1")]
    assert [(q["product_id"], q["finish"], q["match_basis"]) for q in parallel] == [("756835", "Holofoil", x.BASIS)]
    japanese = by_row[("Japanese", "584001:FB01-001")]
    assert {q["product_id"] for q in japanese} == {"768550"}
    assert all(q["reference_language"] == "Japanese" for q in japanese)
    assert report["exact_printings"]["outcomes"]["withheld_shared_product"] == 0
