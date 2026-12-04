"""Video review 4 Dec: switching grader (PSA to ACE) wiped the typed certificate. It is kept."""
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "backend/app/static/scanner-flow.js").read_text(encoding="utf-8")


def _choose_grader() -> str:
    start = SOURCE.index("chooseGrader(company) {")
    return SOURCE[start:SOURCE.index("this.renderDetails();", start)]


def test_switching_grader_keeps_the_certificate():
    body = _choose_grader()
    assert 'edit.certificate_number = ""' not in body
    assert "edit.slab = null" in body
    assert 'edit.grade = ""' in body
