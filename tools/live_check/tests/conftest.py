"""Shared fixtures. Everything is generated: no private footage, no card art, no network.

Run from the repository root:
    python -m pytest tools/live_check/tests -q -p no:cacheprovider
(These tests are outside tests/ on purpose, so they never trigger an API redeploy.)
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

BENCH_CODE = Path(__file__).resolve().parents[1] / "bench"
sys.path.insert(0, str(BENCH_CODE))

from PIL import Image, ImageDraw  # noqa: E402

KEY_A = "r:" + "a" * 32
KEY_B = "r:" + "b" * 32
KEY_C = "r:" + "c" * 32


def make_frame(path: Path, card: tuple[int, int, int] | None = None, shade: int = 90,
               offset: int = 0, size=(90, 160)) -> None:
    """A tiny portrait 'video frame': flat background, optionally a coloured card shape."""
    im = Image.new("RGB", size, (shade, shade, shade))
    if card is not None:
        d = ImageDraw.Draw(im)
        x0, y0 = 20 + offset, 40
        d.rectangle([x0, y0, x0 + 50, y0 + 70], fill=card)
        d.rectangle([x0 + 8, y0 + 8, x0 + 42, y0 + 35], fill=(255 - card[0], 255 - card[1], 255 - card[2]))
    im.save(path, quality=92)


def write_sequence(folder: Path, plan: list[tuple], step_ms: int = 400, start_number: int = 1,
                   start_ms: int = 0) -> list[str]:
    """plan: list of (count, card_colour_or_None[, offset]). Returns file names in order."""
    folder.mkdir(parents=True, exist_ok=True)
    names, n, t = [], start_number, start_ms
    for item in plan:
        count, card = item[0], item[1]
        offset = item[2] if len(item) > 2 else 0
        for _ in range(count):
            name = f"f{n:06d}_{t:09d}.jpg"
            make_frame(folder / name, card, offset=offset)
            names.append(name)
            n += 1
            t += step_ms
    return names


# background 6 frames, card A 6 frames, background 6 frames, card B 6 frames, background 6
STANDARD_PLAN = [(6, None), (6, (250, 250, 250)), (6, None), (6, (10, 10, 10)), (6, None)]


@pytest.fixture
def bench(tmp_path: Path) -> Path:
    """A fake private benchmark folder with three capture folders and a two-card export."""
    root = tmp_path / "bench"
    for folder in ("s5-pokemon-vintage", "trial-uk-singles-20261130", "s4-onepiece-singles-aartoo"):
        write_sequence(root / folder, STANDARD_PLAN)
    with open(root / "reference_cards_export.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ref_key", "name", "set", "number", "language", "system_code", "set_id",
                    "release_date", "provider", "provider_id"])
        w.writerow([KEY_A, "Charizard", "Base", "4/102", "English", "POKEMON_TCG", "base1", "1999-01-09", "TCGdex", "base1-4"])
        w.writerow([KEY_B, "Pokémon Center Lady", "Flashfire", "93/106", "English", "POKEMON_TCG", "xy2", "2014-05-07", "TCGdex", "xy2-93"])
        w.writerow([KEY_C, "Ace &amp; Sabo &amp; Luffy", "OP-13", "OP13-007", "English", "ONE_PIECE_CARD_GAME", "569113", "", "Punk Records", "OP13-007"])
    return root
