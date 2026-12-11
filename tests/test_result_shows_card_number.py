"""The result line shows the suggested card's own number (video review 4 Dec 2026).

The line under a suggested card paired its set with the number the reader
guessed: "BOOSTER PACK -REACH THE GOD- [FB12] · No. FB05-030" under a different
Vegeta, "No. P-159" under a P-007 picture, "No. OP??-04?". A wrong card looked right.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "backend" / "app" / "static" / "scanner-flow.js").read_text(encoding="utf-8")


def _helpers() -> str:
    start = JS.index("  const snapshot = candidate =>")
    end = JS.index("\n", JS.index("  const selected = item =>")) + 1
    first = JS[start:end] + "  const book = item => item.mode === \"COMIC\";\n"
    helpers = JS[JS.index("  const cardNumber = card =>"):JS.index("  const meta = item =>")]
    plain = JS[JS.index("  const plainIdentity = item =>"):JS.index("  // What the scan read, to start a search with")]
    # 7 Dec 2026: variants are shown through the display formatter (shownVariant); without it, raw.
    shown_start = JS.index("  const display = () =>")
    shown_end = JS.index("  };\n", JS.index("  const shownVariant = card =>")) + len("  };\n")
    return first + JS[shown_start:shown_end] + helpers + plain


def _run(expression: str):
    script = _helpers() + f"\nprocess.stdout.write(JSON.stringify({expression}));"
    return json.loads(subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True).stdout)


VEGETA = {"run": {"ai_observation": {"card_number": "FB05-030", "language": "English"}},
          "suggested": {"candidate_snapshot": {"name": "Vegeta", "set_name": "BOOSTER PACK -REACH THE GOD- [FB12]",
                                               "base_card_id": "FB12-020"}}}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_a_library_suggestion_shows_its_own_number_and_the_read_number_apart():
    assert _run(f"plainIdentity({json.dumps(VEGETA)})") == "BOOSTER PACK -REACH THE GOD- [FB12] · No. FB12-020"
    assert _run(f"readNumberNote({json.dumps(VEGETA)})") == "Read from your card: FB05-030"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_no_note_when_the_numbers_agree_padding_aside_and_the_read_number_when_nothing_is_suggested():
    same = {"run": {"ai_observation": {"card_number": "078/066"}},
            "suggested": {"candidate_snapshot": {"set_name": "Crimson Haze", "card_number": "078/66"}}}
    assert _run(f"readNumberNote({json.dumps(same)})") == ""
    nothing = {"run": {"ai_observation": {"card_number": "OP??-04?"}}}
    assert _run(f"plainIdentity({json.dumps(nothing)})") == "No. OP??-04?"
    assert _run(f"readNumberNote({json.dumps(nothing)})") == ""


def test_the_note_is_shown_on_the_result_and_in_the_list():
    # 11 Dec 2026: both places draw readNumberBlock: the note as before, or a confirmed one-character misread's fold.
    assert "const readBlock = edit.selected ? readNumberBlock(lead) : null;" in JS
    assert "if (readBlock) answer.append(readBlock);" in JS
    assert "const readBlock = readNumberBlock(item);" in JS and "if (readBlock) row.append(readBlock);" in JS
    block = JS[JS.index("  const readNumberBlock = item =>"):JS.index("  const meta = item =>")]
    assert 'node("p", "dr-scan-result-read", note)' in block
    meta = JS[JS.index("  const meta = item =>"):JS.index("  // CardSight stopgap")]
    assert "selected(item) ? cardNumber(card) : observed.card_number" in meta
