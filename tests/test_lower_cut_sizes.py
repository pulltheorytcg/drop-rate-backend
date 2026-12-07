"""Lower-cut sizes (7 Dec 2026): read-only measurement of smaller lower cuts; pure parts and guarantees."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, FOLDER / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sizes = _load("lower_cut_sizes")


def test_production_lower_cut_is_the_first_size_measured():
    service = (ROOT / "tools/ocr_reader/ocr_reader_service.py").read_text(encoding="utf-8")
    assert "LOWER_BAND = (0.60, 1.04)" in service and "STRIP_UPSCALE = 2.5" in service
    assert sizes.SIZES[0] == ("now", 0.60, 1.04, 2.5)
    assert all(0.5 <= top < bottom <= 1.05 and 1.0 <= scale <= 2.5 for _, top, bottom, scale, *_ in sizes.SIZES)
    corners = [s for s in sizes.SIZES if len(s) == 6]
    assert corners and all(0.0 <= s[4] < s[5] <= 1.0 for s in corners)


def test_band_crops_the_card_and_enlarges_by_the_size():
    from PIL import Image

    class Service:
        @staticmethod
        def card_box(size, fill):
            return 0.0, 0.0, float(size[0]), float(size[1])

    image = Image.new("RGB", (100, 200))
    assert sizes.band(Service, image, 0.86, 0.60, 1.0, 1.0).size == (100, 80)
    assert sizes.band(Service, image, 0.86, 0.75, 1.0, 2.0).size == (200, 100)
    assert sizes.band(Service, image, 0.86, 0.60, 1.04, 1.0).size == (100, 80)   # never past the photo
    assert sizes.band(Service, image, 0.86, 0.80, 1.0, 2.0, 0.5, 1.0).size == (100, 80)   # the right half


def test_number_text_follows_production_strip_first_then_new_lower_lines():
    def restricted(text, prefixes):
        return re.findall(r"\d+/\d+", text)
    text, source = sizes.number_text(["Pikachu", "58/102"], ["58/102", "Lightning"], {}, restricted)
    assert source == "strip" and text == "Pikachu | 58/102 | Lightning"
    text, source = sizes.number_text(["Pikachu"], ["Attack 30", "044/080"], {}, restricted)
    assert source == "lower" and text.endswith("044/080")
    assert sizes.number_text(["x"], ["y"], {}, restricted)[1] is None


def test_summary_counts_right_wrong_saved_and_time_by_split_and_game():
    def row(split, game, right, source, ms, strip_right=False):
        per = {name: {"right": right, "wrong": not right, "source": source, "ms": ms, "lines": 3}
               for name, *_ in sizes.SIZES}
        return {"split": split, "game": game, "strip_ms": 100.0, "strip_right": strip_right, "sizes": per}
    out = sizes.summary([row("main", "POKEMON_TCG", True, "strip", 500.0, True),
                         row("main", "ONE_PIECE_CARD_GAME", True, "lower", 900.0),
                         row("phone_test_20261207", "POKEMON_TCG", False, None, 2700.0)])
    main = out["main"]
    assert main["scans"] == 2 and main["strip_only_right"] == 1
    assert main["now"] == {"right": 2, "wrong": 0, "lower_saved": 1, "lines_p50": 3, "ms_p50": 500.0, "ms_p95": 900.0}
    assert set(main["by_game"]) == {"POKEMON_TCG", "ONE_PIECE_CARD_GAME"}
    assert out["phone_test_20261207"]["now"]["wrong"] == 1 and out["strip_ms_p95"] == 100.0


def test_the_job_is_read_only_and_reachable():
    source = (FOLDER / "lower_cut_sizes.py").read_text(encoding="utf-8")
    assert "bench.statements_are_reads(" in source and "readonly_snapshot=True" in source
    assert "insert " not in source.lower() and "put_job_state" not in source
    job = (FOLDER / "picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert '== "LOWER_CUT_SIZES"' in job and "lower_cut_sizes.run()" in job
