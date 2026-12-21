"""Graded slabs in the app (owner decisions 21 Dec 2026): the slab's asking value, the drawn slab
and the grade choices on a raw card. What they show, and what they must never do."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import pytest

from app import inventory_reference_values as values
from app import owner_inventory, slab_display as slabs
from app.inventory_reference_media import add_shared_inventory_media

NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
CATALOGUE = "11111111-1111-4111-8111-111111111111"
OTHER = "33333333-3333-4333-8333-333333333333"
ITEM = "22222222-2222-4222-8222-222222222222"
ART = "https://assets.tcgdex.net/en/swsh/swsh3/19/high.webp"


def slab(**changes):
    value = {"id": ITEM, "catalogue_id": CATALOGUE, "product_type": "CARD", "game": "Pokemon",
             "name": "Charizard V", "language": "English", "catalogue_language": "English", "condition": None,
             "grading_company": "PSA", "grade": "10", "certificate_number": "62398872", "seal_status": None,
             "variant": "Holofoil", "store_price_minor": None}
    value.update(changes)
    return value


def grade(asking, sellers):
    return {"status": "AVERAGE" if sellers >= 3 else "FEW_LISTINGS", "asking_minor": asking,
            "low_minor": asking - 500, "high_minor": asking + 500, "seller_count": sellers}


def check(*, catalogue=CATALOGUE, language="English", age_days=1, status="CHECKED", **grades):
    return {"catalogue_id": UUID(catalogue), "language": language, "status": status,
            "checked_at": NOW - timedelta(days=age_days),
            "grades": {key.replace("_", " "): value for key, value in grades.items()}}


class Connection:
    """Answers only the reads this feature may make; any write or other statement fails the test."""

    def __init__(self, checks=(), art=None, catalogue_language="English"):
        self.checks, self.art, self.catalogue_language, self.queries = list(checks), art or {}, catalogue_language, []

    async def fetch(self, sql, *args):
        self.queries.append(sql)
        if sql == slabs.CHECKS_SQL:
            wanted = {(row["catalogue_id"], row["language"]) for row in json.loads(args[0])}
            return [row for row in self.checks if (str(row["catalogue_id"]), row["language"]) in wanted]
        if sql == owner_inventory.REFERENCE_ART_SQL:
            return [{"id": identifier, "urls": self.art.get(str(identifier), []),
                     "catalogue_language": self.catalogue_language, "football_reference_key": None}
                    for identifier in args[0]]
        # The shared value pipeline's other reads find nothing here; a write is never accepted.
        lead = sql.lstrip().casefold()
        assert lead.startswith(("select", "with")) and " into " not in lead[:40], "unexpected statement: " + sql[:80]
        return []

    async def fetchrow(self, sql, *args):
        assert sql == slabs.SCAN_SQL
        return {"id": args[0], "language": self.catalogue_language, "product_type": "CARD"}

    async def execute(self, *args):
        raise AssertionError("slab display never writes")


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(slabs.VALUE_SETTING, "true")
    monkeypatch.setenv(slabs.PICTURE_SETTING, "true")


# ---- the rule -------------------------------------------------------------------------------

def test_tracked_grades_are_spelled_the_way_the_lookup_stores_them():
    assert slabs.tracked_grade("psa", " 10 ") == ("PSA", "10")
    assert slabs.tracked_grade("PSA", "10.0") == ("PSA", "10")
    assert slabs.tracked_grade("Beckett", "10") == ("BGS", "10")
    assert slabs.tracked_grade("BGS", "10 black  label") == ("BGS", "10 BLACK LABEL")
    for company, value in (("PSA", "8"), ("ACE", "10"), ("CGC", "PRISTINE 10"), ("", "10"), ("PSA", ""), ("PSA", "9.5")):
        assert slabs.tracked_grade(company, value) is None


def test_value_needs_three_sellers_a_current_check_and_the_exact_grade():
    stored = check(PSA_10=grade(46500, 6), PSA_9=grade(7000, 2))
    ten = slabs.slab_value(stored, ("PSA", "10"), now=NOW, max_age_days=14)
    assert (ten["status"], ten["value_minor"], ten["seller_count"]) == ("VALUE", 46500, 6)
    assert ten["basis"] == "ASKING_PRICE_ESTIMATE" and "Not a sale price" in ten["reason"]
    nine = slabs.slab_value(stored, ("PSA", "9"), now=NOW, max_age_days=14)
    assert (nine["status"], nine["value_minor"], nine["seller_count"]) == ("FEW_LISTINGS", None, 2)
    # A grade with no entry never borrows another grade's figure.
    assert slabs.slab_value(stored, ("CGC", "10"), now=NOW, max_age_days=14)["status"] == "NO_LISTINGS"
    assert slabs.slab_value(stored, None, now=NOW)["status"] == "GRADE_NOT_TRACKED"
    assert slabs.slab_value(None, ("PSA", "10"), now=NOW)["status"] == "NOT_CHECKED"


def test_old_future_unsupported_and_malformed_checks_give_no_current_value():
    old = slabs.slab_value(check(age_days=15, PSA_10=grade(46500, 6)), ("PSA", "10"), now=NOW, max_age_days=14)
    assert (old["status"], old["value_minor"], old["last_known_minor"]) == ("OUT_OF_DATE", None, 46500)
    future = slabs.slab_value(check(age_days=-1, PSA_10=grade(46500, 6)), ("PSA", "10"), now=NOW)
    assert future["status"] == "NOT_CHECKED"
    unsupported = slabs.slab_value(check(status="PRINTING_UNSUPPORTED"), ("PSA", "10"), now=NOW)
    assert unsupported["status"] == "PRINTING_UNSUPPORTED" and unsupported["value_minor"] is None
    for bad in ("not json", "[]", {"PSA 10": "x"}, {"PSA 10": {"asking_minor": "46500", "seller_count": 6}},
                {"PSA 10": {"asking_minor": 46500.0, "seller_count": 6}}, {"PSA 10": {"asking_minor": -1, "seller_count": 6}},
                {"PSA 10": {"asking_minor": 46500, "seller_count": True}}, {"PSA 10": {"asking_minor": 46500}}):
        stored = dict(check(), grades=bad)
        assert slabs.slab_value(stored, ("PSA", "10"), now=NOW)["value_minor"] is None, bad
    naive = dict(check(PSA_10=grade(46500, 6)), checked_at=datetime(2026, 12, 20))
    assert slabs.slab_value(naive, ("PSA", "10"), now=NOW)["status"] == "NOT_CHECKED"
    text = dict(check(), grades=json.dumps({"PSA 10": grade(46500, 6)}))
    assert slabs.slab_value(text, ("PSA", "10"), now=NOW)["value_minor"] == 46500


# ---- a held slab's value ----------------------------------------------------------------------

def test_switch_off_changes_nothing_and_asks_nothing(monkeypatch):
    monkeypatch.delenv(slabs.VALUE_SETTING, raising=False)
    connection, item = Connection([check(PSA_10=grade(46500, 6))]), slab()
    before = dict(item)
    run(slabs.add_slab_values(connection, [item], now=NOW))
    assert item == before and connection.queries == []
    run(slabs.add_grade_choices(connection, [slab(grading_company=None, grade=None, certificate_number=None)], now=NOW))
    assert connection.queries == []


def test_a_held_slab_takes_its_own_grades_asking_value_and_counts_in_totals(on):
    connection = Connection([check(PSA_10=grade(46500, 6), PSA_9=grade(9000, 4))])
    ten, nine, raw = slab(), slab(id=OTHER, grade="9"), slab(id="4" * 8 + "-4444-4444-8444-" + "4" * 12,
                                                              grading_company=None, grade=None, certificate_number=None,
                                                              condition="Near Mint")
    items = run(values.add_shared_reference_values(connection, [ten, nine, raw], now=NOW))
    assert ten["market_value_minor"] == 46500 and nine["market_value_minor"] == 9000
    reference = ten["reference_value"]
    assert (reference["status"], reference["method"], reference["seller_count"]) == ("REFERENCE_ESTIMATE", slabs.METHOD, 6)
    assert reference["basis"] == "English · PSA 10" and reference["recommended_retail_minor"] is None
    assert ten["pricing_method"] == slabs.METHOD and ten["recommended_retail_minor"] is None
    assert ten["slab_value"]["status"] == "VALUE"
    # The raw copy of the same card never takes a slab's figure.
    assert raw["market_value_minor"] is None and "slab_value" not in raw
    totals = values.reference_totals(items)
    assert totals["total_minor"] == 55500 and totals["valued_count"] == 2
    # Asking evidence is reported with the other estimates, never as sold value.
    assert totals["estimate_count"] == 2 and totals["estimate_total_minor"] == 55500


def test_a_slab_with_no_usable_asking_value_stays_unvalued_and_says_why(on):
    cases = [(slab(grade="8"), "GRADE_NOT_TRACKED"), (slab(grading_company="ACE"), "GRADE_NOT_TRACKED"),
             (slab(grade="9"), "FEW_LISTINGS"), (slab(grading_company="CGC"), "NO_LISTINGS"),
             (slab(language="Korean", catalogue_language="Korean"), "LANGUAGE_NOT_TRACKED"),
             (slab(catalogue_id=OTHER), "NOT_CHECKED")]
    connection = Connection([check(PSA_10=grade(46500, 6), PSA_9=grade(9000, 2))])
    for item, expected in cases:
        run(values.add_shared_reference_values(connection, [item], now=NOW))
        assert item["slab_value"]["status"] == expected, expected
        assert item["market_value_minor"] is None and item["slab_value"]["value_minor"] is None
        assert item["reference_value"]["method"] != slabs.METHOD
    assert values.reference_totals([case[0] for case in cases])["total_minor"] is None


def test_other_language_or_other_card_checks_are_never_used(on):
    connection = Connection([check(language="Japanese", PSA_10=grade(46500, 6)),
                             check(catalogue=OTHER, PSA_10=grade(99900, 9))])
    item = slab()
    run(values.add_shared_reference_values(connection, [item], now=NOW))
    assert item["market_value_minor"] is None and item["slab_value"]["status"] == "NOT_CHECKED"
    # A copy whose recorded language is not its catalogue card's language keeps "confirm details".
    mismatch = slab(language="Japanese")
    run(values.add_shared_reference_values(connection, [mismatch], now=NOW))
    assert mismatch["reference_value"]["status"] == "NEEDS_DETAILS" and "slab_value" not in mismatch


def test_out_of_date_asking_is_history_never_a_current_value_or_total(on):
    item = slab()
    run(values.add_shared_reference_values(Connection([check(age_days=30, PSA_10=grade(46500, 6))]), [item], now=NOW))
    assert item["market_value_minor"] is None
    assert (item["reference_value"]["status"], item["reference_value"]["last_known_minor"]) == ("STALE", 46500)
    totals = values.reference_totals([item])
    assert totals["total_minor"] is None and totals["out_of_date_last_known_minor"] == 46500


def test_verified_sold_evidence_for_the_exact_grade_wins(on):
    item = slab(reference_value={"status": "AVAILABLE", "market_value_minor": 40000, "method": values.SOLD},
                market_value_minor=40000)
    connection = Connection([check(PSA_10=grade(46500, 6))])
    run(slabs.add_slab_values(connection, [item], now=NOW))
    assert item["market_value_minor"] == 40000 and item["reference_value"]["method"] == values.SOLD
    assert "slab_value" not in item and connection.queries == []


def test_sealed_and_incomplete_grading_details_are_left_alone(on):
    connection = Connection([check(PSA_10=grade(46500, 6))])
    for item in (slab(product_type="SEALED"), slab(grade=None), slab(grading_company=" "), slab(seal_status="Sealed"),
                 slab(catalogue_id=None)):
        run(slabs.add_slab_values(connection, [item], now=NOW))
        assert "slab_value" not in item and item.get("market_value_minor") is None
    assert connection.queries == []


def test_asking_twice_gives_the_same_answer(on):
    connection, item = Connection([check(PSA_10=grade(46500, 6))]), slab()
    run(values.add_shared_reference_values(connection, [item], now=NOW))
    first = json.dumps(item, default=str, sort_keys=True)
    run(values.add_shared_reference_values(connection, [item], now=NOW))
    assert json.dumps(item, default=str, sort_keys=True) == first


# ---- "see it as PSA 10" on a raw card ---------------------------------------------------------

def test_a_raw_card_offers_each_grade_with_its_value_as_a_view_only(on):
    raw = slab(grading_company=None, grade=None, certificate_number=None, condition="Near Mint", market_value_minor=400)
    before = {key: raw[key] for key in ("grading_company", "grade", "market_value_minor")}
    run(slabs.add_grade_choices(Connection([check(PSA_10=grade(46500, 6), PSA_9=grade(7000, 2))]), [raw], now=NOW))
    choices = raw["grade_choices"]
    assert choices["view_only"] is True and choices["illustration"] is True
    assert [choice["key"] for choice in choices["choices"]] == ["RAW", "PSA 10", "PSA 9", "BGS 10", "BGS 10 BLACK LABEL", "CGC 10"]
    assert [choice["label"] for choice in choices["choices"]][4] == "BGS 10 Black Label"
    by_key = {choice["key"]: choice for choice in choices["choices"]}
    assert by_key["RAW"]["value_minor"] == 400 and by_key["PSA 10"]["value_minor"] == 46500
    assert by_key["PSA 9"]["value_minor"] is None and by_key["PSA 9"]["status"] == "FEW_LISTINGS"
    assert by_key["CGC 10"]["status"] == "NO_LISTINGS"
    # Looking is not grading: the copy's own record and value are untouched.
    assert {key: raw[key] for key in before} == before


def test_grade_choices_are_only_for_raw_single_cards(on):
    connection = Connection([check(PSA_10=grade(46500, 6))])
    for item in (slab(), slab(grading_company=None, grade=None), slab(product_type="SEALED", grading_company=None, grade=None,
                                                                         certificate_number=None),
                 slab(grading_company=None, grade=None, certificate_number=None, language="Korean", catalogue_language="Korean")):
        run(slabs.add_grade_choices(connection, [item], now=NOW))
        assert "grade_choices" not in item


# ---- the drawn slab ---------------------------------------------------------------------------

def test_a_slab_with_no_real_photo_gets_a_drawing_and_never_a_listing_picture(on):
    item = slab(card_image_scope=None)
    run(slabs.add_slab_illustrations(Connection(art={CATALOGUE: [ART]}), [item]))
    drawing = item["slab_illustration"]
    assert drawing == {"grading_company": "PSA", "grade": "10",
                       "art_path": f"/api/v1/owner/inventory/{ITEM}/reference-image?slab_illustration=1",
                       "note": "Illustration · not a photo of this slab", "use": "APP_DISPLAY_ONLY_NOT_LISTING_MEDIA"}
    # Listing pictures read these fields; a drawn slab must never fill them.
    for key in ("reference_image_url", "reference_image_path", "image_url", "card_image_url"):
        assert not item.get(key), key
    assert ART not in json.dumps(item)


def test_a_real_slab_photo_always_wins_and_raw_cards_are_never_drawn_as_slabs(on):
    connection = Connection(art={CATALOGUE: [ART]})
    photographed = slab(card_image_scope="INVENTORY_ITEM")
    raw = slab(grading_company=None, grade=None, certificate_number=None)
    half = slab(grade=None)
    run(slabs.add_slab_illustrations(connection, [photographed, raw, half]))
    assert all("slab_illustration" not in item for item in (photographed, raw, half))
    assert connection.queries == []


def test_unclear_art_draws_the_case_without_a_picture(on):
    for art, language in (({}, "English"), ({CATALOGUE: [ART, ART + "?b"]}, "English"),
                          ({CATALOGUE: ["https://evil.test/a.png"]}, "English"), ({CATALOGUE: [ART]}, "Japanese")):
        item = slab(card_image_scope=None)
        run(slabs.add_slab_illustrations(Connection(art=art, catalogue_language=language), [item]))
        assert item["slab_illustration"]["art_path"] is None, art
        assert run(slabs.illustration_art_url(Connection(art=art, catalogue_language=language), item)) is None


def test_picture_switch_off_removes_any_drawing_and_the_route_answer(monkeypatch):
    monkeypatch.delenv(slabs.PICTURE_SETTING, raising=False)
    connection, item = Connection(art={CATALOGUE: [ART]}), slab(card_image_scope=None, slab_illustration={"stale": True})
    run(slabs.add_slab_illustrations(connection, [item]))
    assert "slab_illustration" not in item and connection.queries == []
    assert run(slabs.illustration_art_url(connection, item)) is None


def test_the_art_route_answer_is_only_for_slabs(on):
    connection = Connection(art={CATALOGUE: [ART]})
    assert run(slabs.illustration_art_url(connection, slab())) == ART
    assert run(slabs.illustration_art_url(connection, slab(grading_company=None, grade=None))) is None


def test_private_media_selection_is_unchanged_for_graded_items(on):
    """The shared selector still refuses catalogue art for a slab; only the drawing uses it."""
    class Media(Connection):
        async def fetch(self, sql, *args):
            if "tcg.media_assets" in sql:
                return []
            return await super().fetch(sql, *args)
    item = slab(reference_image_url=ART, reference_image_path="/x")
    run(add_shared_inventory_media(Media(), [item]))
    assert item["image_url"] is None and "reference_image_url" not in item
    assert item["reference_image_status"] == "SLAB_PHOTO_REQUIRED"


# ---- the grader's own picture comes before the drawing ---------------------------------------

def test_psa_and_ace_slabs_ask_for_the_graders_own_picture_first(on, monkeypatch):
    monkeypatch.setenv("TCG_SLAB_OFFICIAL_PICTURE_ENABLED", "true")
    psa, ace = slab(card_image_scope=None), slab(id=OTHER, grading_company="ace", certificate_number=" 590 532 ", card_image_scope=None)
    run(slabs.add_slab_illustrations(Connection(art={CATALOGUE: [ART]}), [psa, ace]))
    assert psa["slab_grader_picture_path"] == "/api/v1/grading-certificates/official-picture?provider=PSA&certificate=62398872&side=FRONT"
    assert ace["slab_grader_picture_path"] == "/api/v1/grading-certificates/official-picture?provider=ACE&certificate=590532&side=FRONT"
    # The drawing is still described, for when the grader has no picture.
    assert psa["slab_illustration"]["art_path"] and ace["slab_illustration"]["grading_company"] == "ACE"


def test_no_grader_picture_is_offered_where_there_is_no_permitted_source(on, monkeypatch):
    monkeypatch.setenv("TCG_SLAB_OFFICIAL_PICTURE_ENABLED", "true")
    cases = [slab(grading_company="BGS", card_image_scope=None), slab(grading_company="CGC", card_image_scope=None),
             slab(grading_company="TAG", card_image_scope=None), slab(certificate_number=None, card_image_scope=None),
             slab(certificate_number="62398872&side=BACK", card_image_scope=None), slab(certificate_number="x" * 21, card_image_scope=None),
             slab(card_image_scope="INVENTORY_ITEM"), slab(product_type="SEALED", card_image_scope=None),
             slab(grading_company=None, grade=None, certificate_number="62398872", card_image_scope=None)]
    run(slabs.add_slab_illustrations(Connection(art={CATALOGUE: [ART]}), cases))
    assert all("slab_grader_picture_path" not in item for item in cases)
    # Beckett, CGC and TAG slabs still get the drawing.
    assert all(item["slab_illustration"]["grading_company"] in {"BGS", "CGC", "TAG"} for item in cases[:3])


def test_the_grader_picture_follows_its_own_switch_not_the_drawings(monkeypatch):
    monkeypatch.delenv(slabs.PICTURE_SETTING, raising=False)
    monkeypatch.delenv("TCG_SLAB_OFFICIAL_PICTURE_ENABLED", raising=False)
    item = slab(card_image_scope=None, slab_grader_picture_path="/stale")
    run(slabs.add_slab_illustrations(Connection(), [item]))
    assert "slab_grader_picture_path" not in item and "slab_illustration" not in item
    monkeypatch.setenv("TCG_SLAB_OFFICIAL_PICTURE_ENABLED", "true")
    run(slabs.add_slab_illustrations(Connection(), [item]))
    assert item["slab_grader_picture_path"].endswith("provider=PSA&certificate=62398872&side=FRONT")
    assert "slab_illustration" not in item


# ---- a scanned slab, before it is added -------------------------------------------------------

def test_a_scanned_slab_reads_the_same_rule(on):
    connection = Connection([check(PSA_10=grade(46500, 6))])
    found = run(slabs.scan_slab_value(connection, UUID(CATALOGUE), "psa", "10", now=NOW))
    assert (found["status"], found["value_minor"]) == ("VALUE", 46500) and "low_minor" not in found
    assert run(slabs.scan_slab_value(connection, UUID(CATALOGUE), "PSA", "7", now=NOW))["status"] == "GRADE_NOT_TRACKED"
    assert run(slabs.scan_slab_value(connection, UUID(OTHER), "PSA", "10", now=NOW))["status"] == "NOT_CHECKED"
    korean = Connection([check(PSA_10=grade(46500, 6))], catalogue_language="Korean")
    assert run(slabs.scan_slab_value(korean, UUID(CATALOGUE), "PSA", "10", now=NOW))["status"] == "LANGUAGE_NOT_TRACKED"


# ---- wiring -----------------------------------------------------------------------------------

def test_both_switches_default_off(monkeypatch):
    monkeypatch.delenv(slabs.VALUE_SETTING, raising=False)
    monkeypatch.delenv(slabs.PICTURE_SETTING, raising=False)
    assert slabs.value_enabled() is False and slabs.picture_enabled() is False
    monkeypatch.setenv(slabs.VALUE_SETTING, "maybe")
    assert slabs.value_enabled() is False


def test_the_lookup_covers_held_slabs_only_while_the_value_switch_is_on():
    from app import graded_asking_schedule as schedule
    assert "$4::boolean and upper(btrim(i.grading_company)) in ('PSA','BGS','BECKETT','CGC')" in schedule.TARGETS_SQL
    source = Path(schedule.__file__).read_text()
    assert "slab_display.value_enabled())" in source


def test_the_module_reads_and_never_writes():
    source = Path(slabs.__file__).read_text().casefold()
    for word in ("insert into", "update tcg", "delete from", ".execute(", "httpx", "media_assets"):
        assert word not in source, word


def test_scanner_is_told_the_slab_view_is_on_only_when_a_switch_is(monkeypatch):
    """Off: the scanner asks nothing (CI browser journey: no request before the seller saves)."""
    import inspect

    from app import recognition

    source = inspect.getsource(recognition.recognition_status)
    assert 'scan_settings["slab_view"] = slab_display.value_enabled() or slab_display.picture_enabled()' in source
    monkeypatch.delenv(slabs.VALUE_SETTING, raising=False)
    monkeypatch.delenv(slabs.PICTURE_SETTING, raising=False)
    assert not (slabs.value_enabled() or slabs.picture_enabled())
    scanner = (Path(__file__).resolve().parents[1] / "backend/app/static/scanner-flow.js").read_text()
    assert "this.slabViewOn = settings.slab_view === true;" in scanner
    assert "if (this.slabViewOn !== true ||" in scanner
