"""The worth-grading rule: bands, thin and stale evidence, and what it never does."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import grading_worth as worth

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
POLICY = {"grading_cost_minor": 3800, "selling_fee_bps": 1300, "asking_discount_bps": 1500,
          "min_profit_minor": 4000, "stale_days": 14}
CATALOGUE = "11111111-1111-4111-8111-111111111111"


def item(**changes):
    value = {"id": "22222222-2222-4222-8222-222222222222", "catalogue_id": CATALOGUE, "product_type": "CARD",
             "game": "Pokemon", "name": "Pikachu", "set_name": "Base Set (Unlimited)", "card_number": "58",
             "variant": "Normal", "language": "English", "catalogue_language": None, "condition": "Near Mint",
             "grading_company": None, "grade": None, "seal_status": None, "market_value_minor": 400,
             "store_price_minor": 500, "reference_value": {"label": "Estimate · Cardmarket EU guide"}}
    value.update(changes)
    return value


def grade(asking, sellers):
    return {"status": "AVERAGE" if sellers >= 3 else "FEW_LISTINGS", "asking_minor": asking,
            "low_minor": asking - 100, "high_minor": asking + 100, "seller_count": sellers,
            "confidence": "OK" if sellers >= 5 else "LOW" if sellers >= 3 else "VERY_LOW",
            "thin": sellers < 5,
            "listings": [{"item_id": "1", "title": "slab", "url": "https://www.ebay.co.uk/itm/1",
                          "delivered_minor": asking}]}


def check(*, age_days=1, status="CHECKED", printings=1, **grades):
    return {"status": status, "checked_at": NOW - timedelta(days=age_days), "same_number_printings": printings,
            "grades": {key.replace("_", " "): value for key, value in grades.items()}}


def run(card=None, evidence=None, **options):
    return worth.grading_check(card or item(), evidence, POLICY, now=NOW, **options)


def test_the_sums_take_the_discount_then_fees_then_the_grading_cost():
    # £465 asked -> £395.25 likely sale -> £343.87 after 13% -> £305.87 after £38 grading.
    assert worth.grade_outcome(46500, 400, POLICY) == {
        "expected_sale_minor": 39525, "net_minor": 30587, "gain_minor": 30187}


def test_worth_grading_when_a_ten_clears_the_margin_and_a_nine_does_not_lose():
    result = run(evidence=check(PSA_10=grade(46500, 6), PSA_9=grade(7000, 5), CGC_10=grade(30000, 2)))
    assert (result["band"], result["label"]) == ("WORTH_GRADING", "Worth grading")
    assert result["psa10_gain_minor"] == 30187 and result["psa9_gain_minor"] == 977
    assert result["thin"] is False and result["confidence"] == "OK" and result["stale"] is False
    assert result["basis"] == "ASKING_PRICE_ESTIMATE" and "not sold prices" in result["basis_label"]
    assert result["raw_value_minor"] == 400 and result["raw_value_source"] == "Estimate · Cardmarket EU guide"
    assert result["assumptions"] == {"grading_cost_minor": 3800, "selling_fee_bps": 1300,
                                     "asking_discount_bps": 1500, "min_profit_minor": 4000}
    assert [row["key"] for row in result["grades"]] == ["PSA 10", "PSA 9", "BGS 10", "BGS 10 BLACK LABEL", "CGC 10"]
    cgc = result["grades"][4]
    assert cgc["asking_minor"] == 30000 and cgc["thin"] is True and cgc["listings"][0]["item_id"] == "1"
    assert result["grades"][2]["asking_minor"] is None and result["grades"][2]["seller_count"] == 0
    assert result["auto_action"] == "NONE"


def test_only_if_flawless_when_a_nine_loses_money_or_cannot_be_judged():
    # Tyranitar ex: PSA 10 asked £125 -> gain £50.44; PSA 9 asked £30 loses.
    losing = run(evidence=check(PSA_10=grade(12500, 5), PSA_9=grade(3000, 5)))
    assert losing["band"] == "ONLY_IF_FLAWLESS" and losing["psa9_gain_minor"] < 0
    assert "PSA 9 would lose money" in losing["reason"]
    unknown = run(evidence=check(PSA_10=grade(12500, 5)))
    assert unknown["band"] == "ONLY_IF_FLAWLESS" and unknown["psa9_gain_minor"] is None
    assert "no PSA 9 listings" in unknown["reason"]


def test_not_worth_it_below_the_margin_and_the_margin_is_a_setting():
    evidence = check(PSA_10=grade(10500, 5), PSA_9=grade(9000, 5))  # gain £35.65
    assert run(evidence=evidence)["band"] == "NOT_WORTH_IT"
    relaxed = worth.grading_check(item(), evidence, dict(POLICY, min_profit_minor=3000), now=NOW)
    assert relaxed["band"] == "WORTH_GRADING"
    dearer = worth.grading_check(item(), check(PSA_10=grade(46500, 6), PSA_9=grade(7000, 5)),
                                 dict(POLICY, grading_cost_minor=40000), now=NOW)
    assert dearer["band"] == "NOT_WORTH_IT"


def test_thin_evidence_is_shown_not_hidden():
    result = run(evidence=check(PSA_10=grade(46500, 2), PSA_9=grade(7000, 1)))
    assert result["band"] == "WORTH_GRADING" and result["thin"] is True and result["confidence"] == "VERY_LOW"
    assert "Thin evidence: 2 sellers asking for a PSA 10." in result["reason"]
    assert result["grades"][0]["seller_count"] == 2 and result["grades"][0]["thin"] is True


def test_stale_evidence_is_never_a_current_band():
    result = run(evidence=check(age_days=15, PSA_10=grade(46500, 6), PSA_9=grade(7000, 5)))
    assert result["band"] == "OUT_OF_DATE" and result["stale"] is True and result["last_band"] == "WORTH_GRADING"
    assert "2026-11-15" in result["reason"]
    fresh = run(evidence=check(age_days=14, PSA_10=grade(46500, 6), PSA_9=grade(7000, 5)))
    assert fresh["band"] == "WORTH_GRADING" and fresh["stale"] is False
    future = run(evidence=check(age_days=-1, PSA_10=grade(46500, 6)))
    assert future["band"] == "NOT_CHECKED" and future["checked_at"] is None


def test_no_evidence_is_said_plainly():
    assert run()["band"] == "NOT_CHECKED"
    assert run(evidence=check(PSA_9=grade(7000, 5)))["band"] == "NO_GRADED_LISTINGS"
    unsupported = run(evidence=check(status="PRINTING_UNSUPPORTED"))
    assert unsupported["band"] == "PRINTING_UNSUPPORTED" and unsupported["grades"] == []


def test_raw_value_falls_back_to_the_store_price_and_is_named():
    priced = run(card=item(market_value_minor=None), evidence=check(PSA_10=grade(46500, 6), PSA_9=grade(7000, 5)))
    assert priced["raw_value_minor"] == 500 and priced["raw_value_source"] == "Your Store Price"
    unknown = run(card=item(market_value_minor=None, store_price_minor=None),
                  evidence=check(PSA_10=grade(46500, 6), PSA_9=grade(7000, 5)))
    assert unknown["band"] == "RAW_VALUE_UNKNOWN" and unknown["psa10_gain_minor"] is None
    hopeless = run(card=item(market_value_minor=None, store_price_minor=None),
                   evidence=check(PSA_10=grade(6000, 6)))
    assert hopeless["band"] == "NOT_WORTH_IT"


@pytest.mark.parametrize("change", [
    {"grading_company": "PSA", "grade": "10"}, {"seal_status": "SEALED"}, {"product_type": "SEALED"},
    {"condition": "Lightly Played"}, {"game": "Sports Cards"}, {"language": "German"}, {"catalogue_id": None}])
def test_only_raw_near_mint_single_cards_get_a_check(change):
    assert run(card=item(**change), evidence=check(PSA_10=grade(46500, 6))) is None


def test_check_the_printing_is_raised_on_candidates_with_look_alikes():
    evidence = check(printings=3, PSA_10=grade(46500, 6), PSA_9=grade(7000, 5))
    flagged = run(evidence=evidence, lookalikes=1)
    assert flagged["check_printing"]["label"] == "Check the printing"
    for words in ("parallel, alternate art or in another language", "another version with the same name",
                  "1st Edition, Shadowless and Unlimited"):
        assert words in flagged["check_printing"]["reason"]
    plain = run(card=item(set_name="Paldea Evolved"), evidence=check(PSA_10=grade(46500, 6), PSA_9=grade(7000, 5)))
    assert plain["band"] == "WORTH_GRADING" and plain["check_printing"] is None
    not_worth = run(evidence=check(printings=3, PSA_10=grade(6000, 6)), lookalikes=1)
    assert not_worth["check_printing"] is None


class Connection:
    def __init__(self, checks, lookalikes=0):
        self.checks, self.lookalikes, self.queries = checks, lookalikes, []

    async def fetch(self, sql, *args):
        self.queries.append((sql, args))
        if sql == worth.CHECKS_SQL:
            wanted = {(row["catalogue_id"], row["language"]) for row in json.loads(args[0])}
            return [row for row in self.checks if (str(row["catalogue_id"]), row["language"]) in wanted]
        assert sql == worth.LOOKALIKES_SQL
        return [{"catalogue_id": identifier, "catalogue_lookalikes": self.lookalikes} for identifier in args[0]]


def settings(**changes):
    value = dict(grading_check_enabled=True, grading_cost_minor=3800, grading_selling_fee_bps=1300,
                 grading_asking_discount_bps=1500, grading_min_profit_minor=4000, grading_stale_days=14)
    value.update(changes)
    return SimpleNamespace(**value)


def test_enrichment_is_off_by_default_and_reads_nothing():
    connection, items = Connection([]), [item()]
    asyncio.run(worth.add_grading_checks(connection, items, settings(grading_check_enabled=False), now=NOW))
    assert connection.queries == [] and "grading_check" not in items[0]


def test_enrichment_matches_checks_by_printing_and_language_and_never_writes():
    row = dict(check(PSA_10=grade(46500, 6), PSA_9=grade(7000, 5)), catalogue_id=CATALOGUE, language="English")
    row["grades"] = json.dumps(row["grades"])  # asyncpg returns jsonb as text
    japanese = item(id="33333333-3333-4333-8333-333333333333", language="Japanese")
    slab = item(id="44444444-4444-4444-8444-444444444444", grading_company="PSA", grade="10")
    items = [item(), japanese, slab]
    connection = Connection([row], lookalikes=2)
    asyncio.run(worth.add_grading_checks(connection, items, settings(), now=NOW))
    assert items[0]["grading_check"]["band"] == "WORTH_GRADING"
    assert "another version" in items[0]["grading_check"]["check_printing"]["reason"]
    assert items[1]["grading_check"]["band"] == "NOT_CHECKED", "an English check never prices a Japanese copy"
    assert items[2]["grading_check"] is None
    assert [sql for sql, _ in connection.queries] == [worth.CHECKS_SQL, worth.LOOKALIKES_SQL]
    assert all(sql.lstrip().lower().startswith(("with", "select")) for sql, _ in connection.queries)
    assert items[0]["market_value_minor"] == 400 and items[0]["store_price_minor"] == 500


def test_the_list_summary_is_small_and_keeps_the_flags():
    result = run(evidence=check(printings=2, PSA_10=grade(46500, 2), PSA_9=grade(7000, 5)))
    summary = worth.summary(result)
    assert summary["band"] == "WORTH_GRADING" and summary["thin"] is True and summary["check_printing"] is True
    assert summary["psa10_asking_minor"] == 46500 and summary["psa10_seller_count"] == 2
    assert "grades" not in summary and "assumptions" not in summary
