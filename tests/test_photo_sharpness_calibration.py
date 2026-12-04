"""The founder's sharpness calibration script, on fake images only.

No database, no storage, no network. The score computed in Python must be the
number the phone computes (scanner-flow.js ``fineDetailScore``) on the same
pixels, or a limit calibrated here would mean something else on the phone.
"""
from __future__ import annotations

import io
import json
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend" / "scripts"))

import photo_sharpness_calibration as calibration  # noqa: E402

SCANNER = ROOT / "backend" / "app" / "static" / "scanner-flow.js"


def fake_card(width: int = 720, blur_px: float = 0.0, seed: int = 1) -> Image.Image:
    """A flat card with small dark print in its number strip and name band (no real card)."""
    height = round(width * 88 / 63)
    image = Image.new("RGB", (width, height), (236, 229, 212))
    draw, rng, mm = ImageDraw.Draw(image), random.Random(seed), width / 63
    for top, tall in ((80.3 * mm, 1.5 * mm), (5 * mm, 3 * mm)):
        x = 5 * mm
        while x < width - 6 * mm:                      # strokes about as wide as printed digits
            stroke = tall * rng.choice((0.15, 0.2, 0.3))
            draw.rectangle([x, top, x + stroke, top + tall * rng.choice((0.6, 1.0))], fill=(30, 30, 36))
            x += stroke + tall * rng.choice((0.2, 0.3, 0.5))
    draw.ellipse([15 * mm, 25 * mm, 48 * mm, 58 * mm], fill=(200, 70, 55))
    return image.filter(ImageFilter.GaussianBlur(blur_px)) if blur_px else image


def jpeg(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, "JPEG", quality=88)
    return out.getvalue()


def test_sharp_and_blurred_number_strips_are_far_apart():
    sharp = calibration.photo_scores(jpeg(fake_card()))
    soft = calibration.photo_scores(jpeg(fake_card(blur_px=1.0)))
    smeared = calibration.photo_scores(jpeg(fake_card(blur_px=3.5)))
    assert sharp["width"] == 720 and sharp["height"] == 1006
    assert sharp["number_detail"] > soft["number_detail"] > smeared["number_detail"]
    assert sharp["number_detail"] > 0.5 and smeared["number_detail"] < 0.27
    assert sharp["name_detail"] > smeared["name_detail"]
    # The same blur on the card scores about the same at a 4K-crop size.
    large = calibration.photo_scores(jpeg(fake_card(1071, blur_px=3.5 * 1071 / 720)))
    assert abs(large["number_detail"] - smeared["number_detail"]) < 0.06


def test_a_plain_photo_cannot_be_judged_and_is_never_refused():
    plain = calibration.photo_scores(jpeg(Image.new("RGB", (720, 1006), (200, 200, 200))))
    assert plain["number_detail"] is None and plain["name_detail"] is None
    report = calibration.choose_limit([(None, True), (None, False), (0.6, True), (0.1, False)])
    assert report["not_judged"] == 2
    assert report["confusion"]["readable_refused"] == 0 and report["confusion"]["unreadable_sent"] == 1


def test_constants_match_the_scanner():
    js = SCANNER.read_text(encoding="utf-8")
    for name, value in (("detailTilesAcross", calibration.DETAIL_TILES_ACROSS),
                        ("detailMinContrast", calibration.DETAIL_MIN_CONTRAST),
                        ("detailMinTiles", calibration.DETAIL_MIN_TILES),
                        ("detailMinPrintShare", calibration.DETAIL_MIN_PRINT_SHARE),
                        ("detailTilePercentile", calibration.DETAIL_TILE_PERCENTILE),
                        ("detailReferenceWidth", calibration.DETAIL_REFERENCE_WIDTH),
                        ("numberStrip", calibration.NUMBER_STRIP), ("stripEdge", calibration.STRIP_EDGE),
                        ("minShortEdge", calibration.MIN_SHORT_EDGE),
                        ("analysisLongEdge", calibration.ANALYSIS_LONG_EDGE)):
        assert f"{name}: {value:g}," in js, name
    assert "nameBand: 0.20," in js and calibration.NAME_BAND == 0.20


NODE_SCORE = r"""
const fs = require('node:fs');
const [scanner, file, width, height] = process.argv.slice(1);
Object.assign(globalThis, {window: {}});
(0, eval)(fs.readFileSync(scanner, 'utf8'));
const S = globalThis.window.DropRateScanner;
const image = {data: new Uint8ClampedArray(fs.readFileSync(file)), width: Number(width), height: Number(height)};
const rects = S.detailRects({x: 0, y: 0, w: image.width, h: image.height});
console.log(JSON.stringify({number: S.cardDetail(S.fineDetailScore(image, rects.number), image.width),
  name: S.cardDetail(S.fineDetailScore(image, rects.name), image.width)}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
@pytest.mark.parametrize("width,blur", [(720, 0.0), (720, 1.2), (720, 3.5), (1071, 2.0), (540, 0.7), (733, 2.4)])
def test_python_score_equals_the_phone_score_on_the_same_pixels(tmp_path, width, blur):
    # PNG, so both sides read exactly the same pixels.
    image = fake_card(width, blur_px=blur, seed=width)
    out = io.BytesIO()
    image.save(out, "PNG")
    ours = calibration.photo_scores(out.getvalue())
    raw = tmp_path / "card.rgba"
    raw.write_bytes(image.convert("RGBA").tobytes())
    done = subprocess.run(["node", "-e", NODE_SCORE, str(SCANNER), str(raw), str(image.width), str(image.height)],
                          capture_output=True, text=True, timeout=60, check=True)
    phone = json.loads(done.stdout)
    assert phone["number"] == pytest.approx(ours["number_detail"], abs=1e-9)
    assert phone["name"] == pytest.approx(ours["name_detail"], abs=1e-9)


def test_limit_keeps_false_refusals_within_five_percent():
    # 100 readable photos scoring 0.30..0.795, 40 unreadable scoring 0.10..0.49.
    samples = [(0.30 + i * 0.005, True) for i in range(100)] + [(0.10 + i * 0.01, False) for i in range(40)]
    report = calibration.choose_limit(samples)
    table = report["confusion"]
    assert table["readable_refused"] <= 5 and report["false_refusal_rate"] <= 0.05
    assert table["readable_refused"] + table["readable_sent"] == 100
    assert table["unreadable_refused"] + table["unreadable_sent"] == 40
    assert 0.31 < report["limit"] <= 0.33
    # The next step up would refuse a sixth readable photo.
    assert sum(1 for score, readable in samples if readable and score < report["limit"] + 0.006) > 5
    assert table["unreadable_refused"] >= 20 and 0.9 < report["auc"] < 1


def test_perfect_separation_picks_the_gap_and_refuses_no_readable_photo():
    samples = [(0.5 + i * 0.01, True) for i in range(20)] + [(0.1 + i * 0.01, False) for i in range(20)]
    report = calibration.choose_limit(samples)
    assert report["auc"] == 1.0
    assert report["confusion"] == {"readable_sent": 20, "readable_refused": 0, "unreadable_sent": 0, "unreadable_refused": 20}
    assert 0.29 < report["limit"] <= 0.5


def test_a_score_that_does_not_separate_gets_no_limit():
    rng = random.Random(4)
    samples = [(rng.random(), index % 2 == 0) for index in range(400)]
    report = calibration.choose_limit(samples)
    assert 0.4 < report["auc"] < 0.6
    assert report["false_refusal_rate"] <= 0.05 and report["unreadable_caught_rate"] < 0.15
    # Sharper photos unreadable, blurrier readable: no limit at all rather than a harmful one.
    inverted = calibration.choose_limit([(0.2, True)] * 10 + [(0.6, False)] * 10)
    assert inverted["limit"] == 0 and inverted["note"] == "NO_LIMIT_HELPS"
    one_group = calibration.choose_limit([(0.4, True), (0.5, True)])
    assert one_group["limit"] is None and one_group["note"] == "NEEDS_BOTH_GROUPS"


def test_report_from_a_private_folder_prints_counts_only(tmp_path, capsys):
    manifest = []
    for index in range(12):
        readable = index % 2 == 0
        name = f"photo-{index}.jpg"
        (tmp_path / name).write_bytes(jpeg(fake_card(blur_px=0.0 if readable else 3.5, seed=index + 1)))
        manifest.append({"file": name, "card_number_confidence": 0.93 if readable else 0.2,
                         "corners_found": False, "name": "Secret Card Name"})
    manifest += [{"file": "missing.jpg", "card_number_confidence": 0.9},
                 {"file": "../outside.jpg", "card_number_confidence": 0.9},
                 {"file": "photo-0.jpg", "card_number_confidence": "high"}]
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    assert calibration.main(["--folder", str(tmp_path), "--no-corners"]) == 0
    printed = capsys.readouterr().out
    report = json.loads(printed[:printed.index("\n\nSet ")])
    assert report["photos_read"] == 12
    assert report["number_detail"]["confusion"] == {"readable_sent": 6, "readable_refused": 0,
                                                    "unreadable_sent": 0, "unreadable_refused": 6}
    assert report["corners_recorded_by_phones"] == {"found": 0, "not_found": 12}
    assert report["short_edge_px"] == {"min": 720, "median": 720, "max": 720, "under_minimum": 0, "minimum": 700}
    assert "Set PHOTO_CHECKS.numberDetailLimit to " in printed
    assert "Secret" not in printed and "photo-" not in printed


def test_a_broken_photo_is_counted_not_fatal():
    report = calibration.build_report([{"photo": b"not an image", "confidence": 0.9}, {"unavailable": True}], corners=False)
    assert report["photos_not_decoded"] == 1 and report["photos_unavailable"] == 1
    assert report["number_detail"]["limit"] is None


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_corner_rate_runs_the_phones_own_corner_finder():
    # A card lying on a darker desk with room around it: found. A photo that is all card: not found.
    desk = Image.new("RGB", (900, 1200), (92, 70, 52))
    desk.paste(fake_card(600), (150, 180))
    report = calibration.corner_report([jpeg(desk), jpeg(Image.new("RGB", (720, 1006), (236, 229, 212)))])
    assert report == {"found": 1, "total": 2}
    assert calibration.corner_report([], node="/nonexistent/node") == {"note": "NODE_RUN_FAILED"}


def test_database_read_is_read_only_and_selects_no_seller_text():
    sql = calibration.KEPT_SQL.lower()
    assert sql.lstrip().startswith("select") and "kept.deleted_at is null" in sql
    for word in ("insert", "update ", "delete ", "name", "email", "image_data"):
        assert word not in sql
    source = Path(calibration.__file__).read_text(encoding="utf-8")
    assert '"default_transaction_read_only": "on"' in source and "read_kept_photo_bytes" in source
