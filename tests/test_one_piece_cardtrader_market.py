import pytest

from app import one_piece_cardtrader_market as bridge

ENGLISH, ASIAN = 6456, 6504
SET = "BOOSTER PACK -ADVENTURE ON KAMI’S ISLAND- [OP15-EB04]"


def ref(provider_id, name, rarity, provider="Bandai Official"):
    return {"provider": provider, "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
            "provider_id": provider_id, "card_number": provider_id.split("_")[0],
            "name": name, "rarity": rarity, "set_name": SET}


def bp(number, rarity, name, ids, version=None):
    return {"id": hash((number, rarity, version)) & 0xFFFF, "name": name, "version": version,
            "fixed_properties": {"collector_number": number, "onepiece_rarity": rarity},
            "card_market_ids": ids}


def single(pid, name, number, expansion):
    return {"idProduct": pid, "name": f"{name} ({number})", "idExpansion": expansion,
            "idCategory": 1621, "categoryName": "One Piece Single"}


SINGLES = {str(p["idProduct"]): p for p in [
    single(879917, "Gin", "OP15-007", ENGLISH), single(874993, "Gin", "OP15-007", ASIAN),
    single(879918, "Gin", "OP15-007", ENGLISH), single(874994, "Gin", "OP15-007", ASIAN),
    single(880049, "Enel", "OP15-118", ENGLISH), single(880050, "Enel", "OP15-118", ENGLISH),
    single(880051, "Enel", "OP15-118", ENGLISH),
    single(879506, "Smoker & Tashigi", "EB04-003", ENGLISH),
    single(879507, "Smoker & Tashigi", "EB04-003", ENGLISH),
]}


def test_base_and_single_alternate_art_take_their_own_english_products():
    refs = [ref("OP15-007", "Gin", "SR"), ref("OP15-007_p1", "Gin", "SR"),
            ref("OP15-007", "Gin", "SuperRare", "Punk Records"),
            ref("OP15-007_p1", "Gin", "SuperRare", "Punk Records")]
    prints = [bp("OP15-007", "Super Rare", "Gin", [879917, 874993]),
              bp("OP15-007a", "Alternate Art", "Gin", [879918, 874994], "Alternate Art")]
    linked = bridge.match_release(refs, prints, SINGLES, ENGLISH)
    assert {k: v["idProduct"] for k, v in linked.items()} == {"OP15-007": 879917, "OP15-007_p1": 879918}


def test_two_parallels_are_never_told_apart_but_the_base_is_linked():
    refs = [ref("OP15-118", "Enel", "SEC"), ref("OP15-118_p1", "Enel", "SEC"), ref("OP15-118_p2", "Enel", "SEC")]
    prints = [bp("OP15-118", "Secret Rare", "Enel", [880049, 875134], "Secret Rare "),
              bp("OP15-118a", "Alternate Art", "Enel", [880050, 875135], "Alternate Art"),
              bp("OP15-118", "Alternate Art", "Enel", [880051, 875136], "Manga Panel Alternate Art | Secret Rare ")]
    linked = bridge.match_release(refs, prints, SINGLES, ENGLISH)
    assert {k: v["idProduct"] for k, v in linked.items()} == {"OP15-118": 880049}


def test_special_parallel_with_a_different_rarity_is_not_linked():
    refs = [ref("EB04-003", "Smoker & Tashigi", "R"), ref("EB04-003_p1", "Smoker & Tashigi", "SP CARD")]
    prints = [bp("EB04-003", "Rare", "Smoker & Tashigi", [879506, 870541]),
              bp("EB04-003a", "Special Rare", "Smoker & Tashigi", [879507, 870545], "Special Rare")]
    linked = bridge.match_release(refs, prints, SINGLES, ENGLISH)
    assert {k: v["idProduct"] for k, v in linked.items()} == {"EB04-003": 879506}


@pytest.mark.parametrize("change", ["rarity", "name", "asian_only", "two_english", "two_bases", "unknown_suffix"])
def test_fail_closed(change):
    refs = [ref("OP15-007", "Gin", "SR"), ref("OP15-007_p1", "Gin", "SR")]
    base = bp("OP15-007", "Super Rare", "Gin", [879917, 874993])
    alt = bp("OP15-007a", "Alternate Art", "Gin", [879918, 874994], "Alternate Art")
    prints = [base, alt]
    if change == "rarity":
        base["fixed_properties"]["onepiece_rarity"] = "Rare"
    elif change == "name":
        refs = [ref("OP15-007", "Gina", "SR"), ref("OP15-007_p1", "Gina", "SR")]
    elif change == "asian_only":
        base["card_market_ids"] = [874993]
    elif change == "two_english":
        base["card_market_ids"] = [879917, 879918]
    elif change == "two_bases":
        prints.append(bp("OP15-007", "Super Rare", "Gin", [879917], "Pre-release"))
    elif change == "unknown_suffix":
        refs.append({**ref("OP15-007", "Gin", "SR"), "provider_id": "OP15-007_r1"})
    linked = bridge.match_release(refs, prints, SINGLES, ENGLISH)
    assert "OP15-007" not in linked and "OP15-007_p1" not in linked


def test_one_product_claimed_by_two_printings_is_dropped():
    refs = [ref("OP15-007", "Gin", "SR"), ref("OP15-007_p1", "Gin", "SR")]
    prints = [bp("OP15-007", "Super Rare", "Gin", [879917, 874993]),
              bp("OP15-007a", "Alternate Art", "Gin", [879917, 874994], "Alternate Art")]
    assert bridge.match_release(refs, prints, SINGLES, ENGLISH) == {}


class Client:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    async def list_games(self):
        self.calls.append("games")
        return [{"id": 9, "name": "One Piece"}]

    async def list_expansions(self):
        self.calls.append("expansions")
        return [{"id": 77, "game_id": 9, "code": "op15", "name": "OP-15"},
                {"id": 78, "game_id": 9, "code": "op15p", "name": "OP-15 Promos"}]

    async def list_blueprints(self, *, expansion_id):
        self.calls.append(("blueprints", expansion_id))
        if self.fail:
            from app.cardtrader_client import CardTraderApiError
            raise CardTraderApiError("down")
        return [bp("OP15-007", "Super Rare", "Gin", [879917, 874993]),
                bp("OP15-007a", "Alternate Art", "Gin", [879918, 874994], "Alternate Art")]


@pytest.mark.asyncio
async def test_cardtrader_matches_reads_only_unresolved_releases(monkeypatch):
    from app import one_piece_market
    monkeypatch.setattr(bridge, "_blueprint_cache", {})
    monkeypatch.setattr(one_piece_market, "expansion_index", lambda packaging: {("adventureonkamisisland", "OP15"): ENGLISH})
    refs = [ref("OP15-007", "Gin", "SR"), ref("OP15-007_p1", "Gin", "SR")]
    client = Client()
    result, report = await bridge.cardtrader_matches(client, refs, SINGLES, {}, {})
    assert {k: v["idProduct"] for k, v in result.items()} == {"OP15-007": 879917, "OP15-007_p1": 879918}
    assert report["status"] == "COMPLETE" and client.calls == ["games", "expansions", ("blueprints", 77)]
    # Cached for the next run; already-priced releases are not read at all.
    again = Client()
    await bridge.cardtrader_matches(again, refs, SINGLES, {}, {"OP15-007": SINGLES["879917"], "OP15-007_p1": SINGLES["879918"]})
    assert again.calls == ["games", "expansions"]


@pytest.mark.asyncio
async def test_provider_failure_links_nothing_new(monkeypatch):
    from app import one_piece_market
    monkeypatch.setattr(bridge, "_blueprint_cache", {})
    monkeypatch.setattr(one_piece_market, "expansion_index", lambda packaging: {("adventureonkamisisland", "OP15"): ENGLISH})
    result, report = await bridge.cardtrader_matches(
        Client(fail=True), [ref("OP15-007", "Gin", "SR"), ref("OP15-007_p1", "Gin", "SR")], SINGLES, {}, {})
    assert result == {} and report["status"] == "PARTIAL" and report["provider_failures"] == 1


def test_japanese_eb04_base_takes_its_asia_region_product_only():
    regions = {6478: ("eggheadcrisis", "Asia Region Legal")}
    singles = {**SINGLES, "871478": single(871478, "Koby", "EB04-044", 6478),
               "871479": single(871479, "Koby", "EB04-044", 6478),
               "879519": single(879519, "Koby", "EB04-044", ENGLISH),
               "879520": single(879520, "Koby", "EB04-044", ENGLISH)}
    jp = {**ref("EB04-044", "コビー", "SuperRare", "Punk Records"), "language": "Japanese"}
    english = {"EB04-044": [{**ref("EB04-044", "Koby", "SR"), "set_id": "op15-eb04"}]}
    prints = [bp("EB04-044", "Super Rare", "Koby", [879519, 871478]),
              bp("EB04-044", "Alternate Art", "Koby", [879520, 871479], "Alternate Art")]
    linked = bridge.match_japanese([jp], english, prints, singles, regions)
    assert linked["EB04-044"]["product"]["idProduct"] == 871478
    assert linked["EB04-044"]["marketplace_release_title"] == "eggheadcrisis"
    assert linked["EB04-044"]["match_basis"] == bridge.JP_BRIDGE_BASIS
    # Rarity disagreement or no region-tagged product: nothing.
    assert bridge.match_japanese([{**jp, "rarity": "Rare"}], english, prints, singles, regions) == {}
    assert bridge.match_japanese([jp], english, prints, singles, {}) == {}


def test_region_expansions_come_from_tagged_booster_names_only():
    packaging = {"a": {"idCategory": 1622, "categoryName": "One Piece Booster", "idExpansion": 6478,
                       "name": "Egghead Crisis Booster (Asia Region Legal)"},
                 "b": {"idCategory": 1622, "categoryName": "One Piece Booster", "idExpansion": 6456,
                       "name": "Adventure on Kami's Island Booster"}}
    assert bridge.nonenglish_expansions(packaging) == {6478: ("eggheadcrisis", "Asia Region Legal")}
