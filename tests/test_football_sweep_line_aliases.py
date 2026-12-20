"""Football sweep: line-name alias / word-order check and corrected line names (20 Dec 2026).

Behind TCG_FOOTBALL_SWEEP_LINE_ALIASES_ENABLED (default off). Only the LINE check changes: card
number, player, parallel, print run and season checks are the same as before.
"""
from datetime import datetime, timezone

import pytest

from app import football_listing_sweep as sweep

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)


def card(cid, athlete, number, **changes):
    value = {"checklist_id": cid, "athlete": athlete, "card_number": number, "team": "Club", "print_run": None,
             "variation": None, "is_rookie": False, "is_autograph": False, "is_memorabilia": False}
    value.update(changes)
    return value


def line(season, slug, product, manufacturer, parallels=(), cards=None):
    return {"season": season, "line_slug": slug, "manufacturer": manufacturer, "line_name": f"{season} {product}",
            "subsets": [{"set_id": 1, "subset": "Base", "parallel": "Base", "product_line": product,
                         "cards": cards or [card(11, "Lionel Messi", "10"), card(12, "Kylian Mbappe", "7")]}],
            "parallels": list(parallels)}


def listing(title, seller="seller-a"):
    return {"itemId": f"v1|{abs(hash((title, seller))) % 10**11 + 10**11}|0", "title": title,
            "price": {"value": "6.00", "currency": "GBP"}, "buyingOptions": ["FIXED_PRICE"],
            "itemLocation": {"country": "GB"}, "seller": {"username": seller},
            "shippingOptions": [{"shippingCost": {"value": "1.20", "currency": "GBP"}}],
            "condition": "Ungraded", "conditionId": "4000"}


def index(staged, sisters=(), aliases=True):
    names = [sweep.display_line_name(item) if aliases else item["line_name"] for item in [staged, *sisters]]
    return sweep.LineIndex(staged, names, aliases=aliases)


def check(title, idx):
    return sweep.match_listing(listing(title), idx, now=NOW)


WC = line("2026", "panini-fifa-prizm-world-cup", "Panini FIFA Prizm World Cup", "Panini",
          parallels=[{"name": "Prizms Silver", "set_id": 2, "parent_set_id": 1, "print_run": None, "numbers": None}])
WC_SISTERS = [line("2026", "panini-prizm-monopoly-fifa-world-cup", "Panini Prizm Monopoly FIFA World Cup", "Panini"),
              line("2026", "panini-fifa-prizm-club-world-cup", "Panini Prizm FIFA Club World Cup", "Panini")]


@pytest.mark.parametrize("title", [
    "Panini Prizm World Cup 2026 Lionel Messi #10",
    "2026 Prizm FIFA World Cup Lionel Messi #10 Argentina",
    "Lionel Messi #10 Panini FIFA Prizm World Cup 2026",
    "2026 Panini Prizm World Cup Lionel Messi #10 Silver Prizm",
])
def test_world_cup_titles_in_another_order_now_match(title):
    observation, reason = check(title, index(WC, WC_SISTERS))
    assert reason is None and observation["checklist_id"] == 11
    if " panini fifa prizm world cup " not in f" {title.lower()} ":
        assert check(title, index(WC, WC_SISTERS, aliases=False))[1] == "LINE_NOT_WRITTEN"  # switch off: as before


def test_other_checks_are_unchanged_in_alias_mode():
    idx = index(WC, WC_SISTERS)
    assert check("Panini Prizm World Cup 2026 Lionel Messi #11", idx)[1] == "CARD_NUMBER_MISMATCH"
    assert check("Panini Prizm World Cup 2022 Lionel Messi #10", idx)[1] in {"SEASON_MISMATCH", "SEASON_NOT_WRITTEN"}
    assert check("Panini Prizm World Cup 2026 Someone Else #10", idx)[1] == "PLAYER_NOT_FOUND"
    assert check("Panini Prizm World Cup 2026 Lionel Messi #10 Gold Prizm /10", idx)[1] in {
        "PARALLEL_MISMATCH", "PRINT_RUN_MISMATCH"}


@pytest.mark.parametrize("title,reason", [
    ("Panini Prizm Monopoly World Cup 2026 Lionel Messi #10", "SISTER_LINE"),
    ("Panini Prizm FIFA Club World Cup 2026 Lionel Messi #10", "SISTER_LINE"),
    ("Panini Prizm 2026 Lionel Messi #10", "LINE_NOT_WRITTEN"),
])
def test_prizm_world_cup_never_takes_a_sister_lines_listing(title, reason):
    assert check(title, index(WC, WC_SISTERS))[1] == reason


def test_prizm_monopoly_without_its_sister_in_the_season_is_still_refused():
    assert check("Panini Prizm Monopoly World Cup 2026 Lionel Messi #10", index(WC))[1] == "OTHER_PRODUCT_FAMILY"


PL = line("2024-25", "topps-premier-league", "Topps Premier League", "Topps")
CHROME_PL = line("2024-25", "topps-chrome-premier-league", "Topps Chrome Premier League", "Topps")


def test_topps_premier_league_does_not_take_chrome_listings_or_the_reverse():
    title = "2024-25 Topps Chrome Premier League Lionel Messi #10"
    assert check(title, index(PL, [CHROME_PL]))[1] == "SISTER_LINE"
    assert check(title, index(PL))[1] == "OTHER_PRODUCT_FAMILY"  # even with no sister staged
    assert check("2024-25 Topps Premier League Lionel Messi #10", index(CHROME_PL, [PL]))[1] == "LINE_NOT_WRITTEN"
    assert check("2024-25 Premier League Topps Lionel Messi #10", index(PL, [CHROME_PL]))[1] is None


SELECT = line("2024-25", "panini-select-fifa", "Panini Select FIFA", "Panini")
SELECT_LL = line("2024-25", "panini-select-la-liga", "Panini Select La Liga", "Panini")
SELECT_SA = line("2024-25", "panini-select-serie-a", "Panini Select Serie A", "Panini")


def test_select_and_select_la_liga_serie_a_stay_apart():
    sisters = [SELECT_LL, SELECT_SA]
    assert check("2024-25 Select La Liga Lionel Messi #10", index(SELECT, sisters))[1] == "LINE_NOT_WRITTEN"
    assert check("2024-25 Select Serie A FIFA Lionel Messi #10", index(SELECT, sisters))[1] == "SISTER_LINE"
    assert check("2024-25 Select FIFA Lionel Messi #10", index(SELECT_LL, [SELECT, SELECT_SA]))[1] == "LINE_NOT_WRITTEN"
    assert check("2024-25 Select FIFA Lionel Messi #10", index(SELECT, sisters))[1] is None


def test_required_words_follow_the_alias_table():
    # words are compared plural-insensitive ("topps" -> "topp"), as the matcher always has
    assert sweep.required_line_words("Panini FIFA Prizm World Cup", "Panini") == {"prizm", "world", "cup"}
    assert sweep.required_line_words("Panini Prizm FIFA", "Panini") == {"prizm", "fifa"}
    assert sweep.required_line_words("Panini Instant", "Panini") == {"panini", "instant"}
    assert sweep.required_line_words("Topps Premier League", "Topps") == {"topp", "premier", "league"}


@pytest.mark.parametrize("slug,wrong,right", [
    ("topps-finest-uefa-club-competions", "Topps Finest UEFA Club Competions", "Topps Finest UEFA Club Competitions"),
    ("topps-chrome-uefa-womens-champioship-league", "Topps Chrome UEFA Womens Champioship League",
     "Topps Chrome UEFA Womens Champions League"),
    ("panini-prizm-premeir-league", "Panini Prizm Premeir League", "Panini Prizm Premier League"),
])
def test_corrected_names_drive_the_search_and_the_line_check(slug, wrong, right):
    staged = line("2025-26", slug, wrong, "Topps")
    idx = index(staged)
    assert idx.query == f"2025-26 {right}" and idx.line_slug == slug
    assert index(staged, aliases=False).query == f"2025-26 {wrong}"  # switch off: as before
    assert check(f"2025-26 {right} Lionel Messi #10", idx)[1] is None


def test_season_left_in_the_source_name_is_dropped():
    staged = line("2022-23", "donruss-elite-fifa", "2022--23 Donruss Elite FIFA", "Panini")
    assert index(staged).query == "2022-23 Donruss Elite FIFA"
    assert check("2022-23 Donruss Elite FIFA Lionel Messi #10", index(staged))[1] is None


def test_stickers_stay_refused():
    assert check("Panini Prizm World Cup 2026 Lionel Messi #10 sticker", index(WC, WC_SISTERS))[1] == \
        "MULTI_ITEM_OR_NOT_THE_CARD"


def test_switch_defaults_off(monkeypatch):
    monkeypatch.delenv(sweep.ALIASES_SETTING, raising=False)
    assert sweep.aliases_enabled() is False
    monkeypatch.setenv(sweep.ALIASES_SETTING, "true")
    assert sweep.aliases_enabled() is True


# --- hidden lines (football_line_hides) are never swept --------------------------------------------------

def test_hidden_lines_are_skipped_and_unreadable_hides_stop_the_pass(monkeypatch):
    import asyncio
    from app import football_line_hides as hides
    from app.catalogue_asking import StopPass

    class Stage:
        async def hidden_lines(self):
            return {("2024", "topps-chrome-mls"): {}}

    class Broken:
        async def hidden_lines(self):
            raise hides.MigrationMissing("missing")
    monkeypatch.delenv(hides.FLAG, raising=False)
    assert asyncio.run(sweep._hidden(Stage())) == set()
    monkeypatch.setenv(hides.FLAG, "true")
    assert asyncio.run(sweep._hidden(Stage())) == {("2024", "topps-chrome-mls")}
    with pytest.raises(StopPass):
        asyncio.run(sweep._hidden(Broken()))


def test_sweep_index_uses_the_linked_view_when_linking_is_on():
    from app.football_parallel_links import view_line
    staged = line("2024-25", "topps-chrome-uefa-club-competitions", "Topps Chrome UEFA Club Competitions", "Topps")
    staged["subsets"].append({"set_id": 2, "subset": "Refractor Gold", "parallel": "Refractor Gold",
                              "product_line": "Topps Chrome UEFA Club Competitions",
                              "cards": [card(21, "Lionel Messi", "10", print_run=50),
                                        card(22, "Kylian Mbappe", "7", print_run=50)]})
    title = "2024-25 Topps Chrome UEFA Club Competitions Lionel Messi #10 Gold Refractor /50"
    before = sweep.match_listing(listing(title), sweep.LineIndex(staged, []), now=NOW)
    after = sweep.match_listing(listing(title), sweep.LineIndex(view_line(staged, linking=True), []), now=NOW)
    assert before[0]["checklist_id"] == 21 and before[0]["parallel"] is None  # the extra row
    assert after[0]["checklist_id"] == 11 and after[0]["parallel"] == "Refractor Gold" and after[0]["print_run"] == 50
