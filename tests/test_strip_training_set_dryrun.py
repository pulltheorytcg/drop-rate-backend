"""Plan 25 step (d): the strip training set is a dry run only; it writes nothing (5 Dec 2026)."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dryrun", ROOT / "tools/strip_training_set/strip_training_set_dryrun.py")
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)


def test_every_statement_is_a_read_and_nothing_is_written():
    assert job.statements_are_reads([job.COUNT_SQL, job.SAMPLE_SQL])
    assert not job.statements_are_reads(["insert into tcg.x values (1)"])
    source = (ROOT / "tools/strip_training_set/strip_training_set_dryrun.py").read_text(encoding="utf-8")
    for forbidden in ("open(", ".write(", "put_object", "upload", "torch", "paddle"):
        assert forbidden not in source.replace("Image.open(", ""), forbidden


def test_summary_counts_strips_and_band_sizes():
    counts = [{"system_code": "ONE_PIECE_CARD_GAME", "printings": 9000, "numbers": 4000, "with_picture": 9000}]
    summary = job.summarise(counts, {"ONE_PIECE_CARD_GAME": [(600, 838), (600, 838)]}, {"x:HTTP_404": 1})
    game = summary["games"]["ONE_PIECE_CARD_GAME"]
    assert game["planned_training_strips"] == 9000 * (1 + job.AUGMENTATIONS_PER_STRIP)
    assert round(game["number_band_px"]["p50"], 1) == round(838 * 0.2, 1)
    assert summary["sample_fetch_failures"] == {"x:HTTP_404": 1} and "Dry run" in summary["note"]
