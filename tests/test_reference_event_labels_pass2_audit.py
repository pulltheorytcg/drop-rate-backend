"""Event labels, 5 Dec 2026: pass-2 winner rows, the founder check, and the participation audit."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "database/migrations/20261205170000_reference_card_event_labels.sql"
FIX = ROOT / "database/migrations/20261205200000_reference_event_labels_pass2_and_audit.sql"
DELETED = {"OP07-021_p6", "OP07-047_p3", "OP09-106_p2", "OP09-106_p5", "OP10-033_p1", "P-078_p4", "P-089_p1"}


def _allowed(column: str) -> set[str]:
    found = re.search(rf"check \({column} in \(([^)]*)\)\)", TABLE.read_text(encoding="utf-8"))
    assert found, column
    return set(re.findall(r"'([^']+)'", found.group(1)))


def test_only_three_rows_are_added_and_every_value_passes_the_tables_checks():
    sql = FIX.read_text(encoding="utf-8")
    rows = re.findall(r"\('([^']+)', '(English|Japanese)', '([A-Z]+)', '([^']+)', '([A-Z_]+)'\)", sql)
    assert {(r[0], r[2], r[4]) for r in rows} == {("OP05-037_p2", "WINNER", "OFFICIAL_PICTURE_OCR"),
                                                  ("ST10-008_p2", "WINNER", "OFFICIAL_PICTURE_OCR"),
                                                  ("EB01-003_p3", "FINALIST", "FOUNDER")}
    assert {r[4] for r in rows} <= _allowed("source") and {r[2] for r in rows} <= _allowed("event_role")
    assert "PARTICIPATION'," not in sql.split("insert into")[1]          # no new participation rows
    assert "on conflict (provider, system_code, language, provider_id) do nothing" in sql


def test_the_delete_touches_only_the_seven_ocr_participation_rows_found_wrong_by_eye():
    sql = FIX.read_text(encoding="utf-8")
    delete = sql.split("\ndelete from tcg.reference_card_event_labels")[-1].split(";")[0]
    assert set(re.findall(r"'([A-Z0-9]+-\d+_p\d+)'", delete)) == DELETED
    assert "source = 'OFFICIAL_PICTURE_OCR' and event_role = 'PARTICIPATION'" in delete
    assert "language = 'English'" in delete
    assert "\nbegin;\n" in sql and sql.rstrip().endswith("commit;")
    assert "to_regclass('tcg.reference_card_event_labels') is null" in sql
