"""Number-strip training set builder (Plan 25 step d, 6 Dec 2026). No network, no OCR engine needed."""
from __future__ import annotations

import importlib.util
import random
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("build_strip_set", ROOT / "tools/strip_training_set/build_strip_set.py")
build = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = build          # dataclasses look the module up
spec.loader.exec_module(build)


def test_the_manifest_keeps_numbered_cards_with_a_picture_once():
    lines = ["system_code\tlanguage\tprovider_id\tcard_number\timage_url",
             "ONE_PIECE_CARD_GAME\tEnglish\tOP17-072\tOP17-072\thttps://en.onepiece-cardgame.com/x.png",
             "ONE_PIECE_CARD_GAME\tEnglish\tOP17-072\tOP17-072\thttps://en.onepiece-cardgame.com/x.png",
             "POKEMON_TCG\tJapanese\tSV4a-067\t067/190\thttps://assets.tcgdex.net/ja/x.webp",
             "POKEMON_TCG\tEnglish\tbad\tno number\thttps://x/y.png",
             "POKEMON_TCG\tEnglish\tnopic\t12/34\thttp://insecure/y.png"]
    cards = build.read_manifest(lines)
    assert [(c.system, c.number) for c in cards] == [("ONE_PIECE_CARD_GAME", "OP17-072"), ("POKEMON_TCG", "067/190")]
    assert len({c.key for c in cards}) == 2


def test_labels_and_matching_use_the_library_number_and_trim_the_rarity_mark():
    assert build.label_key(" op17-o72 ") == "OP17-072"
    box = [[100, 10], [300, 10], [300, 40], [100, 40]]
    found = build.best_box([(box, "OP17-072SR", 0.9), ([[0, 0]] * 4, "Animal Kingdom", 0.9)], "OP17-072")
    assert found[1] == "OP17-072SR" and found[2] == (0.0, 0.8)
    assert build.best_box([(box, "OP17-O72", 0.9)], "OP17-072") is not None          # O read for 0
    assert build.best_box([(box, "OP17-079", 0.9)], "OP17-072") is not None          # one character off
    assert build.best_box([(box, "OP15-079", 0.9)], "OP17-072") is None              # two off: not this card
    assert build.best_box([(box, "067/190", 0.9)], "067/190")[2] == (0.0, 1.0)


def test_a_card_number_is_wholly_in_train_or_wholly_in_val():
    numbers = [f"OP{n:02d}-{m:03d}" for n in range(1, 11) for m in range(1, 101)]
    val = [n for n in numbers if build.is_val(n)]
    assert 0.05 < len(val) / len(numbers) < 0.15
    assert all(build.is_val(n) == build.is_val(n.lower()) for n in numbers[:50])


def test_the_crop_is_trimmed_to_the_number_and_the_variants_are_phone_sized():
    pytest.importorskip("numpy")
    from PIL import Image
    band = Image.new("RGB", (600, 150), (30, 120, 60))
    crop = build.crop_number(band, [[100, 50], [300, 50], [300, 80], [100, 80]], (0.0, 0.8))
    assert crop.size == (round(100 + 160) - round(100 - 160 * 0.06), round(80 + 9) - round(50 - 9))
    variants = build.augment(crop, random.Random(1), 12)
    assert len(variants) == 12 and all(20 <= v.height <= 45 for v in variants)


def test_the_limits_are_stated_and_the_output_never_lands_in_the_repo():
    source = (ROOT / "tools/strip_training_set/build_strip_set.py").read_text(encoding="utf-8")
    assert "never CardSight, never a seller's answer, never the paid reader" in " ".join(source.split())
    assert "is not there (is the external drive plugged in?)" in source
    assert 'det_limit_type="max"' in source


def test_a_small_disk_keeps_crops_not_pictures_and_stops_cleanly(tmp_path, monkeypatch):
    """6 Dec 2026 (Railway volume 5 GB): each picture is deleted once cut; a re-run neither fetches nor
    cuts it again; a number not found is remembered; the build stops when free space runs low."""
    pytest.importorskip("numpy")
    from PIL import Image
    lines = ["system_code	language	provider_id	card_number	image_url",
             "ONE_PIECE_CARD_GAME	English	OP17-072	OP17-072	https://en.onepiece-cardgame.com/x.png",
             "ONE_PIECE_CARD_GAME	English	OP17-073	OP17-073	https://en.onepiece-cardgame.com/y.png"]
    found, missing = build.read_manifest(lines)
    for card in (found, missing):
        path = build.picture_path(tmp_path, card)
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (600, 840), (30, 120, 60)).save(path, "PNG")

    class Engine:                       # reads the number on the first picture, nothing on the second
        calls = 0

        def __call__(self, image, use_cls=False):
            Engine.calls += 1
            if Engine.calls > 1:
                return [], None
            return [([[100, 50], [300, 50], [300, 80], [100, 80]], "OP17-072", 0.9)], None

    report = build.build([found, missing], tmp_path, augment_count=2, engine=Engine(), discard_pictures=True)
    assert not build.picture_path(tmp_path, found).exists() and build.crop_path(tmp_path, found).exists()
    assert not build.picture_path(tmp_path, missing).exists() and build.no_number_path(tmp_path, missing).exists()
    game = report["games"]["ONE_PIECE_CARD_GAME"]
    assert game["found"] == 1 and game["number_not_found"] == 1
    # The final pass rebuilds the labels from the crops alone (no pictures, no reader).
    again = build.build([found, missing], tmp_path, augment_count=2, engine=object(), discard_pictures=True)
    assert again["games"]["ONE_PIECE_CARD_GAME"]["found"] == 1 and (again["train_images"] + again["val_images"]) == 3
    monkeypatch.setattr(build, "MIN_FREE_BYTES", 10 ** 18)
    with pytest.raises(build.LowDisk):
        build.check_disk(tmp_path)
    source = (ROOT / "tools/strip_training_set/build_strip_set.py").read_text(encoding="utf-8")
    assert "crop_path(out, card).exists() or no_number_path(out, card).exists()" in source    # never fetched again
    assert 'report["stopped"] = f"LOW_DISK: {exc}"' in source and 'return 3 if "stopped" in report else 0' in source
