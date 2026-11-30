from __future__ import annotations

from pathlib import Path

import pytest
from conftest import STANDARD_PLAN, make_frame, write_sequence

import common
import extract_appearances as ex


def spans_for(folder: Path, settings=ex.Settings()):
    frames = common.list_frames(folder)
    thumbs = [common.grey_thumb(f.path) for f in frames]
    return frames, ex.propose(frames, thumbs, settings)


def test_thumbnail_is_32_by_57_grey(tmp_path):
    p = tmp_path / "f000001_000000000.jpg"
    make_frame(p, (250, 250, 250))
    t = common.grey_thumb(p)
    assert len(t) == 32 * 57


def test_list_frames_orders_by_time_and_ignores_other_files(tmp_path):
    for name in ("f000003_000000900.jpg", "f000001_000000000.jpg", "f000002_000000400.jpg"):
        make_frame(tmp_path / name)
    (tmp_path / "notes.txt").write_text("x")
    (tmp_path / "frame.jpg").write_bytes(b"x")
    frames = common.list_frames(tmp_path)
    assert [(f.number, f.ms) for f in frames] == [(1, 0), (2, 400), (3, 900)]
    assert [f.index for f in frames] == [0, 1, 2]


def test_steady_after_change_gives_one_span_per_showing(tmp_path):
    write_sequence(tmp_path, STANDARD_PLAN)
    frames, spans = spans_for(tmp_path)
    # background, card A, background, card B, background
    assert len(spans) == 5
    assert [(frames[a].number, frames[b].number) for a, b in spans] == [(1, 6), (7, 12), (13, 18), (19, 24), (25, 30)]


def test_brief_flash_is_not_proposed(tmp_path):
    # a card shown for two frames (400 ms) is shorter than min_ms and min_frames
    write_sequence(tmp_path, [(6, None), (2, (250, 250, 250)), (6, None)])
    frames, spans = spans_for(tmp_path)
    # no span starts on the flash; the background before and after is the same scene
    # within the gap, so it stays one span
    assert len(spans) == 1
    assert frames[spans[0][0]].number == 1 and frames[spans[0][1]].number == 14


def test_wobble_split_is_joined_back(tmp_path):
    # card held, one jolted frame (card shifted far), card held again in the same place
    write_sequence(tmp_path, [(6, None), (5, (250, 250, 250)), (1, (250, 250, 250), 30), (5, (250, 250, 250)), (6, None)])
    frames, spans = spans_for(tmp_path)
    card_spans = [(frames[a].number, frames[b].number) for a, b in spans if frames[a].number >= 7 and frames[b].number <= 17]
    assert card_spans == [(7, 17)]


def test_long_gap_starts_a_new_span_even_for_the_same_picture(tmp_path):
    # the same card shown twice with 5 s of something else in between = two appearances
    write_sequence(tmp_path, [(6, (250, 250, 250)), (13, None), (6, (250, 250, 250))])
    frames, spans = spans_for(tmp_path)
    assert len(spans) == 3


def test_slow_drift_splits_a_run(tmp_path):
    folder = tmp_path
    for i in range(30):  # background brightens a little every frame: each step small, total large
        make_frame(folder / f"f{i + 1:06d}_{i * 400:09d}.jpg", None, shade=40 + i * 3)
    frames, spans = spans_for(folder, ex.Settings(steady=10, drift=20, same=0, max_gap_ms=0))
    assert len(spans) >= 2


def test_propose_rejects_mismatched_input(tmp_path):
    write_sequence(tmp_path, [(3, None)])
    frames = common.list_frames(tmp_path)
    with pytest.raises(ValueError):
        ex.propose(frames, [], ex.Settings())


def test_thumbnail_cache_round_trip(tmp_path):
    write_sequence(tmp_path / "f", [(4, None), (4, (10, 200, 10))])
    frames = common.list_frames(tmp_path / "f")
    cache = tmp_path / "cache" / "f.thumbs"
    first = ex.thumbs_for(frames, cache)
    assert cache.exists()
    second = ex.thumbs_for(frames, cache)
    assert first == second


def test_cli_writes_spans_with_splits(bench):
    assert ex.main(["--bench", str(bench)]) == 0
    rows = {f: common.read_spans(bench / "spans" / f"{f}.csv")
            for f in ("s5-pokemon-vintage", "trial-uk-singles-20261130", "s4-onepiece-singles-aartoo")}
    assert {r["split"] for r in rows["s5-pokemon-vintage"]} == {"tuning"}
    assert {r["split"] for r in rows["trial-uk-singles-20261130"]} == {"heldout"}
    # the split folder: first half tuning, second half held back (midpoint 5,800 ms here)
    s4 = rows["s4-onepiece-singles-aartoo"]
    assert [r["split"] for r in s4] == ["tuning", "tuning", "tuning", "heldout", "heldout"]
    for r in s4:
        assert r["split"] == ("tuning" if r["start_ms"] < 5800 else "heldout")
    assert all(r["span_id"] == f"{r['folder']}:{r['first_frame']}" for rs in rows.values() for r in rs)


def test_private_folder_inside_repo_is_refused():
    from paths import REPO_ROOT, private_dir
    with pytest.raises(SystemExit):
        private_dir("labels", root=REPO_ROOT / "tools" / "live_check")


def test_split_rules():
    assert common.split_of("s1-pokemon-singles-pokepharoh", 0, None) == "tuning"
    assert common.split_of("s3-pokemon-japanese-tcgjoejapan", 0, None) == "heldout"
    assert common.split_of("trial-uk-singles-20261130", 0, None) == "heldout"
    assert common.split_of("s4-onepiece-singles-aartoo", 100, 200) == "tuning"
    assert common.split_of("s4-onepiece-singles-aartoo", 200, 200) == "heldout"
    assert common.split_of("s6-onepiece-singles-jamieb", 0, None) == "heldout"
    assert common.split_of("s8-pokemon-slabs-primeslabs", 0, None) == "tuning"
    assert common.split_of("s9-pokemon-fast-singles-kays", 0, None) == "heldout"
    assert common.split_of("s11-onepiece-singles-mappychappy", 0, None) == "tuning"
    assert common.split_of("phone-clips-later", 0, None) == "heldout"
    assert common.TUNING_FOLDERS.isdisjoint(common.HELDOUT_FOLDERS)
    assert set(common.FOLDERS) == common.TUNING_FOLDERS | common.HELDOUT_FOLDERS | {common.SPLIT_FOLDER}
    with pytest.raises(ValueError):
        common.split_of("s4-onepiece-singles-aartoo", 0, None)


def test_hand_made_span_is_merged_and_marked(bench):
    folder = "s5-pokemon-vintage"
    # frames 31-32: a card flashed past after the planned footage, too short to be proposed
    write_sequence(bench / folder, [(2, (250, 250, 250), 20)], start_number=31, start_ms=12000)
    (bench / "spans").mkdir(parents=True, exist_ok=True)
    (bench / "spans" / f"{folder}.manual.csv").write_text("first_frame,last_frame,note\n31,32,flash\n", encoding="utf-8")
    assert ex.main([folder, "--bench", str(bench)]) == 0
    rows = common.read_spans(bench / "spans" / f"{folder}.csv")
    manual = [r for r in rows if r["source"] == "manual"]
    assert [(r["first_frame"], r["last_frame"]) for r in manual] == [(31, 32)]
    assert all(r["source"] == "proposed" for r in rows if r not in manual)


def test_hand_made_span_overlapping_a_proposed_one_is_refused(bench):
    folder = "s5-pokemon-vintage"
    (bench / "spans").mkdir(parents=True, exist_ok=True)
    (bench / "spans" / f"{folder}.manual.csv").write_text("first_frame,last_frame,note\n8,10,x\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        ex.main([folder, "--bench", str(bench)])


@pytest.mark.parametrize("line", ["999,1000,x", "10,8,x"])
def test_bad_hand_made_span_is_refused(bench, line):
    folder = "s5-pokemon-vintage"
    (bench / "spans").mkdir(parents=True, exist_ok=True)
    (bench / "spans" / f"{folder}.manual.csv").write_text("first_frame,last_frame,note\n" + line + "\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        ex.main([folder, "--bench", str(bench)])
