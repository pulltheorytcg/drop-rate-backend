from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import KEY_A, KEY_B, KEY_C

import common
import extract_appearances as ex
import labels as lab
import score

OTHER = "r:" + "d" * 32


def app(kind="card", truth=KEY_A, start=1000, end=4000, **kw):
    base = {"folder": "s5-pokemon-vintage", "split": "tuning", "span_ids": ["x"], "start_ms": start,
            "end_ms": end, "kind": kind, "shown": "card_front", "truth": truth, "candidates": [],
            "tags": [], "game": "POKEMON", "language": "English"}
    base.update(kw)
    return base


def ans(t, decision, keys=(), work=40.0, group=()):
    return {"t_ms": t, "decision": decision, "ref_keys": list(keys), "work_ms": work, "group": list(group)}


# ------------------------------------------------------------------ judge

def test_right_card_and_time_to_right():
    r = score.judge(app(), [ans(1250, "UNSURE"), ans(1500, "ARTWORK", [KEY_A, KEY_B], work=60)])
    assert r["outcome"] == "right"
    assert r["time_to_right_ms"] == pytest.approx(560)


def test_exact_must_name_exactly_the_true_card():
    assert score.judge(app(), [ans(1500, "EXACT", [KEY_A])])["outcome"] == "right"
    assert score.judge(app(), [ans(1500, "EXACT", [KEY_A, KEY_B])])["outcome"] == "wrong"


def test_any_confident_wrong_answer_makes_it_wrong_even_if_right_later():
    r = score.judge(app(), [ans(1250, "EXACT", [OTHER]), ans(1500, "EXACT", [KEY_A])])
    assert r["outcome"] == "wrong"


def test_wrong_printing_shown_as_exact_is_flagged():
    r = score.judge(app(), [ans(1250, "EXACT", [KEY_B], group=[KEY_A, KEY_B])])
    assert r["outcome"] == "wrong" and r["wrong_printing"] is True


def test_not_sure_and_missed():
    assert score.judge(app(), [ans(1250, "UNSURE")])["outcome"] == "not_sure"
    assert score.judge(app(), [ans(1250, "NO_CARD")])["outcome"] == "missed"
    assert score.judge(app(), [])["outcome"] == "missed"


def test_not_in_drop_rate_outcomes():
    a = app(kind="not_in_drop_rate", truth=None)
    assert score.judge(a, [ans(1250, "NOT_IN_CATALOGUE")])["outcome"] == "correct_reject"
    assert score.judge(a, [ans(1250, "UNSURE")])["outcome"] == "not_sure"
    assert score.judge(a, [ans(1250, "ARTWORK", [KEY_A])])["outcome"] == "wrong_accept"
    assert score.judge(a, [])["outcome"] == "missed"


def test_no_card_spans():
    a = app(kind="negative", truth=None, shown="nothing")
    assert score.judge(a, [ans(1250, "NO_CARD"), ans(1500, "UNSURE")])["outcome"] == "quiet"
    assert score.judge(a, [ans(1250, "EXACT", [KEY_A])])["outcome"] == "wrong_accept"


def test_unresolved_is_unscored_but_catches_answers_outside_candidates():
    a = app(kind="unresolved", truth=None, candidates=[KEY_A, KEY_B])
    r = score.judge(a, [ans(1250, "EXACT", [OTHER])])
    assert r["outcome"] == "unscored" and r["outside_candidates"] is True
    assert score.judge(a, [ans(1250, "EXACT", [KEY_B])]).get("outside_candidates") is False


# ------------------------------------------------------------------ appearances

def span(n, start, end, folder="s5-pokemon-vintage"):
    return {"span_id": f"{folder}:{n}", "folder": folder, "first_frame": n, "last_frame": n + 3,
            "start_ms": start, "end_ms": end, "frames": 4, "split": "tuning"}


def label(shown="card_front", ref=KEY_A, same=False, **kw):
    out = {"shown": shown, "ref_key": ref, "same_as_previous": same, "tags": kw.pop("tags", [])}
    out.update(kw)
    return out


def test_same_as_previous_joins_spans_and_tags():
    spans = [span(1, 0, 1000), span(5, 1500, 3000), span(9, 4000, 5000)]
    labels = {"s5-pokemon-vintage:1": label(tags=["sleeve"]),
              "s5-pokemon-vintage:5": label(same=True, tags=["glare"]),
              "s5-pokemon-vintage:9": label(shown="nothing", ref=None)}
    apps, unlabelled = score.build_appearances(spans, labels)
    assert unlabelled == 0
    assert len(apps) == 2
    assert apps[0]["span_ids"] == ["s5-pokemon-vintage:1", "s5-pokemon-vintage:5"]
    assert (apps[0]["start_ms"], apps[0]["end_ms"]) == (0, 3000)
    assert apps[0]["tags"] == ["sleeve", "glare"]
    assert apps[1]["kind"] == "negative"


def test_unlabelled_span_breaks_a_chain_and_is_counted():
    spans = [span(1, 0, 1000), span(5, 1500, 3000), span(9, 4000, 5000)]
    labels = {"s5-pokemon-vintage:1": label(), "s5-pokemon-vintage:9": label(same=True)}
    apps, unlabelled = score.build_appearances(spans, labels)
    assert unlabelled == 1 and len(apps) == 2


def test_kinds():
    assert score.appearance_from(span(1, 0, 1), label(ref=None, not_in_drop_rate=True))["kind"] == "not_in_drop_rate"
    assert score.appearance_from(span(1, 0, 1), label(ref=None, needs_owner=True))["kind"] == "unresolved"
    assert score.appearance_from(span(1, 0, 1), label(shown="several_cards", ref=None))["kind"] == "several"
    assert score.appearance_from(span(1, 0, 1), label(shown="card_back", ref=None))["kind"] == "negative"
    assert score.appearance_from(span(1, 0, 1, folder="s4-onepiece-singles-aartoo"), label(ref=None, needs_owner=True))["game"] == "ONE_PIECE"


# ------------------------------------------------------------------ summary and gate

def result(outcome, start=0, end=2000, kind="card", t=None, **kw):
    return {"kind": kind, "outcome": outcome, "start_ms": start, "end_ms": end, "time_to_right_ms": t, **kw}


def test_gate_counts_only_cards_held_at_least_1_5_seconds():
    results = [result("right", t=800), result("right", t=1200), result("wrong"),
               result("not_sure", end=1000),            # held 1.0 s: not in the gate count
               result("wrong_accept", kind="negative"), result("quiet", kind="negative")]
    s = score.summarise(results, [10, 20, 30, 400])
    assert (s["gate_cards"], s["right"], s["wrong"]) == (3, 2, 1)
    assert s["wrong_accepts"] == 1 and s["rejectable"] == 2
    assert s["time_to_right_p50"] == pytest.approx(1000)
    rows = {r[1]: r for r in score.gate_rows(s)}
    assert rows["cards held >= 1.5 s: at least 90% right"][3] == "FAIL"
    assert rows["wrong card shown as certain: at most 1 in 100"][3] == "FAIL"
    assert rows["steady to price: half within 1.0 s"][3] == "PASS"


def test_gate_passes_when_everything_is_right():
    results = [result("right", t=500) for _ in range(100)]
    rows = score.gate_rows(score.summarise(results, [50] * 100))
    assert all(r[3] in ("PASS", "n/a") for r in rows)


def test_quantile():
    assert score.quantile([], 0.5) is None
    assert score.quantile([1, 2, 3, 4], 0.5) == pytest.approx(2.5)
    assert score.quantile([5], 0.9) == 5


# ------------------------------------------------------------------ replay

class Recorder:
    name, version = "recorder", "1"

    def __init__(self, answer=None):
        self.seen, self.resets, self.answer = [], 0, answer

    def reset(self):
        self.resets += 1

    def look(self, path, t_ms):
        self.seen.append(t_ms)
        return self.answer


def test_replay_looks_at_most_four_times_a_second_and_skips_silence(tmp_path):
    frames = [common.Frame(i, i, i * 100, Path(f"f{i}.jpg")) for i in range(11)]  # 0..1000 ms
    eng = Recorder(answer=None)
    answers, work = score.replay(eng, frames, 0, 10_000)
    assert eng.seen == [0, 300, 600, 900] and eng.resets == 1
    assert answers == [] and work == []


def test_replay_respects_the_time_window():
    frames = [common.Frame(i, i, i * 300, Path(f"f{i}.jpg")) for i in range(10)]
    eng = Recorder(answer={"decision": "UNSURE"})
    answers, _ = score.replay(eng, frames, 900, 2100)
    assert [a["t_ms"] for a in answers] == [900, 1200, 1500, 1800]


def test_replay_rejects_unknown_decisions():
    frames = [common.Frame(0, 0, 0, Path("f.jpg"))]
    with pytest.raises(SystemExit):
        score.replay(Recorder(answer={"decision": "MAYBE"}), frames, 0, 10)


# ------------------------------------------------------------------ end to end with the dummy engine

def labelled_bench(bench: Path) -> Path:
    ex.main(["--bench", str(bench)])
    for folder in ("s5-pokemon-vintage", "trial-uk-singles-20261130", "s4-onepiece-singles-aartoo"):
        spans = common.read_spans(bench / "spans" / f"{folder}.csv")
        out = []
        for i, sp in enumerate(spans):  # spans: bg, card, bg, card, bg
            if i % 2 == 0:
                raw = {"shown": "nothing"}
            elif i == 1:
                raw = {"shown": "card_front", "ref_key": KEY_A, "tags": ["sleeve"]}
            else:
                raw = {"shown": "card_front", "not_in_drop_rate": True, "note": "Chinese card", "tags": ["chinese"]}
            raw.update({"labelled_by": "test", "confidence": "high"})
            out.append(lab.validate(raw, sp, {KEY_A, KEY_B, KEY_C}))
        lab.append(bench / "labels" / f"{folder}.jsonl", out)
    return bench


def test_dummy_engine_end_to_end_on_tuning(bench, capsys):
    labelled_bench(bench)
    assert score.main(["--engine", "engines.dummy", "--split", "tuning", "--bench", str(bench)]) == 0
    out = capsys.readouterr().out
    assert "Plan 21 section 0.3" in out and "| Accurate | cards held >= 1.5 s: at least 90% right | 0/" in out
    assert "not_sure" in out and "The benchmark is small" in out
    assert not (bench / "runs").exists()  # tuning runs are not recorded


def test_heldout_needs_final_and_every_final_run_is_kept(bench, capsys):
    labelled_bench(bench)
    assert score.main(["--engine", "engines.dummy", "--split", "heldout", "--bench", str(bench)]) == 2
    assert score.main(["--engine", "engines.dummy", "--split", "tuning", "--final", "--bench", str(bench)]) == 2
    assert score.main(["--engine", "engines.dummy", "--split", "heldout", "--final", "--bench", str(bench)]) == 0
    assert score.main(["--engine", "engines.dummy", "--split", "heldout", "--final", "--bench", str(bench)]) == 0
    runs = sorted((bench / "runs").glob("*_final.json"))
    assert len(runs) == 2
    numbers = sorted(json.loads(r.read_text(encoding="utf-8"))["final_run_number"] for r in runs)
    assert numbers == [1, 2]
    assert "FINAL run #2" in capsys.readouterr().out
    rec = json.loads(runs[0].read_text(encoding="utf-8"))
    assert rec["split"] == "heldout" and rec["inputs"] and rec["summary"]["appearances"] > 0


def test_tuning_run_never_feeds_held_back_frames(bench):
    labelled_bench(bench)
    seen = []

    class Spy(Recorder):
        def look(self, path, t_ms):
            seen.append((Path(path).parent.name, t_ms))
            return {"decision": "UNSURE"}

    score.score(bench, Spy(), "tuning")
    folders = {f for f, _ in seen}
    assert "trial-uk-singles-20261130" not in folders
    assert max(t for f, t in seen if f == "s4-onepiece-singles-aartoo") < 5800


# ------------------------------------------------------------------ label checks

SPAN = {"span_id": "s5-pokemon-vintage:7", "folder": "s5-pokemon-vintage", "first_frame": 7, "last_frame": 12}


def ok_label(**kw):
    base = {"shown": "card_front", "ref_key": KEY_A, "labelled_by": "test", "confidence": "high"}
    base.update(kw)
    return base


@pytest.mark.parametrize("bad", [
    {"shown": "hologram"},
    {"ref_key": "r:nothex"},
    {"ref_key": OTHER},                                         # not in the export
    {"shown": "nothing"},                                       # a ref_key on a non-card
    {"ref_key": None},                                          # card with no answer and no flag
    {"not_in_drop_rate": True},                                 # both a ref_key and not-in-Drop-Rate
    {"tags": ["sparkly"]},
    {"confidence": "certain"},
    {"labelled_by": ""},
    {"needs_owner": True},                                      # needs a question
    {"grader": "PSA"},                                          # grade only on slabs
    {"corners": [{"frame": 99, "points": [[0, 0], [1, 0], [1, 1], [0, 1]]}]},   # outside the span
    {"corners": [{"frame": 8, "points": [[0, 0], [1, 0], [1, 1]]}]},
    {"candidates": ["r:x"]},
])
def test_label_checks_reject(bad):
    with pytest.raises(lab.LabelError):
        lab.validate(ok_label(**bad), SPAN, {KEY_A, KEY_B})


def test_label_checks_accept_and_clean():
    out = lab.validate(ok_label(tags=["glare", "sleeve", "glare"], shown="slab", grader="PSA", grade="10",
                                corners=[{"frame": 8, "points": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]}]),
                       SPAN, {KEY_A})
    assert out["tags"] == ["sleeve", "glare"] and out["grader"] == "PSA" and out["span_id"] == SPAN["span_id"]
    unsure = lab.validate(ok_label(ref_key=None, candidates=[KEY_A, KEY_B], needs_owner=True,
                                   owner_question="Which set?", confidence="low"), SPAN, {KEY_A, KEY_B})
    assert unsure["needs_owner"] and unsure["candidates"] == [KEY_A, KEY_B]


# ------------------------------------------------------------------ "the owner can't tell"

def test_owner_cannot_tell_keeps_candidates_and_clears_the_question():
    out = lab.validate(ok_label(ref_key=None, candidates=[KEY_A, KEY_B], owner_cannot_tell=True,
                                confidence="low"), SPAN, {KEY_A, KEY_B})
    assert out["owner_cannot_tell"] and not out["needs_owner"] and out["candidates"] == [KEY_A, KEY_B]
    several = lab.validate(ok_label(shown="several_cards", ref_key=None, owner_cannot_tell=True), SPAN, {KEY_A})
    assert several["owner_cannot_tell"]


@pytest.mark.parametrize("bad", [
    {"ref_key": KEY_A, "owner_cannot_tell": True},                                   # identity known
    {"ref_key": None, "not_in_drop_rate": True, "owner_cannot_tell": True},
    {"ref_key": None, "owner_cannot_tell": True, "needs_owner": True, "owner_question": "x"},
    {"ref_key": None, "shown": "nothing", "owner_cannot_tell": True},
])
def test_owner_cannot_tell_rejects(bad):
    with pytest.raises(lab.LabelError):
        lab.validate(ok_label(**bad), SPAN, {KEY_A, KEY_B})


def test_owner_cannot_tell_is_scored_as_unresolved():
    a = score.appearance_from(span(1, 0, 2000), label(ref=None, owner_cannot_tell=True, candidates=[KEY_A]))
    assert a["kind"] == "unresolved"
    assert score.judge(a, [ans(500, "EXACT", [KEY_A])])["outcome"] == "unscored"
