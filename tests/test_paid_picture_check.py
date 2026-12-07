"""The picture check on the paid answer (phone test 7 Dec 2026): version and card, order only, off by default."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from app import paid_picture_check as check

ROOT = Path(__file__).resolve().parents[1]
URL = "https://en.onepiece-cardgame.com/images/cardlist/card/"


def settings(on=True, margin=300):
    return SimpleNamespace(paid_picture_check_enabled=on, paid_picture_version_margin_bps=margin,
                           ocr_reader_url="https://reader.internal", ocr_reader_secret="k",
                           ocr_picture_margin_bps=800, ocr_picture_floor_bps=5000)


def row(rank, name, number, image, provider_id=None, **extra):
    snap = {"name": name, "card_number": number, "reference_image_url": image}
    return {"id": f"c{rank}", "rank": rank, "provider_id": provider_id, "hard_rejected": False,
            "candidate_snapshot": snap, **extra}


LUFFY = {"run": {"id": "run-luffy"}, "candidates": [
    row(1, "Monkey.D.Luffy", "OP10-111", URL + "OP10-111.png?251", "OP10-111"),
    row(2, "Monkey.D.Luffy", "OP10-111", "https://cardtrader.com/uploads/blueprints/image/323908/luffy.jpg", "323908"),
    row(3, "Monkey.D.Luffy (111) (Parallel)", "OP10-111", URL + "OP10-111_p1.png", "OP10-111_p1"),
    row(4, "Monkey.D.Luffy", "OP10-111", URL + "OP10-111_p1.png?", "OP10-111_p1"),
    row(5, "Kid", "OP14-013", URL + "OP14-013_p1.png?", "OP14-013_p1")]}


def fake(scores):
    calls = []

    async def pick(data, urls, settings):
        calls.append(list(urls))
        return {"scores": [{"index": i, **s} for i, s in enumerate(scores)]}
    return pick, calls


def run(result, pick, on=True, data=b"photo"):
    return asyncio.run(check.check(result, data, settings(on), pick=pick))


def first(result):
    return min(result["candidates"], key=lambda c: c["rank"])


def test_luffy_parallel_comes_first_when_its_art_leads_and_orb_agrees():
    group = check.versions(LUFFY["candidates"])
    assert [c["id"] for c in group] == ["c1", "c2", "c3"]          # one row per reference picture
    pick, calls = fake([{"art": 0.71, "whole": 0.8, "orb": 3}, {"art": 0.70, "whole": 0.8, "orb": 2},
                        {"art": 0.86, "whole": 0.9, "orb": 21}])
    out = run(LUFFY, pick)
    assert first(out)["id"] == "c3" and first(out)["picture_first"] is True
    assert out["picture_check"] == {"moved": True, "by": "VERSION", "references": 3, "candidate_id": "c3"}
    assert len(calls) == 1 and all(url.startswith("https://") for url in calls[0])


def test_a_close_art_lead_or_an_orb_disagreement_keeps_the_paid_order():
    for scores in ([{"art": 0.80, "orb": 3}, {"art": 0.70, "orb": 2}, {"art": 0.82, "orb": 21}],     # lead 0.02
                   [{"art": 0.70, "orb": 30}, {"art": 0.70, "orb": 2}, {"art": 0.86, "orb": 21}]):   # ORB picks 0
        out = run(LUFFY, fake(scores)[0])
        assert first(out)["id"] == "c1" and out["picture_check"]["moved"] is False
        assert out["picture_check"]["reason"] == "NOT_CLEAR"


def test_different_cards_follow_the_production_rule():
    piccolo = {"run": {"id": "run-p"}, "candidates": [
        row(1, "Pui Pui, Devious Disruptor", None, "https://bandai.example/BT9-073.png", "BT9-073"),
        row(2, "Piccolo, Fused With a Deity", None, "https://bandai.example/BT23-048.png", "BT23-048"),
        row(3, "Vegito, World's Strongest Candy", None, "https://bandai.example/BT6-037.png", "BT6-037")]}
    assert check.versions(piccolo["candidates"]) == []
    clear = [{"art": 0.40, "whole": 0.55, "orb": 1}, {"art": 0.62, "whole": 0.8, "orb": 25}, {"art": 0.30, "whole": 0.5, "orb": 0}]
    out = run(piccolo, fake(clear)[0])
    assert first(out)["id"] == "c2" and out["picture_check"]["by"] == "CARD"
    unclear = [{"art": 0.58, "whole": 0.7, "orb": 4}, {"art": 0.62, "whole": 0.8, "orb": 25}, {"art": 0.30, "whole": 0.5, "orb": 0}]
    out = run(piccolo, fake(unclear)[0])
    assert first(out)["id"] == "c1" and out["picture_check"]["reason"] == "NOT_CLEAR"


def test_off_by_default_no_photo_free_first_or_a_failure_change_nothing():
    pick, calls = fake([])
    assert run(LUFFY, pick, on=False) is LUFFY
    assert run(LUFFY, pick, data=None) is LUFFY
    shown = {**LUFFY, "free_reader": {"shown_first": True}}
    assert run(shown, pick) is shown and calls == []

    async def broken(data, urls, settings):
        raise RuntimeError("PICK_HTTP_503")
    out = run(LUFFY, broken)
    assert first(out)["id"] == "c1" and out["picture_check"] == {"moved": False, "by": "VERSION",
                                                                  "reason": "ERROR", "error": "PICK_HTTP_503"}

    async def slow(data, urls, settings):
        await asyncio.sleep(10)
    check_wait, check.PICK_WAIT_SECONDS = check.PICK_WAIT_SECONDS, 0.05
    try:
        assert run(LUFFY, slow)["picture_check"]["error"] == "TimeoutError"
    finally:
        check.PICK_WAIT_SECONDS = check_wait


def test_the_setting_is_off_and_the_hook_runs_after_the_free_reader():
    from app.settings import Settings
    fields = Settings.model_fields if hasattr(Settings, "model_fields") else Settings.__dataclass_fields__
    assert "paid_picture_check_enabled" in fields
    source = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert '_boolean("TCG_PAID_PICTURE_CHECK_ENABLED", False)' in source
    recognition = (ROOT / "backend/app/recognition.py").read_text(encoding="utf-8")
    assert recognition.index("free_first.apply(result, record, settings)") < recognition.index("paid_picture_check.check(")
