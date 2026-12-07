"""One Piece misses as pictures (7 Dec 2026): pure parts and what the mode may write."""
from __future__ import annotations

import importlib.util
import io
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"
spec = importlib.util.spec_from_file_location("op_miss_pictures", FOLDER / "op_miss_pictures.py")
op = importlib.util.module_from_spec(spec)
spec.loader.exec_module(op)
spec2 = importlib.util.spec_from_file_location("svc", ROOT / "tools/ocr_reader/ocr_reader_service.py")
service = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(service)


def test_kind_guesses():
    assert op.kind_of({"truth_number": "P-040", "truth_name": "Kaido (Event Pack Vol. 9)"}) == "PROMO"
    assert op.kind_of({"truth_number": "OP10-111", "truth_name": "Monkey.D.Luffy (111) (Parallel)"}) == "PARALLEL"
    assert op.kind_of({"truth_number": "OP12-118", "truth_provider_ids": ["OP12-118_p2"]}) == "PARALLEL"
    assert op.kind_of({"truth_number": "OP02-121", "truth_provider_ids": ["OP02-121_r1"]}) == "REPRINT"
    assert op.kind_of({"truth_number": "OP01-001", "truth_name": "Roronoa Zoro"}) == "LEADER?"
    assert op.kind_of({"truth_number": "OP08-118", "truth_name": "Silvers Rayleigh"}) == "BASE?"


def test_boxes_are_the_readers_cuts():
    from PIL import Image
    image = Image.new("RGB", (1683, 2356))
    drawn = op.boxes(service, image.size, 0.86)
    strip = service.cut(image, "strip", 0.86)
    left, top, right, bottom = drawn["strip"]
    assert round((right - left) * service.STRIP_UPSCALE) == strip.width
    assert round((bottom - top) * service.STRIP_UPSCALE) == strip.height
    assert drawn["card"][0] == left and drawn["lower"][1] < top


def test_the_zip_holds_the_manifest_and_pictures_only():
    from PIL import Image
    image = Image.new("RGB", (1683, 2356), (30, 30, 30))
    files = {"01_photo_with_cuts.jpg": op.thumbnail(image, op.boxes(service, image.size, 0.86)),
             "01_strip.jpg": op.jpeg(Image.new("RGB", (3600, 1160)))}
    data = op.bundle([{"tag": "01", "truth_number": "OP12-118"}], files)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert sorted(archive.namelist()) == ["01_photo_with_cuts.jpg", "01_strip.jpg", "manifest.json"]
        assert json.loads(archive.read("manifest.json"))[0]["truth_number"] == "OP12-118"
        with Image.open(io.BytesIO(archive.read("01_photo_with_cuts.jpg"))) as thumb:
            assert max(thumb.size) == op.THUMB_LONG_EDGE
        with Image.open(io.BytesIO(archive.read("01_strip.jpg"))) as cut:
            assert cut.width == op.CUT_MAX_WIDTH


def test_number_seen_and_what_it_writes():
    assert op.number_seen(["COUNTER +1000", "OP12-118"], "OP12-118") and not op.number_seen(["OP12-113"], "OP12-118")
    source = (FOLDER / "op_miss_pictures.py").read_text(encoding="utf-8")
    assert source.count("put_verified_file(") == 1 and 'category="exports"' in source
    assert "put_job_state" not in source and "insert " not in source.lower()
    job = (FOLDER / "picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert '== "OP_MISS_PICTURES"' in job and "op_miss_pictures.run()" in job
