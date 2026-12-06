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
    # 6 Dec 2026: notes is NOT NULL (default ''); None here failed every unsigned scan save from 5 Dec.
    assert 'SCAN_SIGNED_NOTE if signed else ""' in SOURCE and "SCAN_SIGNED_NOTE if signed else None" not in SOURCE
    payload = api._owner_scan_inventory_payload({"notes": api.SCAN_SIGNED_NOTE}, {}, replayed=False)
    assert payload["inventory"]["signed_seen_by_scan"] is True
    assert api._owner_scan_inventory_payload({}, {}, replayed=False)["inventory"]["signed_seen_by_scan"] is False


def test_no_scan_save_writes_a_null_note():
    """Every insert into tcg.inventory_items gives notes a string (the column is NOT NULL, default '')."""
    import re
    for path in Path(api.__file__).parent.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"insert into tcg\.inventory_items\(", text):
            window = text[match.start():match.start() + 3000]
            assert "else None" not in window.split("if inventory is None")[0].split("created += 1")[0], \
                f"{path.name}: an inventory insert may pass None (notes is NOT NULL)"
    fixture = (Path(__file__).parent / "owner_auto_import_postgres.py").read_text(encoding="utf-8")
    assert "notes text not null default ''" in fixture      # the CI schema now matches production
