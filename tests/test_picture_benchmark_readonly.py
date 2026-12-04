"""READ-ONLY picture benchmark job (Plan 25, 4 Dec 2026): pure parts and the read-only guarantees.

OpenCV and onnxruntime are not in the API image; the job's own image runs ``--self-test`` in
.github/workflows/picture-benchmark-image.yml.
"""
from __future__ import annotations

import importlib.util
import math
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
JOB = ROOT / "tools" / "picture_benchmark_readonly" / "picture_benchmark_readonly.py"
spec = importlib.util.spec_from_file_location("picture_benchmark_readonly", JOB)
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)


def test_every_statement_is_a_read_and_the_guard_catches_writes():
    assert job.statements_are_reads([job.READ_SQL["own_owners"], job.READ_SQL["references"], job.READ_SQL["labels"]])
    assert not job.statements_are_reads(["insert into tcg.x values (1)"])
    assert not job.statements_are_reads(["select 1; delete from tcg.x"])
    assert not job.statements_are_reads(["with x as (select 1) update tcg.y set a=1"])
    assert job.READ_SQL["photos"] == "select * from tcg.benchmark_kept_photos($1::uuid[])"


def test_the_job_has_no_write_option_and_never_imports_heavy_libraries_at_load():
    source = JOB.read_text(encoding="utf-8")
    assert "--apply" not in source and "--write" not in source
    for heavy in ("import cv2", "import onnxruntime", "import pytesseract", "from rapidocr_onnxruntime"):
        assert all(line.startswith("    ") for line in source.splitlines() if heavy in line)


def test_the_api_image_never_carries_the_benchmark_libraries():
    api = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "opencv" not in api and "onnxruntime" not in api
    bench = (ROOT / "requirements-benchmark.txt").read_text(encoding="utf-8")
    assert "-r requirements.txt" in bench and "opencv-python-headless==" in bench and "onnxruntime==" in bench
    dockerfile = (ROOT / "Dockerfile.picture-benchmark").read_text(encoding="utf-8")
    assert job.MODEL_SHA256 in dockerfile and "READ-ONLY" in dockerfile and "restart policy NEVER" in dockerfile
    assert 'CMD ["python", "tools/picture_benchmark_readonly/picture_benchmark_readonly.py"]' in dockerfile
    for name in ("main.py",):
        assert "picture_benchmark" not in (ROOT / "backend" / "app" / name).read_text(encoding="utf-8")


def test_classes_follow_the_printing():
    base = {"provider_id": "OP01-016", "rarity": "Rare"}
    parallel = {"provider_id": "OP01-016_p1", "rarity": "Rare"}
    assert job.photo_class([base, parallel], None) == "ordinary"
    assert job.photo_class([base, parallel], parallel) == "alt_art_parallel"
    assert job.photo_class([{"provider_id": "OP05-119", "rarity": "SecretRare"}], None) == "holo_foil"
    assert job.photo_class([{"provider_id": "sv1-1", "rarity": "Rare Holo"}], None) == "holo_foil"
    assert job.photo_class([{"provider_id": "sv1-2", "rarity": "Common"}], {"provider_id": "sv1-2", "rarity": "Common",
                                                                       "finish": "Reverse Holofoil"}) == "holo_foil"


def test_group_rank_counts_ties_against_the_true_card():
    assert job.group_rank({1: 0.9, 2: 0.8, 3: 0.7}, 1) == 1
    assert job.group_rank({1: 0.8, 2: 0.8, 3: 0.7}, 1) == 2
    assert job.group_rank({1: 0.5, 2: 0.8, 3: 0.7}, 1) == 3
    assert job.group_rank({2: 0.8}, 1) is None


def test_homography_geometry_reads_shift_fill_rotation_and_keystone():
    # Identity: a 630x880 card in a 630x880 photo fills it exactly.
    square = job.homography_geometry(np.eye(3), (630, 880), (630, 880))
    assert square == {"shift_x": 0.0, "shift_y": 0.0, "fill_w": 1.0, "fill_h": 1.0, "rotation_deg": 0.0,
                      "keystone_tb": 1.0, "keystone_lr": 1.0}
    # Scale 0.9, rotate 3 degrees about the origin, shift right by 5% of the width.
    a = math.radians(3)
    h = np.array([[0.9 * math.cos(a), -0.9 * math.sin(a), 31.5], [0.9 * math.sin(a), 0.9 * math.cos(a), 0], [0, 0, 1]])
    moved = job.homography_geometry(h, (630, 880), (630, 880))
    assert abs(moved["rotation_deg"] - 3.0) < 0.01 and abs(moved["fill_w"] - 0.9) < 0.001
    assert moved["keystone_tb"] == 1.0
    # Keystone: the top edge shorter than the bottom (phone tilted back).
    src = np.float32([[0, 0], [630, 0], [630, 880], [0, 880]])
    dst = np.float32([[40, 0], [590, 0], [630, 880], [0, 880]])
    a_rows = []
    for (x, y), (u, v) in zip(src, dst):
        a_rows += [[x, y, 1, 0, 0, 0, -u * x, -u * y, -u], [0, 0, 0, x, y, 1, -v * x, -v * y, -v]]
    keystone = np.linalg.svd(np.array(a_rows))[2][-1].reshape(3, 3)
    tilt = job.homography_geometry(keystone, (630, 880), (630, 880))
    assert abs(tilt["keystone_tb"] - 550 / 630) < 0.001


def test_gallery_keeps_true_and_hard_cards_and_a_seeded_sample():
    refs = [{"system_code": "OP", "provider": "P", "language": "English", "provider_id": f"C{i}",
             "card_number": f"C{i}", "image_url": f"https://x/{i}.png"} for i in range(100)]
    group = lambda row: int(row["card_number"][1:])
    first = job.gallery_rows(refs, {3}, {7, 8}, 10, group)
    again = job.gallery_rows(refs, {3}, {7, 8}, 10, group)
    assert [r["provider_id"] for r in first] == [r["provider_id"] for r in again]
    ids = {r["provider_id"] for r in first}
    assert {"C3", "C7", "C8"} <= ids and len(first) == 13


def test_summary_by_class():
    rows = [{"class": "ordinary", "embedding_rank": 1, "orb_rerank_rank": 1, "embed_ms": 100, "orb_ms": 500},
            {"class": "holo_foil", "embedding_rank": 4, "orb_rerank_rank": 2, "embed_ms": 120, "orb_ms": 600,
             "class_source": "ORB_PRINTING"},
            {"class": "alt_art_parallel", "embedding_rank": None, "orb_rerank_rank": None, "embed_ms": 90, "orb_ms": 0}]
    summary = job.summarise(rows)
    assert summary["total"]["embedding"] == {"right_first": 1, "top_three": 1, "top_five": 2, "share_right_first": 0.333}
    assert summary["total"]["orb_rerank"]["top_three"] == 2
    assert summary["by_class"]["holo_foil"]["orb_rerank"]["top_three"] == 1
    assert summary["class_from_orb_printing"] == 1


def test_collector_numbers_are_found_in_ocr_text_with_digit_repairs():
    assert job.extract_numbers("2 OP05-119 SEC  BANDAI") == ["OP05-119"]
    assert job.extract_numbers("sv5a 078/066 AR") == ["078/066"]
    assert job.extract_numbers("P-041 | FB05-O39") == ["P-041", "FB05-039"]      # O read for 0 after the hyphen
    assert job.extract_numbers("BT18‐051") == ["BT18-051"]                          # a typographic hyphen
    assert job.extract_numbers("no number here") == []


def test_names_are_found_ignoring_spacing_and_punctuation():
    assert job.name_found("NICO ROBIN | OP01-017", {"Nico Robin"})
    assert job.name_found("ナミ ST29-008", {"ナミ", "Nami"})
    assert not job.name_found("NAMI", {"Nico Robin"})
    assert not job.name_found("A", {"A"})                                           # too short to count


def test_within_number_and_ocr_summaries():
    rows = [
        {"class": "ordinary", "embedding_rank": 1, "orb_rerank_rank": 1, "printings_in_number": 3,
         "embed_printing": "OP01-017", "orb_printing": "OP01-017_p1", "orb_sure_printing": "OP01-017_p1",
         "embed_printing_parallel": False, "orb_printing_parallel": True,
         "label_printings": ["OP01-017_p1"], "label_parallel": True,
         "ocr": {"tesseract": {"number_strip": True, "number_card": False, "number_either": True,
                               "name_found": True, "ms": 300.0, "ms_card": 900.0}, "rapidocr": None}},
        {"class": "holo_foil", "embedding_rank": 2, "orb_rerank_rank": 1, "printings_in_number": 1,
         "ocr": {"tesseract": {"number_strip": False, "number_card": False, "number_either": False,
                               "name_found": False, "ms": 500.0, "ms_card": 800.0}, "rapidocr": None}},
    ]
    within = job.within_number_summary(rows)
    assert within["photos_with_several_printings"] == 1 and within["exact_truth_photos"] == 1
    assert (within["embedding_exact"], within["orb_exact"]) == (0, 1)
    assert (within["embedding_kind"], within["orb_kind"]) == (0, 1)
    assert within["embedding_agrees_with_orb_sure"] == 0
    ocr = job.ocr_summary(rows)
    assert ocr["tesseract"]["photos"] == 2 and ocr["tesseract"]["number_exact_either"] == 1
    assert ocr["tesseract"]["share_number_exact"] == 0.5 and ocr["tesseract"]["ms_p50"] == 400.0
    assert ocr["rapidocr"]["photos"] == 0
    assert job.within_number_pick({"a": 0.2, "b": 0.9}) == "b" and job.within_number_pick({}) is None


def test_the_image_carries_both_free_ocr_engines():
    dockerfile = (ROOT / "Dockerfile.picture-benchmark").read_text(encoding="utf-8")
    assert "tesseract-ocr tesseract-ocr-eng" in dockerfile and "--no-deps rapidocr-onnxruntime==1.4.4" in dockerfile
    assert "pytesseract==" in (ROOT / "requirements-benchmark.txt").read_text(encoding="utf-8")
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "RapidOCR (rapidocr-onnxruntime 1.4.4)" in notices and "Tesseract OCR" in notices

def test_the_job_never_logs_reference_picture_urls():
    source = (Path(__file__).resolve().parents[1] / "tools" / "picture_benchmark_readonly" / "picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert 'for noisy in ("httpx", "httpcore"):' in source and "setLevel(logging.WARNING)" in source
