"""Price wording on the scan result (video review 4 Dec 2026).

* Kyros, Basil Hawkins, Rebecca, Uta and Kaio-Ken showed "Estimate: £…" and, lower
  down, "There is no value for this exact printing yet".
* A wrong card's price was shown with confidence: Black Maria £0.08 for a DON!! card.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "backend" / "app" / "static" / "scanner-flow.js").read_text(encoding="utf-8")


def _withheld(item: dict) -> bool:
    body = JS[JS.index("  const nameKey = "):JS.index("  const WITHHELD_PRICE = ")]
    script = ("const snapshot = c => (c && c.candidate_snapshot) || c || {}; const selected = i => i.selected || i.suggested;"
              "const graded = () => false; const book = () => false;"
              "const valueOf = i => snapshot(selected(i)).market_value_minor ?? null;"
              "const figureOf = i => (selected(i) || {}).drop_rate_estimate || null;\n" + body
              + f"\nprocess.stdout.write(JSON.stringify(priceWithheld({json.dumps(item)})));")
    return json.loads(subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True).stdout)


node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")


@node
def test_a_suggestion_named_otherwise_than_the_card_shows_no_price_until_confirmed():
    don = {"status": "unresolved", "run": {"ai_observation": {"name_guess": "DON!!", "name_english_guess": "DON!!"}},
           "suggested": {"candidate_snapshot": {"name": "ブラックマリア", "market_value_minor": 8}}}
    assert _withheld(don) is True
    # With no price to show, the plain "no value" reason stays (nothing is withheld).
    unpriced = {**don, "suggested": {"candidate_snapshot": {"name": "ブラックマリア"}}}
    assert _withheld(unpriced) is False
    assert _withheld({**don, "status": "matched"}) is False          # the seller chose it
    # 19 Dec 2026: a Drop Rate figure is a shown price too, so it is held back the same way.
    estimated = {**don, "suggested": {"candidate_snapshot": {"name": "ブラックマリア"},
                                      "drop_rate_estimate": {"estimate_minor": 8}}}
    assert _withheld(estimated) is True


@node
def test_names_that_agree_keep_their_price_in_any_script():
    eevee = {"status": "unresolved", "run": {"ai_observation": {"name_guess": "イーブイ", "name_english_guess": "Eevee"}},
             "suggested": {"candidate_snapshot": {"name": "Eevee", "market_value_minor": 120}}}
    luffy = {"status": "unresolved", "run": {"ai_observation": {"name_guess": "Monkey.D.Luffy"}},
             "suggested": {"candidate_snapshot": {"name": "Monkey.D.Luffy (109)", "market_value_minor": 50}}}
    assert _withheld(eevee) is False and _withheld(luffy) is False


def test_no_value_note_never_sits_under_a_shown_estimate_and_uses_one_phrase():
    assert "const estimateShown = (!isGraded && edit.selected?.shared_price" in JS
    assert '|| Boolean(figureOf(candidateItem));' in JS      # a Drop Rate figure is a shown value too
    assert "marketValue == null && !estimateShown && !priceWithheld(candidateItem)" in JS
    assert "There is no value for this exact printing yet" not in JS
    assert JS.count("No value yet for this exact card") == 2
