"""Daily capture folders save a picture only when it changed: a gap means "no change"."""
from __future__ import annotations

from pathlib import Path

from conftest import make_frame

import common
import extract_appearances as ex
import score


def frames_at(times):
    return [common.Frame(i, i + 1, t, Path(f"f{i + 1:06d}_{t:09d}.jpg")) for i, t in enumerate(times)]


def test_daily_folders_are_found_and_marked(tmp_path):
    (tmp_path / "d20261201-onepiece-someone").mkdir()
    (tmp_path / "notes").mkdir()
    (tmp_path / "s5-pokemon-vintage").mkdir()
    folders = common.all_folders(tmp_path)
    assert folders[:len(common.FOLDERS)] == common.FOLDERS
    assert folders[len(common.FOLDERS):] == ("d20261201-onepiece-someone",)
    assert common.is_changed_only("d20261201-onepiece-someone")
    assert not common.is_changed_only("s5-pokemon-vintage", tmp_path)
    (tmp_path / "s5-pokemon-vintage" / "CHANGED_ONLY").write_text("")
    assert common.is_changed_only("s5-pokemon-vintage", tmp_path)
    # a daily folder nobody has assigned is held back
    assert common.split_of("d20261201-onepiece-someone", 0, None) == "heldout"


def test_hold_end():
    fr = frames_at([0, 1000, 9000])
    assert common.hold_end(fr, 0, False) == 0
    assert common.hold_end(fr, 0, True) == 999
    assert common.hold_end(fr, 1, True) == 1000 + common.MAX_HOLD_MS  # a long gap is capped
    assert common.hold_end(fr, 2, True) == 9000                        # the last picture: its own time


def test_one_saved_picture_can_be_a_whole_steady_showing(tmp_path):
    # background, card shown and saved once, re-saved after 3 s unchanged, background again
    plan = [(0, None), (400, (250, 250, 250)), (3400, (250, 250, 250)), (5000, None), (8000, None)]
    for n, (t, card) in enumerate(plan, 1):
        make_frame(tmp_path / f"f{n:06d}_{t:09d}.jpg", card)
    frames = common.list_frames(tmp_path)
    thumbs = [common.grey_thumb(f.path) for f in frames]
    # read as evenly spaced capture the card is two frames: not a span
    assert all(frames[a].number != 2 for a, _ in ex.propose(frames, thumbs, ex.Settings()))
    # read as changed-only capture it lasts from 400 ms to 4,999 ms
    spans = ex.propose(frames, thumbs, ex.Settings(), changed_only=True)
    card = [(a, b) for a, b in spans if frames[a].number == 2]
    assert card == [(1, 2)]
    assert common.hold_end(frames, 2, True) == 4999


def test_cli_uses_the_gap_rule_for_daily_folders(bench):
    folder = bench / "d20261201-test-show"
    for n, (t, card) in enumerate([(0, None), (400, (250, 250, 250)), (3400, (250, 250, 250)),
                                   (5000, None), (8000, None)], 1):
        folder.mkdir(exist_ok=True)
        make_frame(folder / f"f{n:06d}_{t:09d}.jpg", card)
    assert ex.main(["--bench", str(bench)]) == 0
    rows = common.read_spans(bench / "spans" / "d20261201-test-show.csv")
    card = [r for r in rows if r["first_frame"] == 2]
    assert card and card[0]["end_ms"] == 4999 and card[0]["split"] == "heldout"


def test_looks_on_a_250_ms_clock_for_changed_only():
    fr = frames_at([0, 1000, 9000])
    seen = [(f.number, t) for f, t in score.looks(fr, 0, 10_000, changed_only=True)]
    # picture 1 holds to 999, picture 2 to 4,500 (capped), then nothing until picture 3 at 9,000
    assert seen[:4] == [(1, 0), (1, 250), (1, 500), (1, 750)]
    assert (2, 1000) in seen and (2, 4500) in seen and (2, 4750) not in seen
    assert seen[-1] == (3, 9000)
    assert all(t2 - t1 >= 250 for (_, t1), (_, t2) in zip(seen, seen[1:]))


def test_looks_respect_the_window_and_old_behaviour_is_unchanged():
    fr = frames_at([0, 100, 200, 300, 400, 500])
    assert [t for _, t in score.looks(fr, 0, 10_000)] == [0, 300]
    fr = frames_at([0, 1000, 2000])
    assert [t for _, t in score.looks(fr, 1000, 1600, changed_only=True)] == [1000, 1250, 1500]
