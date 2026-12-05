"""Read-only dry run of event labels on One Piece promotion pictures (Plan 25, 5 Dec 2026)."""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools/picture_benchmark_readonly"
sys.path.insert(0, str(FOLDER))
spec = importlib.util.spec_from_file_location("event_labels_dryrun", FOLDER / "event_labels_dryrun.py")
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)


def test_labels_from_the_text_on_official_pictures():
    assert job.classify(["SAMPLE", "REGIONALS", "ONE PIECE"]) == ("PARTICIPATION", "Regionals")
    assert job.classify(["REGIONALS", "ONE PIECE", "FINALIST"]) == ("FINALIST", "Regionals")
    assert job.classify(["REGIONALS", "Champion"]) == ("CHAMPION", "Regionals")
    assert job.classify(["STORE CHAMPIONSHIP"]) == ("PARTICIPATION", "Store Championship")   # an event, not a winner
    assert job.classify(["TREASURE CUP", "TOP 8"])[0] == "TOP"
    assert job.classify(["Kid & Killer", "EB01-003"]) == ("NO_EVENT_TEXT", None)
    assert job.classify([]) == ("UNREADABLE", None)
    assert job.proposed_label("FINALIST", "Regionals") == "Regionals Finalist"
    assert job.proposed_label("PARTICIPATION", "Regionals") == "Regionals"
    assert job.proposed_label("NO_EVENT_TEXT", None) is None


def test_the_dry_run_reads_only_and_counts_every_label():
    bench = (FOLDER / "picture_benchmark_readonly.py").read_text(encoding="utf-8")
    assert 'os.environ.get("TCG_BENCHMARK_MODE", "").strip().upper() == "EVENT_LABELS"' in bench
    import picture_benchmark_readonly as b
    assert b.statements_are_reads([job.PROMO_SQL])
    source = (FOLDER / "event_labels_dryrun.py").read_text(encoding="utf-8").lower()
    assert "insert into" not in source and "update tcg" not in source and "readonly_snapshot=true" in source
    rows = [{"provider_id": "EB01-003_p3", "language": "English", "label": "FINALIST", "display": "Regionals Finalist"},
            {"provider_id": "EB01-003_p2", "language": "English", "label": "PARTICIPATION", "display": "Regionals"},
            {"provider_id": "P-001_p1", "language": "Japanese", "label": "NO_EVENT_TEXT", "display": None}]
    report = job.summarise(rows, {"x": {"HTTP_429": 1}})
    assert report["labels"]["FINALIST"] == 1 and report["labels"]["NO_EVENT_TEXT"] == 1
    assert report["labels_by_language"]["Japanese"] == {"NO_EVENT_TEXT": 1}
    assert len(report["proposed"]) == 2 and report["fetch_failures_by_host"] == {"x": {"HTTP_429": 1}}


def test_pass_two_reads_the_logo_areas_enlarged_and_reports_the_known_check():
    from PIL import Image
    crops = job.logo_crops(Image.new("RGB", (600, 838)))
    assert len(crops) == 3 and crops[0].size == (round(240 * job.LOGO_UPSCALE), round(184 * job.LOGO_UPSCALE))
    source = (FOLDER / "event_labels_dryrun.py").read_text(encoding="utf-8")
    assert 'report["check"]' in source and job.CHECK_IDS == ("EB01-003_p2", "EB01-003_p3", "EB01-003_p4")
