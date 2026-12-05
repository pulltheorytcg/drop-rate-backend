"""The saved answer says what the seller saw and picked (video review 4 Dec 2026).

Picking the second suggestion was saved as "confirmed top" (Sabo, Zoro): the
engine's own top was shown second. CONFIRMED_TOP now means the card shown first.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "backend" / "app" / "static" / "scanner-flow.js").read_text(encoding="utf-8")


def _pick(item: dict, index: int, *, search: bool = False) -> dict:
    body = JS[JS.index("  const shownPosition = "):JS.index("  const pickKey = ")]
    script = ("const usableRun = item => Boolean(item.run && item.run.id); const failedRun = () => false;"
              "const autoAccepted = () => false;\n" + body
              + f"\nconst item = {json.dumps(item)};"
              + f"\nprocess.stdout.write(JSON.stringify(pickBody(item, item.candidates[{index}], {json.dumps(search)}, {json.dumps(search)})));")
    return json.loads(subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True).stdout)


# Tonight's Sabo: the Parallel shown first, the engine's top (the base) second.
SABO = {"run": {"id": "run", "top_catalogue_id": "sabo-base"},
        "candidates": [{"id": "c1", "catalogue_id": "sabo-parallel"}, {"id": "c2", "catalogue_id": "sabo-base"}]}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_picking_the_second_card_is_recorded_as_a_correction_with_its_position():
    assert _pick(SABO, 1) == {"outcome": "CORRECTED_TO_CANDIDATE", "selected_catalogue_id": "sabo-base",
                              "notes": "chosen from scan suggestions (option 2)"}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_the_card_shown_first_and_the_engines_top_is_still_confirmed_top():
    first = {"run": {"id": "run", "top_catalogue_id": "a"},
             "candidates": [{"id": "c1", "catalogue_id": "a"}, {"id": "c2", "catalogue_id": "b"}]}
    assert _pick(first, 0) == {"outcome": "CONFIRMED_TOP", "selected_catalogue_id": "a",
                               "notes": "chosen from scan suggestions"}
    assert _pick(first, 1)["notes"] == "chosen from scan suggestions (option 2)"
    assert _pick(first, 1, search=True) == {"outcome": "CORRECTED_BY_SEARCH", "selected_catalogue_id": "b",
                                            "notes": "chosen from search"}
