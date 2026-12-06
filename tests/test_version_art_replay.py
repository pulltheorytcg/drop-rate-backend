"""READ-ONLY version-by-picture replay (Plan 25 (f), 6 Dec 2026): pure parts and the read-only guarantee."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, FOLDER / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


replay = _load("version_art_replay")
job = _load("picture_benchmark_readonly")

ANSWER = {"selected_catalogue_id": "cat-1", "answer_number": "OP05-119", "answer_printing": "p-2",
          "answer_provider_ids": ["lib-9"], "system_code": "ONE_PIECE"}


def test_queries_only_read():
    from app.recognition_label_policy import training_label_sql
    answers_sql = replay.ANSWERS_SQL.replace("{label_filter}", training_label_sql("a", run_column="a.run_id"))
    assert "{label_filter}" not in answers_sql
    assert job.statements_are_reads([answers_sql, replay.CANDIDATES_SQL])


def test_number_key_ignores_case_spacing_and_leading_zeros():
    assert replay.number_key("op05-119") == replay.number_key("OP5 119")
    assert replay.number_key("058/102") == replay.number_key("58/102")
    assert replay.number_key("58") != replay.number_key("58/102")


def test_versions_of_keeps_same_number_with_one_https_picture_each():
    rows = [
        {"rank": 1, "number": "OP05-119", "image_url": "https://x/a.png"},
        {"rank": 2, "number": "OP05-119", "image_url": "https://x/a.png"},   # same picture twice
        {"rank": 3, "number": "OP05-120", "image_url": "https://x/b.png"},   # other number
        {"rank": 4, "number": "op05-119", "image_url": "http://x/c.png"},    # not https
        {"rank": 5, "number": "OP05-119", "image_url": "https://x/d.png"},
    ]
    assert [r["rank"] for r in replay.versions_of(ANSWER, rows)] == [1, 5]


def test_is_truth_matches_catalogue_printing_or_mapped_library_card():
    assert replay.is_truth({"catalogue_id": "cat-1"}, ANSWER)
    assert replay.is_truth({"provider_id": "p-2"}, ANSWER)
    assert replay.is_truth({"provider_id": "lib-9"}, ANSWER)
    assert not replay.is_truth({"catalogue_id": "cat-2", "provider_id": "lib-8"}, ANSWER)
    assert not replay.is_truth({"provider_id": ""}, {**ANSWER, "answer_printing": ""})


def test_pick_returns_best_and_margin():
    assert replay.pick({}) == (None, None)
    assert replay.pick({0: 0.5}) == (0, None)
    best, margin = replay.pick({0: 0.70, 1: 0.74, 2: 0.60})
    assert best == 1 and abs(margin - 0.04) < 1e-9
    assert replay.pick({0: 0.7, 1: 0.7})[0] == 0      # a tie keeps the stored order


def test_art_crop_cuts_the_art_box():
    crop = replay.art_crop(Image.new("RGB", (100, 200)))
    assert crop.size == (84, 90)


def test_summarise_counts_fixes_breaks_and_sure_margins():
    results = [
        {"system_code": "ONE_PIECE", "versions": 2, "truth_positions": [1], "current": 0, "whole": 1, "art": 1,
         "orb": 0, "whole_margin": 0.01, "art_margin": 0.06},
        {"system_code": "ONE_PIECE", "versions": 3, "truth_positions": [0], "current": 0, "whole": 0, "art": 2,
         "orb": 0, "whole_margin": 0.04, "art_margin": 0.005},
        {"system_code": "POKEMON", "versions": 2, "truth_positions": [0], "current": 0, "whole": 0, "art": 0,
         "orb": 1, "whole_margin": None, "art_margin": 0.02},
        {"system_code": "POKEMON", "versions": 2, "truth_positions": [], "current": 0},   # not measured
    ]
    out = replay.summarise(results)
    assert out["photos_measured"] == 3
    assert out["right_first"] == {"current": 2, "whole": 3, "art": 2, "orb": 1}
    assert out["art_fixes_current"] == 1 and out["art_breaks_current"] == 1
    assert out["sure"]["art_margin_0.02"] == {"photos": 2, "right": 2, "current_right_on_same": 1}
    assert out["sure"]["art_margin_0.05"] == {"photos": 1, "right": 1, "current_right_on_same": 0}
    assert out["by_game"]["ONE_PIECE"]["photos"] == 2 and out["by_game"]["POKEMON"]["orb_right"] == 0
    assert replay.summarise([])["photos_measured"] == 0


def test_mode_is_wired_into_the_benchmark_job():
    text = (FOLDER / "picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert '"VERSION_ART_REPLAY"' in text and "version_art_replay.run(" in text
