"""Recall step 2 in the free reader (Plan 25, 6 Dec 2026): the picture as second signal, shadow only, off by default."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib.util
import io
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image

from app import free_number_reader as fr
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "ocr_reader"))
spec = importlib.util.spec_from_file_location("ocr_reader_service", ROOT / "tools/ocr_reader/ocr_reader_service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)
import picture_pick  # noqa: E402

KEY = "k" * 40
REFS = [{"provider_id": "P-040", "name": "Kaido", "card_number": "P-040", "language": "Japanese", "image_url": "https://x/a"},
        {"provider_id": "428901:P-040.png", "name": "Piccolo, The Strategist", "card_number": "P-040", "language": "English",
         "image_url": "https://x/b"}]
VERSIONS = [REFS[0], {**REFS[0], "provider_id": "P-040_p1", "image_url": "https://x/c"}]


def test_it_is_off_by_default_with_thresholds_from_the_replay():
    import dataclasses
    defaults = {f.name: f.default for f in dataclasses.fields(Settings)}
    assert defaults["ocr_picture_signal_enabled"] is False and defaults["ocr_picture_margin_bps"] == 800
    assert fr.number_forms("019/064")[:1] == ["019/064"] and "19/64" in fr.number_forms("019/064")
    assert fr.number_forms("p-040") == ["P-040"]


def test_verdict_one_card_needs_the_floor_several_need_a_lead():
    one = fr.picture_verdict({"scores": [{"index": 0, "whole": 0.74, "art": 0.6}]}, REFS[:1], margin=0.08, floor=0.7)
    assert one["picture_accepts"] and one["picture_pick"]["provider_id"] == "P-040" and one["picture_margin"] is None
    low = fr.picture_verdict({"scores": [{"index": 0, "whole": 0.65, "art": 0.6}]}, REFS[:1], margin=0.08, floor=0.7)
    assert not low["picture_accepts"]
    two = {"scores": [{"index": 0, "whole": 0.8, "art": 0.71, "orb": 4}, {"index": 1, "whole": 0.82, "art": 0.80, "orb": 31}]}
    clear = fr.picture_verdict(two, REFS, margin=0.08, floor=0.7)
    assert clear["picture_accepts"] and clear["picture_pick"]["provider_id"] == "428901:P-040.png"
    assert clear["picture_margin"] == 0.09 and clear["picture_rule"] == "distinct_orb" and clear["picture_orb_agrees"]
    assert not fr.picture_verdict(two, REFS, margin=0.10, floor=0.7)["picture_accepts"]


def test_distinct_orb_never_chooses_between_versions_and_needs_orb_to_agree():
    """Replay 7 Dec 2026: "distinct + ORB" was the only rule with no held-out wrong accepts (14 of 14)."""
    two = {"scores": [{"index": 0, "whole": 0.8, "art": 0.71, "orb": 4}, {"index": 1, "whole": 0.82, "art": 0.80, "orb": 31}]}
    versions = fr.picture_verdict(two, VERSIONS, margin=0.08, floor=0.7)
    assert not versions["picture_accepts"] and versions["picture_top2_same_card"]
    orb_disagrees = {"scores": [{**two["scores"][0], "orb": 40}, two["scores"][1]]}
    out = fr.picture_verdict(orb_disagrees, REFS, margin=0.08, floor=0.7)
    assert not out["picture_accepts"] and out["picture_orb_agrees"] is False
    no_orb = {"scores": [{**s, "orb": 0} for s in two["scores"]]}
    assert not fr.picture_verdict(no_orb, REFS, margin=0.08, floor=0.7)["picture_accepts"]
    broken = {"scores": [{"index": 0, "error": "NOT_FETCHED"}, {"index": 9, "whole": 1, "art": 1}]}
    assert fr.picture_verdict(broken, REFS, margin=0.08, floor=0.7) == {
        "picture_references": 0, "picture_accepts": False, "picture_pick": None}


class Connection:
    async def fetch(self, sql, forms):
        assert sql is fr.REFS_SQL and forms == ["P-040"]
        return REFS


@contextlib.asynccontextmanager
async def connect():
    yield Connection()


SETTINGS = SimpleNamespace(ocr_picture_signal_enabled=True, ocr_picture_margin_bps=800, ocr_picture_floor_bps=7000,
                           ocr_reader_url="http://reader.internal", ocr_reader_secret=KEY)
SILENT = {"snapped_number": "P-040", "would_accept": False, "silence_cause": "NO_SECOND_SIGNAL"}


def test_the_picture_answers_when_the_name_did_not(monkeypatch):
    async def fake_pick(data, urls, settings):
        assert urls == ["https://x/a", "https://x/b"]
        return {"scores": [{"index": 0, "whole": 0.9, "art": 0.88, "orb": 40}, {"index": 1, "whole": 0.7, "art": 0.6, "orb": 3}]}
    monkeypatch.setattr(fr, "_pick", fake_pick)
    out = asyncio.run(fr.add_picture_signal(dict(SILENT), b"jpeg", connect, SETTINGS))
    assert out["would_accept"] and out["accepted_by"] == "PICTURE" and out["silence_cause"] is None
    assert out["picture_pick"]["provider_id"] == "P-040"
    named = asyncio.run(fr.add_picture_signal({**SILENT, "would_accept": True, "silence_cause": None}, b"j", connect, SETTINGS))
    assert named["accepted_by"] == "NAME"


def test_off_no_number_or_a_failure_leaves_the_record_alone(monkeypatch):
    off = SimpleNamespace(**{**vars(SETTINGS), "ocr_picture_signal_enabled": False})
    assert asyncio.run(fr.add_picture_signal(dict(SILENT), b"j", connect, off)) == SILENT
    no_number = {"snapped_number": None, "would_accept": False}
    assert asyncio.run(fr.add_picture_signal(dict(no_number), b"j", connect, SETTINGS)) == no_number
    async def down(*_):
        raise RuntimeError("PICK_HTTP_503")
    monkeypatch.setattr(fr, "_pick", down)
    out = asyncio.run(fr.add_picture_signal(dict(SILENT), b"j", connect, SETTINGS))
    assert out["picture_error"] == "PICK_HTTP_503" and out["would_accept"] is False


def _jpeg(size=(700, 1000)):
    buffer = io.BytesIO(); Image.new("RGB", size, (200, 30, 30)).save(buffer, "JPEG"); return buffer.getvalue()


def test_reader_pick_needs_the_key_and_good_references():
    body = {"image_b64": base64.b64encode(_jpeg()).decode(), "fill": 0.86, "reference_urls": ["https://x/a"]}
    assert service.handle_pick(body, "wrong", KEY)[0] == 401
    assert service.handle_pick({**body, "reference_urls": []}, KEY, KEY)[0] == 400
    assert service.handle_pick({**body, "fill": 2}, KEY, KEY)[0] == 400
    seen = {}
    status, reply = service.handle_pick(body, KEY, KEY, pick_fn=lambda card, urls: seen.update(size=card.size, urls=urls) or {"scores": []})
    assert status == 200 and seen["urls"] == ["https://x/a"] and seen["size"] == (602, 840)   # the guide's card


def test_pick_scores_each_picture_and_skips_what_could_not_be_fetched():
    def embed(image, model=None):
        v = np.asarray(image.convert("RGB").resize((4, 4)), np.float32).mean(axis=(0, 1)) + 1
        return v / np.linalg.norm(v)
    def png(colour):
        b = io.BytesIO(); Image.new("RGB", (63, 88), colour).save(b, "PNG"); return b.getvalue()
    blobs = {"https://x/red": png((210, 20, 20)), "https://x/blue": png((20, 20, 210)), "https://x/bad": b"not a picture"}
    out = picture_pick.pick(Image.new("RGB", (63, 88), (200, 30, 25)), ["https://x/red", "https://x/blue", "https://x/none", "https://x/bad"],
                            embed_fn=embed, fetch_fn=blobs.get, orb_fn=lambda picture: 7)
    scores = out["scores"]
    assert scores[0]["whole"] > scores[1]["whole"] and scores[2] == {"index": 2, "error": "NOT_FETCHED"}
    assert scores[3] == {"index": 3, "error": "BAD_PICTURE"}
    assert picture_pick.fetch("http://plain.example/x.png") is None                      # https only


def test_with_the_exact_number_switch_a_one_character_snap_is_not_confirmed_by_the_picture(monkeypatch):
    """12 Dec 2026 (bench b05e769, run 9455f753): BT13-126 read as BT13-125 (snapped one character) and the picture
    accepted the misread card. TCG_FREE_FIRST_PICTURE_EXACT_NUMBER (off by default) keeps such a scan with the paid
    answer; an exact read still answers."""
    async def fake_pick(data, urls, settings):
        return {"scores": [{"index": 0, "whole": 0.9, "art": 0.88, "orb": 40}, {"index": 1, "whole": 0.7, "art": 0.6, "orb": 3}]}
    monkeypatch.setattr(fr, "_pick", fake_pick)
    exact_on = SimpleNamespace(**{**vars(SETTINGS), "ocr_picture_exact_number": True})
    snapped = asyncio.run(fr.add_picture_signal({**SILENT, "snap_distance": 1}, b"j", connect, exact_on))
    assert not snapped["would_accept"] and snapped.get("accepted_by") is None
    assert snapped["silence_cause"] == "PICTURE_NUMBER_NOT_EXACT"
    exact = asyncio.run(fr.add_picture_signal({**SILENT, "snap_distance": 0}, b"j", connect, exact_on))
    assert exact["would_accept"] and exact["accepted_by"] == "PICTURE"
    off = asyncio.run(fr.add_picture_signal({**SILENT, "snap_distance": 1}, b"j", connect, SETTINGS))
    assert off["would_accept"] and off["accepted_by"] == "PICTURE", "off by default: unchanged"
    from app.settings import Settings
    assert Settings.__dataclass_fields__["ocr_picture_exact_number"].default is False


def test_confusable_neighbours_vary_the_card_digits_only():
    n = fr.confusable_neighbours("BT13-125")
    assert "BT13-126" in n and "BT13-128" in n and "BT13-123" in n and "BT13-125" not in n
    assert all(x.startswith("BT13-") for x in n), "the set code is never varied"
    assert "058/102" not in fr.confusable_neighbours("058/102") and "068/102" in fr.confusable_neighbours("058/102")
    assert all(x.endswith("/102") for x in fr.confusable_neighbours("058/102"))


def test_with_the_neighbour_check_the_picture_must_beat_the_look_alike_digit_cards(monkeypatch):
    """Scoring 2's dev run (9455f753): "BT13-125" was read EXACTLY (a misread 6), one card has that number (Bardock),
    and the picture cleared the one-card floor. With TCG_FREE_FIRST_PICTURE_NEIGHBOURS the picture is asked again over
    BT13-125 and its neighbours (BT13-126 Goku ...); it answers only if BT13-125 still wins."""
    bardock = [{"card_number": "BT13-125", "name": "Bardock", "provider_id": "125", "image_url": "https://x/125"}]
    goku = {"card_number": "BT13-126", "name": "Son Goku", "provider_id": "126", "image_url": "https://x/126"}

    class C:
        async def fetch(self, sql, forms):
            return bardock if "BT13-125" in forms else [goku]

    @contextlib.asynccontextmanager
    async def conn():
        yield C()

    async def pick_goku_wins(data, urls, settings):
        if len(urls) == 1:
            return {"scores": [{"index": 0, "whole": 0.8, "art": 0.7, "orb": 10}]}          # one card: clears the floor
        return {"scores": [{"index": 0, "whole": 0.8, "art": 0.70, "orb": 2},
                           {"index": 1, "whole": 0.9, "art": 0.85, "orb": 30}]}               # the neighbour Goku wins
    monkeypatch.setattr(fr, "_pick", pick_goku_wins)
    on = SimpleNamespace(**{**vars(SETTINGS), "ocr_picture_neighbour_check": True})
    record = {"snapped_number": "BT13-125", "would_accept": False, "silence_cause": "NO_SECOND_SIGNAL", "snap_distance": 0}
    out = asyncio.run(fr.add_picture_signal(dict(record), b"j", conn, on))
    assert not out.get("would_accept") and out["silence_cause"] == "PICTURE_NEIGHBOUR_NOT_BEATEN"
    assert out["picture_neighbour_pick"] == "BT13-126"
    off = asyncio.run(fr.add_picture_signal(dict(record), b"j", conn, SETTINGS))
    assert off["would_accept"] and off["accepted_by"] == "PICTURE", "off by default: unchanged"

    async def pick_bardock_wins(data, urls, settings):
        if len(urls) == 1:
            return {"scores": [{"index": 0, "whole": 0.9, "art": 0.9, "orb": 30}]}
        return {"scores": [{"index": 0, "whole": 0.9, "art": 0.9, "orb": 30},
                           {"index": 1, "whole": 0.6, "art": 0.5, "orb": 1}]}
    monkeypatch.setattr(fr, "_pick", pick_bardock_wins)
    kept = asyncio.run(fr.add_picture_signal(dict(record), b"j", conn, on))
    assert kept["would_accept"] and kept["accepted_by"] == "PICTURE" and kept["picture_neighbours"] == 1

    async def broken(data, urls, settings):
        if len(urls) == 1:
            return {"scores": [{"index": 0, "whole": 0.9, "art": 0.9, "orb": 30}]}
        raise RuntimeError("down")
    monkeypatch.setattr(fr, "_pick", broken)
    failed = asyncio.run(fr.add_picture_signal(dict(record), b"j", conn, on))
    assert not failed.get("would_accept") and failed["picture_neighbour_error"] == "RuntimeError"
