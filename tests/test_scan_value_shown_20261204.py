"""Owner phone test 4 Dec 2026: a recognised card shows its value with source
and date, or one plain sentence saying why there is none.

Evidence (49 answered One Piece scans, 11:33-11:50 UTC): every scan ended
NEEDS_REVIEW, so the scan tile said only "Check match" and never a value,
although 28 first suggestions carried a current Cardmarket guide. The other 21
have no current guide (unlinked card-library printings, printings waiting for
a catalogue check, one PokeWallet-era guide from 29 Oct) and now say why.
"""
from datetime import datetime, timezone
from pathlib import Path

from app import recognition
from app.recognition import _candidate_review_payload, _value_note

ROOT = Path(__file__).resolve().parents[1]


def test_a_priced_suggestion_needs_no_reason():
    assert _value_note({"market_value_minor": 35}) is None
    assert _value_note({"market_value_minor": None, "shared_price": {"market_value_minor": 40}}) is None


def test_an_out_of_date_guide_is_named_by_date_never_shown_as_value():
    note = _value_note({"market_value_minor": None, "source_kind": "PROVIDER",
                        "reference_selection": {"provider": "Punk Records"},
                        "last_price_at": datetime(2026, 10, 29, 4, 0, tzinfo=timezone.utc)})
    # Owner decision 19 Dec 2026: the date, never the source.
    assert note == ("No current price: the last price for this printing is from "
                    "29 Oct 2026, more than 7 days ago.")


def test_a_card_library_printing_without_a_price_link_says_so():
    note = _value_note({"market_value_minor": None, "source_kind": "PROVIDER", "reference_selection": None})
    assert note.startswith("No price yet: this card is from our card library")


def test_a_catalogue_printing_without_a_price_never_borrows_another():
    note = _value_note({"market_value_minor": None, "source_kind": "CATALOGUE"})
    assert "never used instead" in note


def test_the_payload_carries_the_note_and_keeps_the_pricing_status():
    row = _candidate_review_payload({"market_value_minor": None, "source_kind": "CATALOGUE",
                                     "reference_selection": None})
    assert row["pricing_status"] == "NO_VERIFIED_VALUATION"
    assert row["value_note"]
    priced = _candidate_review_payload({"market_value_minor": 35, "market_value_source": "CARDMARKET_ESTIMATE",
                                        "reference_selection": None})
    assert priced["value_note"] is None and priced["pricing_status"] == "REFERENCE_ESTIMATE"


def test_only_a_guide_older_than_the_window_for_the_same_printing_is_read():
    source = Path(recognition.__file__).read_text(encoding="utf8")
    block = source[source.index("left join lateral (\n            select max(t.pricing_updated_at)"):]
    block = block[:block.index(") last_price on true")]
    assert "having max(t.pricing_updated_at)<now()-interval '7 days'" in block
    assert block.count("(reference.provider,reference.system_code,reference.language,reference.provider_id)") == 2
    assert "last_price.pricing_updated_at as last_price_at" in source


def test_the_scan_tile_shows_a_suggestions_value_and_labels_all_language_guides():
    js = (ROOT / "backend/app/static/scanner-flow.js").read_text(encoding="utf8")
    assert ': checkMatchText(item))' in js
    # Owner decision 19 Dec 2026: the figure and its date only; the source is never worded.
    assert "valueSourceWords" not in js and "Cardmarket guide" not in js
    assert 'return [money(amount), graded(item) ? "" : shortDate(picked.pricing_updated_at)]' in js
    assert 'selected(item)?.value_note || "No value yet for this exact card"' in js


def test_an_out_of_date_catalogue_price_is_named_by_its_source_and_date():
    # Video review 4 Dec: Home said "Out of date: £2.32" while the scan said "No value yet".
    note = _value_note({"market_value_minor": None, "source_kind": "CATALOGUE",
                        "last_catalogue_price_at": datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
                        "last_catalogue_price_method": "CATALOGUE_EBAY_V4"})
    assert note == ("No current price: the last price for this printing is from "
                    "1 Nov 2026, more than 7 days ago.")
    source = Path(recognition.__file__).read_text(encoding="utf8")
    block = source[source.index("left join lateral (\n            select s.evidence_checked_at"):]
    assert "s.evidence_checked_at<now()-interval '7 days'" in block[:1200]
    assert "s.grading_company is null and s.grade is null" in block[:1200]
