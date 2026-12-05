"""The guarded fill of event labels from the 5 Dec 2026 picture dry run (56 positive labels only)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "database/migrations/20261205170000_reference_card_event_labels.sql"
FILL = ROOT / "database/migrations/20261205190000_reference_event_labels_fill_ocr_dry_run.sql"


def test_the_fill_writes_only_the_56_positive_labels_and_never_overwrites():
    sql = FILL.read_text(encoding="utf-8")
    rows = re.findall(r"\('([^']+)', '(English|Japanese)', '([A-Z]+)', '([^']+)'\)", sql)
    assert len(rows) == 56 and len({(r[0], r[1]) for r in rows}) == 56
    roles = [r[2] for r in rows]
    assert (roles.count("PARTICIPATION"), roles.count("CHAMPION"), roles.count("FINALIST"),
            roles.count("WINNER")) == (33, 13, 5, 5)
    assert all(role in {"PARTICIPATION", "FINALIST", "CHAMPION", "TOP", "JUDGE", "WINNER"} for role in roles)
    assert "NO_EVENT_TEXT" not in sql.split("begin;")[1]
    assert "on conflict (provider, system_code, language, provider_id) do nothing" in sql
    assert "to_regclass('tcg.reference_card_event_labels') is null" in sql
    assert "join tcg.reference_cards r" in sql and "p.event_role, p.label, 'OFFICIAL_PICTURE_OCR'" in sql
    assert "\nbegin;\n" in sql and sql.rstrip().endswith("commit;")
    assert "delete from tcg.reference_card_event_labels where source = 'OFFICIAL_PICTURE_OCR'" in sql


def _allowed(column: str) -> set[str]:
    """The values the table's check constraint allows for one column, read from its create table."""
    sql = TABLE.read_text(encoding="utf-8")
    found = re.search(rf"check \({column} in \(([^)]*)\)\)", sql)
    assert found, column
    return set(re.findall(r"'([^']+)'", found.group(1)))


def test_every_value_the_fill_writes_passes_the_tables_checks():
    # 5 Dec 2026: the first gate run of the fill failed on the source check ('ocr_dry_run_...'
    # is not allowed) although this file's own tests passed. Check the fill against the table.
    sql = FILL.read_text(encoding="utf-8")
    sources = set(re.findall(r"p\.event_role, p\.label, '([^']+)'", sql))
    assert sources and sources <= _allowed("source"), (sources, _allowed("source"))
    roles = {r for r in re.findall(r"\('[^']+', '(?:English|Japanese)', '([A-Z]+)', '[^']+'\)", sql)}
    assert roles <= _allowed("event_role")
    labels = re.findall(r"\('[^']+', '(?:English|Japanese)', '[A-Z]+', '([^']+)'\)", sql)
    assert all(2 <= len(label) <= 80 for label in labels)
