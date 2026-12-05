"""Video review 4 Dec: a signature the scan saw is kept on the saved item."""
from pathlib import Path

from app import owner_portal_api as api

SOURCE = Path(api.__file__).read_text(encoding="utf-8")


def test_signature_flag_is_read_from_the_run():
    assert api._scan_saw_signature(["SIGNED_MARKER", "PRINTING_FROM_DESCRIPTION"])
    assert api._scan_saw_signature('["SIGNED_MARKER"]')
    assert not api._scan_saw_signature(["PRINTING_FROM_DESCRIPTION"])
    assert not api._scan_saw_signature(None) and not api._scan_saw_signature("not json")


def test_seller_intake_saves_the_signature_note_and_returns_it():
    assert "r.risk_flags" in SOURCE
    assert 'source_record["signed_seen_by_scan"] = True' in SOURCE
    assert "SCAN_SIGNED_NOTE if signed else None" in SOURCE
    payload = api._owner_scan_inventory_payload({"notes": api.SCAN_SIGNED_NOTE}, {}, replayed=False)
    assert payload["inventory"]["signed_seen_by_scan"] is True
    assert api._owner_scan_inventory_payload({}, {}, replayed=False)["inventory"]["signed_seen_by_scan"] is False
