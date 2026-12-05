"""The guarded fill of event labels from the 5 Dec 2026 picture dry run (56 positive labels only)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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
    assert "join tcg.reference_cards r" in sql and "'ocr_dry_run_20261205'" in sql
    assert "\nbegin;\n" in sql and sql.rstrip().endswith("commit;")
    assert "delete from tcg.reference_card_event_labels where source = 'ocr_dry_run_20261205'" in sql
