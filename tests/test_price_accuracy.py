"""Price accuracy report: every check on fixture rows, no database.

``tests/price_accuracy_postgres.py`` proves on a real PostgreSQL that the rows
used here are exactly what the report's SQL returns.
"""
import json
import random
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

import price_accuracy_fixture as fixture
from app import price_accuracy as pa
from app.price_accuracy_markdown import (
    PRODUCTION_WARNING, SAMPLE_COLUMNS, parse_sample, render_markdown)
from app.price_accuracy_reader import STATEMENTS
from scripts import price_accuracy_report as report_script
from scripts.price_accuracy_report import UnsafeOutputDir, check_out_path, write_report

NOW = fixture.EXAMPLE_NOW
ROOT = Path(__file__).resolve().parents[1]


def facts(rows=None, storage=None, now=NOW):
    accumulator = pa.Accumulator(now)
    accumulator.add_cards(fixture.reader_rows(now) if rows is None else rows)
    accumulator.add_storage(fixture.storage_rows(now) if storage is None else storage)
    return accumulator.facts()


def fact(provider_id, system=None, language="English", rows=None):
    return next(f for f in facts(rows) if f["key"].endswith("|" + provider_id)
                and f["language"] == language and (system is None or f["system_code"] == system))


def changed(provider_id, **changes):
    """The fixture rows with one card's row changed."""
    rows = fixture.reader_rows(NOW)
    row = next(r for r in rows if r["provider_id"] == provider_id and r["language"] == "English")
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(row.get(key), dict):
            row[key] = {**row[key], **value}
        else:
            row[key] = value
    return rows


def synthetic(count, *, system="POKEMON_TCG", minor=lambda n: 100 + n * 37):
    """Cards with a current Cardmarket guide each, across all value bands."""
    rows = []
    for n in range(count):
        checked = NOW - timedelta(days=1)
        rows.append({"provider": "TCGdex", "system_code": system, "language": "English",
                     "provider_id": f"syn-{n:04d}", "set_id": "syn", "set_name": "Synthetic", "name": f"Card {n}",
                     "card_number": f"{n + 1}/999", "finish": "Normal", "rarity": "Common", "digital": False,
                     "p_minor": minor(n), "p_updated": checked, "p_checked": checked,
                     "p_expires": checked + timedelta(days=2),
                     "p_quotes": [{"source": "TCGDEX_CARDMARKET", "product_id": str(900000 + n),
                                   "source_field": "trend", "price_gbp_minor": minor(n)}]})
    return rows


# ---------------------------------------------------------------- coverage

def test_coverage_is_coverage_by_line_and_adds_only_the_priced_total():
    from app.catalogue_coverage import coverage_summary
    lines = pa.coverage_lines(fixture.coverage(NOW))
    by_line = coverage_summary(fixture.COVERAGE_ITEMS, fixture.CATALOGUE_CONTEXT)["by_line"]
    assert [(l["system_code"], l["language"], l["total"], l["exact"], l["guide"], l["none"],
             l["priced_at_100_minor_or_more"]) for l in lines] == [
        (b["system_code"], b["language"], b["stored"], b["exact"], b["guide"], b["none"],
         b["priced_at_100_minor_or_more"]) for b in by_line]
    pokemon = next(l for l in lines if (l["system_code"], l["language"]) == ("POKEMON_TCG", "English"))
    assert (pokemon["total"], pokemon["exact"], pokemon["guide"], pokemon["none"], pokemon["priced"],
            pokemon["priced_at_100_minor_or_more"]) == (9, 7, 0, 2, 7, 5)  # the digital card is not counted
    one_piece = next(l for l in lines if (l["system_code"], l["language"]) == ("ONE_PIECE_CARD_GAME", "English"))
    assert (one_piece["exact"], one_piece["guide"], one_piece["none"], one_piece["priced"]) == (0, 6, 1, 6)
    assert all(l["exact"] + l["guide"] + l["none"] == l["total"] for l in lines if l["priced"] is not None)


def test_unmeasured_coverage_is_not_measured_never_zero():
    report = pa.build_report(facts(), None, now=NOW)
    assert report["coverage"]["status"] == "NOT_MEASURED" and report["coverage"]["by_line"] == []
    assert report["headline"]["coverage_priced"] is None and report["headline"]["coverage_total"] is None
    assert "Not measured" in render_markdown(report)
    unpublished = next(l for l in pa.coverage_lines(fixture.coverage(NOW)) if l["status"] == "NOT_PUBLISHED")
    assert unpublished["priced"] is None
    not_measured = pa.coverage_lines({"by_line": [{
        "system_code": "MAGIC_THE_GATHERING", "language": "English", "source": "STORAGE_FILE",
        "status": "NOT_MEASURED", "stored": 10, "exact": 0, "guide": None, "none": None,
        "priced_at_100_minor_or_more": None}]})[0]
    assert not_measured["priced"] is None and not_measured["guide"] is None


# --------------------------------------------------------------- freshness

def test_freshness_counts_expired_guides_and_asking_rows_per_line():
    lines = {(l["system_code"], l["language"]): l for l in pa.freshness(facts(), NOW)}
    pokemon = lines[("POKEMON_TCG", "English")]
    # Machop's guide is 10 days old; Blastoise's asking average is 5 days old; the digital card is left out.
    assert (pokemon["guides"], pokemon["guides_expired"]) == (6, 1)
    assert (pokemon["asking"], pokemon["asking_current"], pokemon["asking_expired"], pokemon["expired"]) == (5, 4, 1, 2)
    assert pokemon["oldest"] == (NOW - timedelta(days=10)).isoformat()
    assert pokemon["newest"] == (NOW - timedelta(days=0.25)).isoformat()
    magic = lines[("MAGIC_THE_GATHERING", pa.ALL_LANGUAGES)]
    assert (magic["guides"], magic["guides_expired"], magic["oldest"]) == (5, 1, (NOW - timedelta(days=9)).isoformat())
    assert lines[("ONE_PIECE_CARD_GAME", "Japanese")]["expired"] == 0


@pytest.mark.parametrize("updated_days,expires_days,fresh", [
    (6.9, 1, True), (7.1, 1, False), (1, -0.01, False), (1, 0.01, True)])
def test_a_guide_is_current_for_seven_days_and_until_it_expires(updated_days, expires_days, fresh):
    rows = changed("base1-61", p_updated=NOW - timedelta(days=updated_days),
                   p_expires=NOW + timedelta(days=expires_days))
    card = fact("base1-61", rows=rows)
    assert card["guide"]["fresh"] is fresh
    assert (pa.stored_value(card, NOW) is not None) is fresh


def test_a_price_saved_for_another_identity_is_counted_and_never_used():
    lines = {(l["system_code"], l["language"]): l for l in pa.freshness(facts(), NOW)}
    assert lines[("ONE_PIECE_CARD_GAME", "English")]["identity_changed"] == 1   # renamed card
    assert lines[("DRAGON_BALL_SUPER_MASTERS", "English")]["identity_changed"] == 1  # rarity changed
    for provider_id in ("OP01-016", "BT1-030"):
        card = fact(provider_id)
        assert card["stale_identity"] and card["guide"] is None and card["products"] == []
        assert pa.stored_value(card, NOW) is None
    # A catalogue-table price always needs the saved identity, whatever its source.
    venusaur = changed("base1-15", b_quotes=[{"source": "CARDMARKET_CATALOGUE", "product_id": "273710",
                                               "source_field": "trend", "price_gbp_minor": 10000,
                                               "reference_identity": None}])
    assert fact("base1-15", rows=venusaur)["guide"] is None


# ---------------------------------------------------------- shared products

def test_parallel_promo_and_vintage_on_a_base_product_are_flagged_as_different_printings():
    shared = pa.shared_products(facts())
    worst = {item["cardmarket_product_id"]: item for item in shared["worst"]}
    assert set(worst) == {"660001", "880001", "273699", "500003"}
    assert {item["kind"] for item in shared["worst"]} == {pa.DIFFERENT_PRINTING}
    parallel = worst["660001"]
    assert parallel["same_price_field"] and parallel["cards"] == 2
    assert parallel["differs_by"] == ["card_number", "finish"]
    assert [c["card_number"] for c in parallel["examples"]] == ["OP01-001", "OP01-001_p1"]
    assert [c["finish"] for c in parallel["examples"]] == ["Normal", "Parallel"]
    promo = worst["880001"]
    assert promo["same_price_field"] and "Son Goku (Judge Promo)" in [c["name"] for c in promo["examples"]]
    assert worst["273699"]["differs_by"] == ["rarity"]          # the 1st Edition on the unlimited product
    games = {game["system_code"]: game for game in shared["by_game"]}
    assert games["ONE_PIECE_CARD_GAME"] == {
        "system_code": "ONE_PIECE_CARD_GAME", "shared_products": 2, "different_printing_products": 1,
        "different_printing_current": 1, "language_only_products": 1, "finish_fields_products": 0,
        "faces_of_one_card_products": 0, "cards_affected": 2, "cards_affected_by_language": {"English": 2}}
    assert games["POKEMON_TCG"]["different_printing_products"] == 1
    assert games["DRAGON_BALL_SUPER_MASTERS"]["cards_affected"] == 2


def _japanese_shanks(**changes):
    """The fixture rows with the Japanese Shanks changed, its guide saved for the new identity."""
    rows = fixture.reader_rows(NOW)
    row = next(r for r in rows if r["provider_id"] == "OP01-120" and r["language"] == "Japanese")
    row.update(changes)
    row["p_quotes"] = [dict(row["p_quotes"][0], reference_identity={key: row[key] for key in pa.IDENTITY_KEYS})]
    assert fact("OP01-120", language="Japanese", rows=rows)["guide"]["applies"]
    return rows


def test_one_printing_in_two_languages_on_one_guide_is_expected_not_a_problem():
    shared = pa.shared_products(facts())
    assert [item["cardmarket_product_id"] for item in shared["language_only"]] == ["660120"]
    item = shared["language_only"][0]
    assert item["kind"] == pa.LANGUAGE_ONLY and item["differs_by"] == ["language"]
    report = pa.build_report(facts(), fixture.coverage(NOW), now=NOW)
    assert report["headline"]["cardmarket_products_on_different_printings"] == 4
    assert report["headline"]["cards_on_a_wrongly_shared_cardmarket_product"] == 8
    # A translated name or set name on the Japanese row is still one printing.
    rows = _japanese_shanks(name="シャンクス", set_name="ロマンスドーン [OP-01]")
    assert [i["cardmarket_product_id"] for i in pa.shared_products(facts(rows))["language_only"]] == ["660120"]


@pytest.mark.parametrize("change", [{"rarity": "SP"}, {"finish": "Parallel"}, {"card_number": "OP01-120_p1"}])
def test_another_printing_in_another_language_on_the_guide_is_a_problem(change):
    rows = _japanese_shanks(**change)
    shared = pa.shared_products(facts(rows))
    assert "660120" in {item["cardmarket_product_id"] for item in shared["worst"]}
    assert not shared["language_only"]


def test_two_rows_of_one_language_on_one_figure_are_a_problem_even_when_nothing_tells_them_apart():
    a = {"language": "English", "card_number": "1", "finish": "Normal", "rarity": "C"}
    assert pa.sharing_kind({"trend": [a, dict(a)]}) == pa.DIFFERENT_PRINTING
    assert pa.sharing_kind({"trend": [a, dict(a, language="Japanese")]}) == pa.LANGUAGE_ONLY
    assert pa.sharing_kind({"trend": [a], "trend-foil": [dict(a, finish="Foil")]}) == pa.FINISH_FIELDS
    # One wrong pair among expected ones makes the product a problem.
    assert pa.sharing_kind({"trend": [a, dict(a, language="Japanese"), dict(a, finish="Parallel")]}) \
        == pa.DIFFERENT_PRINTING


def test_normal_and_foil_fields_of_one_product_stay_out_of_the_headline():
    shared = pa.shared_products(facts())
    assert [item["cardmarket_product_id"] for item in shared["finish_fields"]] == ["500001"]
    assert shared["finish_fields"][0]["same_price_field"] is False     # Magic nonfoil and foil
    worst = {item["cardmarket_product_id"]: item for item in shared["worst"]}
    assert worst["500003"]["same_price_field"] is True                 # two cards on the same trend figure
    magic = next(game for game in shared["by_game"] if game["system_code"] == "MAGIC_THE_GATHERING")
    assert (magic["shared_products"], magic["different_printing_products"], magic["finish_fields_products"],
            magic["cards_affected"]) == (2, 1, 1, 2)
    # Most cards and highest value first.
    assert shared["worst"][0]["cardmarket_product_id"] == "273699"


def test_a_product_on_one_card_or_from_another_marketplace_is_not_shared():
    shared = pa.shared_products(facts())
    products = {item["cardmarket_product_id"] for item in shared["worst"]}
    assert "273753" not in products and "500002" not in products and "700001" not in products
    # The same number from TCGplayer is another marketplace's id, not a Cardmarket product.
    rows = changed("base1-61", p_quotes=[
        {"source": "TCGDEX_CARDMARKET", "product_id": "273756", "source_field": "trend", "price_gbp_minor": 40},
        {"source": "TCGDEX_TCGPLAYER", "product_id": "273753", "source_field": "marketPrice"}])
    assert "273753" not in {i["cardmarket_product_id"] for i in pa.shared_products(facts(rows))["worst"]}
    # The digital card and a card whose saved identity changed share nothing.
    rows = changed("A1-001", p_quotes=[{"source": "TCGDEX_CARDMARKET", "product_id": "273753",
                                        "source_field": "trend", "price_gbp_minor": 500}])
    assert "273753" not in {i["cardmarket_product_id"] for i in pa.shared_products(facts(rows))["worst"]}
    rows = changed("OP01-016", p_quotes=[dict(fixture.market_prices(NOW)[11]["quotes"][0], product_id="660024")])
    assert "660024" not in {i["cardmarket_product_id"] for i in pa.shared_products(facts(rows))["worst"]}


def test_an_expired_shared_price_is_still_listed_but_not_as_current():
    old = NOW - timedelta(days=10)
    rows = changed("base1-4-1st", p_updated=old, p_checked=old, p_expires=old + timedelta(days=2))
    shared = pa.shared_products(facts(rows))
    pokemon = next(game for game in shared["by_game"] if game["system_code"] == "POKEMON_TCG")
    assert (pokemon["different_printing_products"], pokemon["different_printing_current"]) == (1, 0)
    item = next(i for i in shared["worst"] if i["cardmarket_product_id"] == "273699")
    assert [card["current"] for card in item["examples"]] == [True, False]


# ------------------------------------------------------------- set mismatch

@pytest.mark.parametrize("set_id,set_name,number,expected", [
    ("569101", "BOOSTER PACK -ROMANCE DAWN- [OP-01]", "OP01-001", "MATCH"),
    ("569101", "BOOSTER PACK -ROMANCE DAWN- [OP-01]", "OP01-001_p1", "MATCH"),
    ("569101", "BOOSTER PACK -ROMANCE DAWN- [OP-01]", "OP02-013", "MISMATCH"),
    ("569101", "BOOSTER PACK -ROMANCE DAWN- [OP-01]", "ST01-001", "MISMATCH"),
    ("569115", "BOOSTER PACK -ADVENTURE ON KAMI’S ISLAND- [OP15-EB04]", "EB04-044", "MATCH"),
    ("569115", "BOOSTER PACK -ADVENTURE ON KAMI’S ISLAND- [OP15-EB04]", "OP15-001", "MATCH"),
    ("569115", "BOOSTER PACK -ADVENTURE ON KAMI’S ISLAND- [OP15-EB04]", "OP14-001", "MISMATCH"),
    ("op15-eb04", "Adventure on Kami's Island", "EB04-044", "MATCH"),
    ("569010", "STARTER DECK -The Three Captains- [ST-10]", "ST10-001", "MATCH"),
    ("fb01", "BOOSTER PACK -AWAKENED PULSE- [FB01]", "FB01-001", "MATCH"),
    ("fb01", "BOOSTER PACK -AWAKENED PULSE- [FB01]", "FB02-001", "MISMATCH"),
    ("BT1", "Series 1 Booster -Galactic Battle-", "BT1-001", "MATCH"),
    ("BT1", "Series 1 Booster -Galactic Battle-", "BT01-001", "MATCH"),
    ("BT1", "Series 1 Booster -Galactic Battle-", "BT2-005", "MISMATCH"),
    ("base1", "Base Set", "4/102", "NOT_CHECKABLE"),          # the number prints no set code
    ("sv2a", "Pokemon Card 151", "006/165", "NOT_CHECKABLE"),
    ("promo", "Promotion Cards", "BT1-001", "NOT_CHECKABLE"),   # the set prints no code
    ("569901", "Promotion Pack [OP-01]", "P-001", "NOT_CHECKABLE"),  # "P" names no set
    ("569101", "BOOSTER PACK -ROMANCE DAWN- [OP-01]", "", "NOT_CHECKABLE"),
])
def test_number_prefix_against_set_code(set_id, set_name, number, expected):
    assert pa.set_match({"set_id": set_id, "set_name": set_name, "card_number": number})[0] == expected


def test_set_mismatch_counts_per_line_and_lists_the_groups():
    result = pa.set_mismatch(facts(), NOW)
    lines = {(l["system_code"], l["language"]): l for l in result["by_line"]}
    assert lines[("ONE_PIECE_CARD_GAME", "English")] == {
        "system_code": "ONE_PIECE_CARD_GAME", "language": "English", "checked": 7, "mismatched": 1,
        "mismatched_priced": 1, "not_checkable": 0}
    masters = lines[("DRAGON_BALL_SUPER_MASTERS", "English")]
    assert (masters["checked"], masters["mismatched"], masters["mismatched_priced"], masters["not_checkable"]) == (3, 1, 0, 1)
    # A line that cannot be checked says so; it is never reported as "no mismatches found".
    assert lines[("POKEMON_TCG", "English")]["checked"] == 0 and lines[("POKEMON_TCG", "English")]["not_checkable"] == 9
    assert ("MAGIC_THE_GATHERING", pa.ALL_LANGUAGES) not in lines
    first = result["worst"][0]   # priced groups first
    assert (first["set_codes"], first["number_prefix"], first["cards"], first["priced"], first["highest_value_minor"],
            first["example"]["card_number"]) == (["OP1"], "OP2", 1, 1, 1500, "OP02-013")
    assert result["worst"][1]["number_prefix"] == "BT2" and result["worst"][1]["priced"] == 0


# ------------------------------------------------------- eBay vs Cardmarket

def test_ebay_against_cardmarket_shares_and_largest_disagreements():
    result = pa.ebay_vs_cardmarket(facts(), NOW)
    lines = {(l["system_code"], l["language"]): l for l in result["by_line"]}
    pokemon = lines[("POKEMON_TCG", "English")]
    assert (pokemon["both"], pokemon["within_25"], pokemon["within_50"], pokemon["held_by_app_check"]) == (3, 2, 2, 1)
    assert (pokemon["share_within_25"], pokemon["share_within_50"]) == (66.7, 66.7)
    one_piece = lines[("ONE_PIECE_CARD_GAME", "English")]
    assert (one_piece["both"], one_piece["within_25"], one_piece["within_50"]) == (2, 1, 2)
    order = [(row["name"], row["difference_percent"], row["held_by_app_check"])
             for row in result["largest_disagreements"]]
    assert order == [("Pikachu", 433.3, True), ("Trafalgar Law", 40.0, False), ("Charizard", 20.0, False),
                     ("Venusaur", 20.0, False), ("Monkey.D.Luffy", 10.0, False)]
    # Zapdos has no Cardmarket price and Blastoise's asking average expired: neither is compared.
    assert not {"Zapdos", "Blastoise"} & {row["name"] for row in result["largest_disagreements"]}
    report = pa.build_report(facts(), fixture.coverage(NOW), now=NOW)
    assert report["headline"]["ebay_and_cardmarket_both"] == 5
    assert report["headline"]["ebay_within_25_percent_of_cardmarket"] == 60.0
    assert report["headline"]["ebay_within_50_percent_of_cardmarket"] == 80.0


def test_a_non_english_card_against_an_all_language_guide_is_flagged_and_kept_out_of_the_shares():
    every = facts()
    english = pa.ebay_vs_cardmarket(every, NOW)
    assert all(line["like_for_like"] for line in english["by_line"])
    assert all(row["like_for_like"] for row in english["largest_disagreements"])
    # Pikachu (433% apart) as a Japanese row: listed and flagged, not in the headline shares.
    pikachu = next(f for f in every if f["key"].endswith("|base1-58"))
    pikachu["language"] = "Japanese"
    result = pa.ebay_vs_cardmarket(every, NOW)
    japanese = next(l for l in result["by_line"] if l["language"] == "Japanese")
    assert (japanese["like_for_like"], japanese["both"]) == (False, 1)
    row = next(r for r in result["largest_disagreements"] if r["name"] == "Pikachu")
    assert row["like_for_like"] is False and row["language"] == "Japanese"
    report = pa.build_report(every, fixture.coverage(NOW), now=NOW)
    head = report["headline"]
    assert head["ebay_and_cardmarket_both"] == 5
    assert head["ebay_and_cardmarket_both_other_language_on_all_language_guide"] == 1
    assert (head["ebay_within_25_percent_of_cardmarket"], head["ebay_within_50_percent_of_cardmarket"]) == (75.0, 100.0)
    text = render_markdown(report)
    assert "no: all-language guide" in text and "(not in the shares)" in text


def test_comparison_needs_both_prices_current_and_ranks_cheaper_ebay_too():
    old = NOW - timedelta(days=10)
    rows = changed("base1-4", p_updated=old, p_checked=old, p_expires=old + timedelta(days=2))
    names = {row["name"] for row in pa.ebay_vs_cardmarket(facts(rows), NOW)["largest_disagreements"]}
    assert "Charizard" not in names
    rows = changed("OP01-024", a_minor=500, a_high=600)      # a quarter of Cardmarket's 20 pounds
    top = pa.ebay_vs_cardmarket(facts(rows), NOW)["largest_disagreements"][1]
    assert (top["name"], top["difference_percent"], top["held_by_app_check"]) == ("Monkey.D.Luffy", -75.0, True)
    assert pa.ebay_vs_cardmarket([], NOW) == {"by_line": [], "largest_disagreements": []}
    assert pa.build_report([], None, now=NOW)["headline"]["ebay_within_25_percent_of_cardmarket"] is None


@pytest.mark.parametrize("stored,real,percent,expected", [
    (125, 100, 25, True), (126, 100, 25, False), (75, 100, 25, True), (74, 100, 25, False),
    (150, 100, 50, True), (151, 100, 50, False), (100, 100, 25, True)])
def test_within_is_inclusive_whole_pence_arithmetic(stored, real, percent, expected):
    assert pa.within(stored, real, percent) is expected


# ----------------------------------------------------- asking average rules

def test_current_asking_averages_are_the_six_the_app_would_show():
    current = sorted(f["key"].split("|")[-1] for f in facts() if f["asking"] and f["asking"]["current"])
    assert current == ["OP01-024", "OP01-047", "base1-15", "base1-16", "base1-4", "base1-58"]


@pytest.mark.parametrize("changes", [
    {"a_sellers": 2}, {"a_listings": 3, "a_sellers": 4}, {"a_method": "OTHER"}, {"a_currency": "EUR"},
    {"a_high": 1}, {"a_minor": 0},
    {"a_observed": NOW + timedelta(minutes=1)}, {"a_observed": NOW - timedelta(days=3, minutes=1)},
    {"a_expires": NOW - timedelta(minutes=1)}, {"a_expires": NOW + timedelta(days=4)},
    {"a_identity": {"rarity": "Rare"}}, {"finish": "Reverse Holo"}, {"digital": True},
    {"a_evidence": {"condition": "Lightly Played"}}, {"a_evidence": {"source": "EBAY"}},
    {"a_evidence": {"shipping_basis": "ITEM_ONLY"}}, {"a_evidence": {"finish": "Etched"}},
    {"a_evidence": {"reference_group_count": 2}}, {"a_evidence": {"matching_reference_evidence": None}},
    {"current_matching_evidence": {"set_name": "Another set"}},
])
def test_an_asking_average_breaking_any_app_rule_is_not_current(changes):
    assert fact("base1-16")["asking"]["current"] is True
    assert fact("base1-16", rows=changed("base1-16", **changes))["asking"]["current"] is False


def test_number_alias_matches_the_sql_grouping():
    for number, alias in (("012/100", "12"), ("4/102", "4"), ("OP01-001_p1", "op01001"), ("OP01-001_P12", "op01001"),
                          ("001", "1"), ("000", "0"), ("TG01/TG30", "tg01"), ("SWSH-001", "swsh001"), ("", "")):
        assert pa.number_alias(number) == alias
    # Two printings of one number make the group count 2, as the stored evidence says for Charizard.
    assert fact("base1-4")["asking"]["group_count"] == 2 and fact("base1-4")["asking"]["current"]


# ---------------------------------------------------------------- outliers

def test_outliers_are_the_highest_current_values_per_game():
    games = {game["system_code"]: game["top"] for game in pa.outliers(facts(), NOW)}
    one_piece = games["ONE_PIECE_CARD_GAME"]
    assert [(row["name"], row["language"], row["value_minor"]) for row in one_piece[:2]] == [
        ("Shanks", "English", 650000), ("Shanks", "Japanese", 650000)]
    assert [row["value_minor"] for row in one_piece] == sorted((row["value_minor"] for row in one_piece), reverse=True)
    pokemon = {row["reference"]: row for row in games["POKEMON_TCG"]}
    assert pokemon["base1-4"]["source"] == "UK eBay asking (4 sellers)" and pokemon["base1-4"]["value_minor"] == 30000
    # The held asking average is not the value: Cardmarket's guide is.
    assert (pokemon["base1-58"]["value_minor"], pokemon["base1-58"]["source"]) == (150, "TCGDEX_CARDMARKET")
    # No value: expired guide, expired asking average, changed identity, digital card, no price.
    assert not {"base1-52", "base1-2", "base1-55", "A1-001"} & set(pokemon)
    assert games["MAGIC_THE_GATHERING"][0]["name"] == "Cardmarket product 500003"
    assert all(row["value_minor"] != 15000 for row in games["MAGIC_THE_GATHERING"])   # expired
    assert len(pa.outliers(facts(synthetic(60), []), NOW)[0]["top"]) == 20
    assert len(pa.outliers(facts(synthetic(60), []), NOW, top=3)[0]["top"]) == 3


@pytest.mark.parametrize("source", ["DROP_RATE_COMPUTED_MARKET_V1", "TCGDEX_TCGPLAYER", "TCGCSV_TCGPLAYER_CATALOGUE"])
def test_the_internal_model_and_us_prices_are_never_a_value(source):
    rows = changed("base1-61", p_quotes=[{"source": source, "product_id": "1", "source_field": "x"}])
    card = fact("base1-61", rows=rows)
    assert card["guide"] is None and pa.stored_value(card, NOW) is None


# ------------------------------------------------------- hand-check sample

def test_sample_takes_five_cards_from_each_band_per_game():
    rows = synthetic(400) + synthetic(400, system="ONE_PIECE_CARD_GAME")
    sample = pa.hand_check_sample(facts(rows, []), NOW)
    assert len(sample) == 40
    for system in ("POKEMON_TCG", "ONE_PIECE_CARD_GAME"):
        bands = [row["band"] for row in sample if row["system_code"] == system]
        assert {band: bands.count(band) for band in set(bands)} == {name: 5 for name, _, _ in pa.BANDS}
    for row in sample:
        assert pa.band_of(row["stored_value_minor"]) == row["band"]
        assert row["real_cardmarket_minor"] is None and row["real_ebay_uk_minor"] is None
        assert row["source"] == "TCGDEX_CARDMARKET" and row["date"] == "2026-12-01"
        assert row["cardmarket_product_ids"]


def test_sample_is_fixed_by_its_seed_whatever_the_read_order():
    rows = synthetic(400)
    first = pa.hand_check_sample(facts(rows, []), NOW)
    shuffled = list(rows)
    random.Random(7).shuffle(shuffled)
    assert pa.hand_check_sample(facts(shuffled, []), NOW) == first
    assert pa.hand_check_sample(facts(rows, []), NOW, seed=pa.DEFAULT_SEED) == first
    other = pa.hand_check_sample(facts(rows, []), NOW, seed=1)
    assert other != first and len(other) == 20
    # Adding cards never reshuffles: every earlier pick is still picked or was outranked in its own band.
    more = pa.hand_check_sample(facts(rows + synthetic(5, system="YUGIOH"), []), NOW)
    assert [row for row in more if row["system_code"] == "POKEMON_TCG"] == first


def test_a_thin_band_hands_its_places_to_the_other_bands():
    # 3 cards under 3 pounds, none over 100, plenty in between.
    rows = synthetic(3, minor=lambda n: 50 + n) + [
        dict(row, provider_id="mid-" + row["provider_id"]) for row in synthetic(200, minor=lambda n: 300 + n * 40)]
    sample = pa.hand_check_sample(facts(rows, []), NOW)
    bands = [row["band"] for row in sample]
    assert len(sample) == 20 and bands.count("Under £3") == 3 and bands.count("Over £100") == 0
    assert bands.count("£3 to £20") + bands.count("£20 to £100") == 17
    assert abs(bands.count("£3 to £20") - bands.count("£20 to £100")) <= 1
    assert len(pa.hand_check_sample(facts(synthetic(7), []), NOW)) == 7   # fewer cards than places: all of them


def test_sample_only_holds_cards_with_a_current_value():
    sample = pa.hand_check_sample(facts(), NOW)
    references = {(row["system_code"], row["language"], row["reference"]) for row in sample}
    assert ("POKEMON_TCG", "English", "base1-4") in references
    for missing in ("base1-52", "base1-2", "base1-55", "A1-001", "OP01-016", "BT1-030"):
        assert missing not in {reference for _, _, reference in references}
    counts = {system: sum(row["system_code"] == system for row in sample) for system in
              {row["system_code"] for row in sample}}
    assert counts == {"POKEMON_TCG": 7, "ONE_PIECE_CARD_GAME": 8, "DRAGON_BALL_SUPER_MASTERS": 2,
                      "MAGIC_THE_GATHERING": 4, "YUGIOH": 1}


@pytest.mark.parametrize("minor,band", [(1, "Under £3"), (299, "Under £3"), (300, "£3 to £20"), (1999, "£3 to £20"),
                                        (2000, "£20 to £100"), (9999, "£20 to £100"), (10000, "Over £100"),
                                        (650000, "Over £100")])
def test_value_bands(minor, band):
    assert pa.band_of(minor) == band


# ----------------------------------------------------------------- scoring

def _row(stored, cardmarket=None, ebay=None, game="POKEMON_TCG", band="£3 to £20"):
    return {"system_code": game, "band": band, "stored_value_minor": stored,
            "real_cardmarket_minor": cardmarket, "real_ebay_uk_minor": ebay}


def test_score_counts_the_share_within_a_quarter():
    result = pa.score_sample([
        _row(1000, cardmarket=1000), _row(1000, cardmarket=1250), _row(1000, cardmarket=2000),
        _row(1000, ebay=900, game="ONE_PIECE_CARD_GAME"), _row(1000), _row(1000, cardmarket=0)])
    assert (result["rows"], result["checked"], result["within"], result["not_checked"]) == (6, 4, 3, 2)
    assert result["share_within"] == 75.0 and result["percent"] == 25
    assert result["by_game"]["POKEMON_TCG"] == {"checked": 3, "within": 2, "share_within": 66.7}
    assert result["by_game"]["ONE_PIECE_CARD_GAME"]["share_within"] == 100.0
    assert result["by_band"]["£3 to £20"]["checked"] == 4


def test_score_uses_the_real_ebay_price_first_and_reports_both():
    # Right against eBay, wrong against Cardmarket: the owner's order makes it right.
    result = pa.score_sample([_row(1000, cardmarket=3000, ebay=1100), _row(1000, cardmarket=1000, ebay=3000)])
    assert (result["checked"], result["within"]) == (2, 1)
    assert result["against"]["ebay_uk"] == {"checked": 2, "within": 1, "share_within": 50.0}
    assert result["against"]["cardmarket"] == {"checked": 2, "within": 1, "share_within": 50.0}
    empty = pa.score_sample([])
    assert empty["checked"] == 0 and empty["share_within"] is None     # nothing checked is not 0% right
    assert pa.score_sample([_row(1000, cardmarket=1500)], percent=50)["within"] == 1


def test_a_filled_in_markdown_sample_is_read_back_and_scored():
    report = fixture.fixture_report()
    markdown = render_markdown(report)
    assert parse_sample(markdown) == [
        {"system_code": r["system_code"], "language": r["language"], "band": r["band"], "name": r["name"],
         "reference": r["reference"], "stored_value_minor": r["stored_value_minor"],
         "real_cardmarket_minor": None, "real_ebay_uk_minor": None} for r in report["hand_check_sample"]]
    assert pa.score_sample(parse_sample(markdown))["checked"] == 0
    lines = markdown.splitlines()

    def fill(reference, cardmarket, ebay):
        index = next(i for i, line in enumerate(lines) if f"| {reference} |" in line and line.endswith("|  |  |  |"))
        lines[index] = lines[index][:-len("|  |  |  |")] + f"| {cardmarket} | {ebay} | checked by hand |"
    fill("base1-58", "£1.40", "")           # within
    fill("base1-4-1st", "1,900", "£2,100.00")  # stored 250: far out against eBay
    fill("OP01-047", "none", "15")          # 14 against 15: within
    fill("BT1-001", "n/a", "-")             # nothing found: not checked
    result = pa.score_sample(parse_sample("\n".join(lines)))
    assert (result["checked"], result["within"], result["share_within"]) == (3, 2, 66.7)
    assert result["against"]["cardmarket"]["checked"] == 2 and result["against"]["ebay_uk"]["checked"] == 2
    with pytest.raises(ValueError):
        parse_sample(markdown.replace("Real eBay UK price", "eBay"))
    with pytest.raises(ValueError):
        parse_sample("# A report without a sample\n")


def test_card_names_with_table_characters_survive_the_round_trip():
    rows = synthetic(1)
    rows[0]["name"] = "Mr. Mime | Barrier \\ test"
    report = pa.build_report(facts(rows, []), None, now=NOW)
    parsed = parse_sample(render_markdown(report))
    assert parsed[0]["name"] == "Mr. Mime | Barrier \\ test" and parsed[0]["stored_value_minor"] == 100


# ------------------------------------------------------------------ output

def test_committed_example_is_exactly_what_the_fixture_produces(tmp_path):
    markdown, summary = write_report(fixture.fixture_report(), tmp_path, "PRICE_ACCURACY_EXAMPLE")
    assert markdown.read_text(encoding="utf-8") == (ROOT / "docs/PRICE_ACCURACY_EXAMPLE.md").read_text(encoding="utf-8")
    assert summary.read_text(encoding="utf-8") == (ROOT / "docs/PRICE_ACCURACY_EXAMPLE.json").read_text(encoding="utf-8")


def test_report_files_are_named_by_date_and_warn_before_a_public_commit(tmp_path):
    report = pa.build_report(facts(), fixture.coverage(NOW), now=NOW)
    markdown, summary = write_report(report, tmp_path / "new")
    assert (markdown.name, summary.name) == ("PRICE_ACCURACY_20261202.md", "PRICE_ACCURACY_20261202.json")
    text = markdown.read_text(encoding="utf-8")
    assert PRODUCTION_WARNING in text and "made-up fixture" not in text
    assert "made-up fixture" in render_markdown(fixture.fixture_report())
    for heading in ("## Headline", "## 1. Coverage", "## 2. Freshness", "## 3. Shared Cardmarket products",
                    "## 4. Set mismatch", "## 5. eBay against Cardmarket", "## 6. Highest prices to check",
                    "## Hand-check sample"):
        assert heading in text
    assert " | ".join(SAMPLE_COLUMNS) in text
    # A real report is kept out of the public repository; the example is not ignored.
    rules = [rule for rule in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
             if not rule.startswith("#")]
    assert {"PRICE_ACCURACY_2*", "price-accuracy-reports/"} <= set(rules)
    assert not any("PRICE_ACCURACY_E" in rule for rule in rules)


# Railway runs this suite before every deploy in a container without git, and
# without the repository's .git folder. These tests need a real git, so they run
# in CI and on laptops and are skipped there; the command itself fails closed
# when git cannot answer (see test_a_git_that_cannot_answer_fails_closed).
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed here")


def _git_repo(folder):
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    (folder / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    return folder


@needs_git
def test_a_live_report_is_refused_inside_a_git_work_tree_unless_ignored(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    report = pa.build_report(facts(), fixture.coverage(NOW), now=NOW)
    for folder in (repo, repo / "docs", repo / "docs" / "new"):
        with pytest.raises(UnsafeOutputDir):
            write_report(report, folder)
    assert not (repo / "docs").exists()                     # refused before any folder or file is made
    markdown, summary = write_report(report, repo / "ignored" / "reports")
    assert markdown.exists() and summary.exists()
    outside = tmp_path / "outside"
    assert all(path.exists() for path in write_report(report, outside))
    # This repository: docs/ is refused for any name git would commit, never for an ignored one.
    with pytest.raises(UnsafeOutputDir):
        check_out_path(ROOT / "docs" / "PRICE_ACCURACY_EXAMPLE.md")
    check_out_path(ROOT / "docs" / "PRICE_ACCURACY_20261202.md")
    check_out_path(ROOT / "price-accuracy-reports" / "report.md")
    # The made-up fixture example is the one report that may be written to a tracked path.
    write_report(fixture.fixture_report(), repo / "docs", "PRICE_ACCURACY_EXAMPLE")


@needs_git
def test_a_git_that_cannot_answer_fails_closed(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "repo")

    def broken(*args, **kwargs):
        raise OSError("no git")
    monkeypatch.setattr(report_script.subprocess, "run", broken)
    with pytest.raises(UnsafeOutputDir):
        check_out_path(repo / "ignored" / "x.md")
    check_out_path(tmp_path / "outside" / "x.md")           # outside a work tree git is not asked


@needs_git
def test_the_command_needs_an_output_folder_and_checks_it_before_reading(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://never-used.invalid/db")
    monkeypatch.delenv("PRICE_ACCURACY_OUT_DIR", raising=False)

    reads = []

    def no_database(*args, **kwargs):
        reads.append(args)
        raise RuntimeError("stands in for the database read")
    monkeypatch.setattr(report_script, "build", no_database)
    assert report_script.main([]) == 2
    assert "--out-dir or PRICE_ACCURACY_OUT_DIR is required" in capsys.readouterr().err
    repo = _git_repo(tmp_path / "repo")
    assert report_script.main(["--out-dir", str(repo / "docs")]) == 2
    assert "not git-ignored" in capsys.readouterr().err
    monkeypatch.setenv("PRICE_ACCURACY_OUT_DIR", str(repo))
    assert report_script.main([]) == 2 and reads == [] and not (repo / "docs").exists()
    # A folder outside the repository passes the check and only then reads.
    monkeypatch.setenv("PRICE_ACCURACY_OUT_DIR", str(tmp_path / "reports"))
    assert report_script.main([]) == 1 and len(reads) == 1


def test_json_holds_the_headline_numbers_and_no_card():
    report = pa.build_report(facts(), fixture.coverage(NOW), now=NOW)
    summary = pa.headline_json(report)
    text = json.dumps(summary)
    assert json.loads(text) == summary
    assert not {"Charizard", "Shanks", "base1-4", "660120"} & set(text.replace('"', " ").split())
    assert summary["headline"] == {
        "reference_cards_read": 24, "storage_file_guides_read": 6, "coverage_status": "MEASURED",
        "coverage_total": 32, "coverage_priced": 23, "coverage_priced_at_100_minor_or_more": 18,
        "current_asking_averages": 6, "expired_prices": 3, "prices_saved_for_a_changed_identity": 2,
        "cardmarket_products_on_different_printings": 4,
        "cards_on_a_wrongly_shared_cardmarket_product": 8, "set_mismatch_cards": 2, "set_mismatch_cards_priced": 1,
        "ebay_and_cardmarket_both": 5, "ebay_and_cardmarket_both_other_language_on_all_language_guide": 0,
        "ebay_within_25_percent_of_cardmarket": 60.0,
        "ebay_within_50_percent_of_cardmarket": 80.0}
    assert summary["prices_changed"] == 0 and summary["store_price_updates"] == 0
    assert summary["hand_check_sample_rows"] == 22


def test_the_report_statements_only_read():
    writing = {"insert", "update", "delete", "truncate", "create", "alter", "drop", "copy", "grant", "temp",
               "temporary", "into", "nextval", "setval", "lock", "vacuum", "refresh", "call", "do", "merge"}
    assert len(STATEMENTS) == 3
    for sql in STATEMENTS:
        words = set(sql.lower().replace("(", " ").replace(")", " ").replace(",", " ").split())
        assert sql.lstrip().lower().startswith("select") and not words & writing
        assert " limit " in sql.lower().replace("\n", " ")       # every read is bounded
    # The pure modules never open a connection.
    for module in ("price_accuracy.py", "price_accuracy_markdown.py"):
        source = (ROOT / "backend/app" / module).read_text(encoding="utf-8")
        assert "asyncpg" not in source and "connection" not in source.lower()
