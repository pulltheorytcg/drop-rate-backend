"""A weak first suggestion is said plainly (video review 4 Dec 2026).

Measured on the 82 judged runs of 4 Dec: a first suggestion from the card
library, or with a number other than the one read, caught 14 of the 15 wrong
first suggestions (and 15 of 67 right ones). The engine's art-treatment flag
caught 7 of 15 and was on 42 of 67 right ones, so it is not used.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "backend" / "app" / "static" / "scanner-flow.js").read_text(encoding="utf-8")


def _doubts(item: dict) -> list[str]:
    body = JS[JS.index("  const doubtNumberKey = "):JS.index("  // Set, number, language and version as a seller reads them.")]
    # 11 Dec 2026: the number doubt also asks the shared read-number helpers (a confirmed one-character misread).
    helpers = JS[JS.index("  const cardNumber = card =>"):JS.index("  const meta = item =>")]
    script = ("const snapshot = c => (c && c.candidate_snapshot) || c || {}; const book = () => false;"
              "const graded = () => false;\n" + helpers + body
              + f"\nconst item = {json.dumps(item)};"
              + "\nprocess.stdout.write(JSON.stringify(suggestionDoubts(item, item.suggested)));")
    return json.loads(subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True).stdout)


node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")


@node
def test_tonights_p159_luffy_is_flagged_for_library_and_number():
    item = {"status": "unresolved", "run": {"ai_observation": {"card_number": "P-159", "image_quality": "GOOD"}},
            "suggested": {"source_kind": "PROVIDER", "catalogue_id": None, "candidate_snapshot": {"base_card_id": "P-007"}}}
    assert _doubts(item) == ["it comes from our card library, not a checked catalogue card",
                             "its number (P-007) is not the number read from your card (P-159)"]


@node
def test_a_checked_catalogue_card_with_the_read_number_raises_nothing():
    item = {"status": "unresolved", "run": {"ai_observation": {"card_number": "078/066", "image_quality": "FAIR"}},
            "suggested": {"source_kind": "CATALOGUE", "catalogue_id": "x", "candidate_snapshot": {"card_number": "078/66"}}}
    assert _doubts(item) == []


@node
def test_a_poor_photo_is_said_plainly():
    item = {"status": "unresolved", "run": {"ai_observation": {"card_number": "", "image_quality": "POOR"}},
            "suggested": {"source_kind": "CATALOGUE", "catalogue_id": "x", "candidate_snapshot": {"card_number": "P-114"}}}
    assert _doubts(item) == ["your photo was unclear, so a retake may read it better"]


def test_the_warning_is_shown_under_the_question_and_the_next_choices_are_always_listed():
    assert 'node("p", "dr-scan-doubt", "Check this one: "' in JS
    assert "const doubtful = Boolean(suggestionDoubts(item, item.suggested).length) && !item.selected;" in JS
    assert "ART_TREATMENT_CONFLICT" not in JS[JS.index("  const suggestionDoubts = "):JS.index("  // Set, number, language")]
