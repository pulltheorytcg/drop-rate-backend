"""One-off strip training job (Plan 25 step d; owner yes 6 Dec 2026): its safety rules, without running it."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("strip_training_job", ROOT / "tools/strip_training_job/strip_training_job.py")
job = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = job
spec.loader.exec_module(job)
DOCKERFILE = (ROOT / "Dockerfile.strip-training").read_text(encoding="utf-8")
SOURCE = (ROOT / "tools/strip_training_job/strip_training_job.py").read_text(encoding="utf-8")


def test_it_does_nothing_unless_switched_on(monkeypatch, tmp_path):
    monkeypatch.delenv("TCG_STRIP_JOB_ENABLED", raising=False)
    monkeypatch.setenv("TCG_STRIP_DATA_DIR", str(tmp_path))
    assert job.main([]) == 0 and not any(tmp_path.iterdir())


def test_a_finished_run_is_not_repeated(monkeypatch, tmp_path):
    monkeypatch.setenv("TCG_STRIP_JOB_ENABLED", "yes")
    monkeypatch.setenv("TCG_STRIP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TCG_STRIP_JOB_MODE", "pilot")
    (tmp_path / "done-pilot.json").write_text("{}")
    monkeypatch.setattr(job, "read_manifest_rows", lambda: pytest.fail("must not start again"))
    assert job.main([]) == 0


def test_the_time_limits_cannot_be_raised_past_the_owners_cap():
    full = job.plan_for({"TCG_STRIP_JOB_MODE": "full", "TCG_STRIP_JOB_MAX_TRAIN_HOURS": "99",
                         "TCG_STRIP_JOB_MAX_TOTAL_HOURS": "99", "TCG_STRIP_JOB_EPOCHS": "500"})
    assert full["train_s"] == 12 * 3600 and full["total_s"] == 14 * 3600 and full["epochs"] == job.MAX_EPOCHS
    pilot = job.plan_for({})
    assert pilot["mode"] == "pilot" and pilot["epochs"] == 1 and pilot["train_s"] == 2 * 3600
    assert pilot["total_s"] == 4 * 3600
    with pytest.raises(SystemExit):
        job.plan_for({"TCG_STRIP_JOB_MODE": "forever"})
    # The watchdog kills the whole job at the total limit; each step has its own limit too.
    assert "start_watchdog(plan[\"total_s\"])" in SOURCE and "os.killpg(os.getpgrp(), signal.SIGKILL)" in SOURCE
    assert "train_budget = min(plan[\"train_s\"], left() - FINISH_RESERVE_S - COMPARE_RESERVE_S)" in SOURCE


def test_the_library_is_read_read_only():
    assert job.is_read_only(job.MANIFEST_SQL)
    assert not job.is_read_only("select 1; delete from tcg.reference_cards")
    assert "readonly_snapshot=True" in SOURCE
    assert "tcg.reference_cards" in job.MANIFEST_SQL and "recognition" not in job.MANIFEST_SQL


def test_only_the_model_and_the_report_are_uploaded():
    upload = SOURCE[SOURCE.index("def upload("):SOURCE.index("def main(")]
    assert 'put_verified_file(model, category="exports"' in upload and "put_job_state(" in upload
    assert upload.count("storage.put_") == 2                      # nothing else: no pictures, no crops
    assert "pictures" not in upload and "crops" not in upload


def test_shards_share_the_pictures_and_merge_their_labels(tmp_path):
    rows = [{"system_code": "ONE_PIECE_CARD_GAME", "language": "English", "provider_id": f"OP01-{n:03d}",
             "card_number": f"OP01-{n:03d}", "image_url": f"https://en.onepiece-cardgame.com/{n}.png"} for n in range(1, 31)]
    manifest, shards, counts = job.write_manifests(rows, tmp_path, 3)
    assert counts == {"ONE_PIECE_CARD_GAME": 30} and len(shards) == 3
    assert sum(len(s.read_text().splitlines()) - 1 for s in shards) == 30
    (shards[1].parent / "rec_gt_train.txt").write_text("train/ONE_PIECE_CARD_GAME/x_00.jpg\tOP01-002\n")
    assert job.merge_labels(tmp_path, shards) == {"train": 1, "val": 0}
    assert (tmp_path / "rec_gt_train.txt").read_text() == "shards/1/train/ONE_PIECE_CARD_GAME/x_00.jpg\tOP01-002\n"


def test_training_is_a_cpu_fine_tune_from_the_published_weights():
    overrides = job.training_overrides(Path("/data"), Path("/data/runs/pilot"), 1, 2000)
    assert "Global.use_gpu=False" in overrides and "Global.epoch_num=1" in overrides
    assert any(o.startswith("Global.pretrained_model=") for o in overrides)
    assert job.best_accuracy("... best metric, acc: 0.81, x\n... best metric, acc: 0.9375, y") == 0.9375
    assert "PADDLEOCR_COMMIT=2172c14bf65ceacf37a839ebbe61117a6339a865" in DOCKERFILE
    assert "5f1044f65356ce2a431e27bb127936c16667c697263333cb8630f3f980dabc8c" in (ROOT / "tools/strip_training_job/fetch_weights.py").read_text(encoding="utf-8")
    assert "python /opt/fetch_weights.py" in DOCKERFILE and "urlretrieve" not in DOCKERFILE
    assert "restart policy NEVER" in DOCKERFILE


def test_the_job_fits_a_5_gb_volume():
    """6 Dec 2026: the Railway volume is 5 GB. Pictures are cut CHUNK at a time and deleted once cut,
    only the latest and best checkpoints are kept, and the job stops cleanly when the disk is nearly full."""
    assert '"--chunk", str(CHUNK), "--discard-pictures"' in SOURCE and '"STRIP_FETCH_PER_HOST": FETCH_PER_HOST' in SOURCE and job.FETCH_PER_HOST == "2"
    assert "--fetch-only" not in SOURCE                             # no stage that keeps every picture
    overrides = job.training_overrides(Path("/data"), Path("/data/runs/full"), 10, 2000)
    assert "Global.save_epoch_step=11" in overrides                 # no per-epoch checkpoint copies
    assert "shutil.disk_usage(data).free < MIN_FREE_FOR_TRAINING" in SOURCE and 'report["status"] = "LOW_DISK"' in SOURCE


def test_every_step_is_said_on_stdout_with_a_heartbeat_and_a_failed_steps_log_tail(tmp_path, capsys):
    """6 Dec 2026: the first pilot printed nothing after "Starting Container", then sat at 0 CPU."""
    shard_log = tmp_path / "build-0.log"
    shard_log.write_text("x\n2026 INFO cards 300/2500 done in 90s fetched=300 errors=2\n", encoding="utf-8")
    job._now["data"] = tmp_path
    began = job.begin_step("build", [shard_log])
    beat = job.heartbeat_line()
    assert "HEARTBEAT step=build" in beat and "disk_free=" in beat and "cards 300/2500" in beat
    failed = tmp_path / "train-pilot.log"
    failed.write_text("\n".join(f"line {i}" for i in range(100)), encoding="utf-8")
    job.step_end("train", began, "FAILED", failed)
    out = capsys.readouterr().out
    assert "STRIP_JOB STEP_START build" in out and "STRIP_JOB STEP_END train outcome=FAILED" in out
    assert "line 99" in out and "line 59" not in out                  # the last 40 lines only
    assert job.last_line(tmp_path / "missing.log") == "-"


def test_the_library_read_has_a_time_limit_and_the_loaders_avoid_shared_memory():
    assert job.MANIFEST_TIMEOUT_S <= 600 and "asyncio.wait_for(read_manifest_rows(), MANIFEST_TIMEOUT_S)" in SOURCE
    overrides = job.training_overrides(Path("/data"), Path("/data/runs/pilot"), 1, 100)
    assert "Train.loader.use_shared_memory=False" in overrides and "Eval.loader.use_shared_memory=False" in overrides
    assert job.HEARTBEAT_S == 60 and "start_heartbeat()" in SOURCE


def test_the_pilot_takes_a_few_hundred_cards_a_game_cut_ones_first_in_their_own_shards(tmp_path):
    """7 Dec 2026: the first pilot would not reach training in 4 h at 0.2 cards/s per shard."""
    sys.path.insert(0, str(ROOT / "tools" / "strip_training_set"))
    import build_strip_set as builder
    rows = [{"system_code": game, "language": "English", "provider_id": f"{game[:2]}-{i}", "card_number": f"OP01-{i:03d}",
             "image_url": f"https://img.example/{game}/{i}.png"} for game in ("ONE_PIECE_CARD_GAME", "POKEMON_TCG") for i in range(1, 121)]
    full_manifest, full_shards, full_counts = job.write_manifests(rows, tmp_path, 3)
    assert full_counts == {"ONE_PIECE_CARD_GAME": 120, "POKEMON_TCG": 120}
    layout = {line.split("\t")[2]: k for k, shard in enumerate(full_shards)
              for line in shard.read_text(encoding="utf-8").splitlines()[1:]}
    # Some One Piece cards are already cut on the volume, in their shard's folder.
    cut = [c for c in builder.read_manifest(full_manifest.read_text(encoding="utf-8").splitlines())
           if c.system == "ONE_PIECE_CARD_GAME"][-7:]
    for card in cut:
        path = builder.crop_path(tmp_path / "shards" / str(layout[card.provider_id]), card)
        path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b"png")
    _, shards, counts = job.write_manifests(rows, tmp_path, 3, per_game=50)
    assert counts == {"ONE_PIECE_CARD_GAME": 50, "POKEMON_TCG": 50}
    pilot = {line.split("\t")[2]: k for k, shard in enumerate(shards) for line in shard.read_text(encoding="utf-8").splitlines()[1:]}
    assert all(card.provider_id in pilot for card in cut), "cut cards are taken first"
    assert all(pilot[p] == layout[p] for p in pilot), "every card stays in the shard that holds its crop"
    assert job.plan_for({"TCG_STRIP_JOB_MODE": "pilot"})["per_game"] == job.PILOT_PER_GAME == 300
    assert job.plan_for({"TCG_STRIP_JOB_MODE": "full"})["per_game"] == job.PER_GAME_LIMIT
    assert job.plan_for({"TCG_STRIP_JOB_MODE": "pilot", "TCG_STRIP_JOB_PER_GAME": "9"})["per_game"] == 50


def test_the_training_environment_is_checked_when_the_image_is_built():
    """7 Dec 2026: the pilot built its set, then training failed at once: libgomp.so.1 missing for paddle."""
    assert "libgomp1" in DOCKERFILE
    assert "paddle.set_device('cpu')" in DOCKERFILE and "paddle.matmul" in DOCKERFILE
    assert "import tools.program, ppocr.data, paddle2onnx" in DOCKERFILE
    assert "run_check" not in DOCKERFILE.split("paddle.set_device")[1]     # run_check segfaulted on the builder


def test_the_training_venv_has_setuptools_for_paddle():
    """7 Dec 2026: the build check failed: paddle.utils.cpp_extension imports setuptools (none in a 3.12 venv)."""
    reqs = (ROOT / "requirements-strip-training.txt").read_text(encoding="utf-8")
    assert "setuptools==" in reqs and "wheel==" in reqs
    assert reqs.index("setuptools==") < reqs.index("paddlepaddle==")


def test_only_a_finished_run_is_marked_done():
    """7 Dec 2026: an INCOMPLETE pilot wrote done-pilot.json and the next start refused to run."""
    tail = SOURCE.split("upload(model, report, mode)")[-1]
    assert 'if report["status"] == "DONE":' in tail and tail.index('if report["status"] == "DONE":') < tail.index("marker.write_text")


def test_bad_label_lines_are_dropped_before_training(tmp_path):
    """7 Dec 2026: training stopped with "list index out of range" right after reading the label file."""
    (tmp_path / "shards/0/crops").mkdir(parents=True)
    (tmp_path / "shards/0/crops/a.png").write_bytes(b"png")
    (tmp_path / "rec_gt_train.txt").write_text(
        "shards/0/crops/a.png\tOP01-001\nshards/0/crops/a.png OP01-001\nshards/0/crops/missing.png\tOP01-002\n"
        "shards/0/crops/a.png\t\n", encoding="utf-8")
    assert job.validate_labels(tmp_path) == {"train": 3}
    assert (tmp_path / "rec_gt_train.txt").read_text(encoding="utf-8") == "shards/0/crops/a.png\tOP01-001\n"


def test_training_uses_small_batches_and_reports_the_exit_code():
    """7 Dec 2026: batch 32 with 2 workers was still killed at 30 s (exit -9, 7.05 GB of 8 GB)."""
    overrides = job.training_overrides(Path("/data"), Path("/data/runs/pilot"), 1, 100)
    assert "Train.loader.batch_size_per_card=16" in overrides and "Train.loader.num_workers=0" in overrides
    assert "Eval.loader.batch_size_per_card=32" in overrides and "Eval.loader.num_workers=0" in overrides
    assert not any(o.startswith("Train.sampler.") for o in overrides)   # the lean config has no sampler
    assert 'str(LEAN_CONFIG_SCRIPT), BASE_CONFIG, str(lean_config)' in SOURCE
    assert '"tools/train.py", "-c", str(lean_config)' in SOURCE
    assert "exit={LAST_EXIT['code']}" in SOURCE and 'LAST_EXIT["code"] = process.wait(' in SOURCE


def test_the_lean_config_trains_at_one_size_without_extra_pictures_or_workers():
    """7 Dec 2026: the pilot was killed at 30 s (7.05 GB of 8 GB). The copy of en_PP-OCRv4_rec.yml the
    job trains with (pinned commit's Train/Eval sections, trimmed) has no multi-scale sampler, no
    RecConAug, a fixed 48x320 resize before KeepKeys, no loader workers and small batches."""
    sys.path.insert(0, str(ROOT / "tools" / "strip_training_job"))
    import lean_config  # noqa: PLC0415

    keep = {"KeepKeys": {"keep_keys": ["image", "label_ctc", "label_gtc", "length", "valid_ratio"]}}
    config = {
        "Global": {"max_text_length": 25},
        "Train": {"dataset": {"name": "MultiScaleDataSet", "ds_width": False, "ext_op_transform_idx": 1,
                              "transforms": [{"DecodeImage": {"img_mode": "BGR"}},
                                             {"RecConAug": {"prob": 0.5, "ext_data_num": 2}}, {"RecAug": None},
                                             {"MultiLabelEncode": {"gtc_encode": "NRTRLabelEncode"}}, keep]},
                  "sampler": {"name": "MultiScaleSampler", "scales": [[320, 32], [320, 48], [320, 64]], "first_bs": 96},
                  "loader": {"shuffle": True, "batch_size_per_card": 96, "drop_last": True, "num_workers": 8}},
        "Eval": {"dataset": {"name": "SimpleDataSet"}, "loader": {"batch_size_per_card": 128, "num_workers": 4}},
    }
    out = lean_config.lean(config, 16, 32)
    train = out["Train"]
    assert "sampler" not in train and train["dataset"]["name"] == "SimpleDataSet" and "ds_width" not in train["dataset"]
    assert [next(iter(op)) for op in train["dataset"]["transforms"]] == [
        "DecodeImage", "RecAug", "MultiLabelEncode", "RecResizeImg", "KeepKeys"]
    assert train["dataset"]["transforms"][3] == {"RecResizeImg": {"image_shape": [3, 48, 320]}}
    assert train["loader"]["batch_size_per_card"] == 16 and train["loader"]["num_workers"] == 0
    assert out["Eval"]["loader"]["batch_size_per_card"] == 32 and out["Eval"]["loader"]["num_workers"] == 0
    assert out["Global"] == {"max_text_length": 25}
    assert "COPY tools/strip_training_job /app/tools/strip_training_job" in DOCKERFILE


def test_step6_compares_the_trained_reader_with_rapidocr_on_the_held_out_strips(tmp_path):
    """7 Dec 2026: the pilot's report had no RapidOCR baseline or time per strip, which step 6 needs."""
    sys.path.insert(0, str(ROOT / "tools" / "strip_training_job"))
    import numpy as np  # noqa: PLC0415
    import compare_strips as cs  # noqa: PLC0415

    chars = ["blank", "0", "1", "-", "O", "P", " "]
    steps = np.zeros((7, len(chars)))
    for t, k in enumerate([4, 4, 0, 5, 1, 1, 0]):                 # O O _ P 0 0 _ -> "OP0"
        steps[t, k] = 1.0
    assert cs.ctc_decode(steps, chars) == "OP0"
    assert cs.label_key("op01-0O2") == "OP01-002" and cs.right("OP01 002", "OP01-002") is False

    folder = tmp_path / "train" / "ONE_PIECE_CARD_GAME"
    folder.mkdir(parents=True)
    for name in ("a_00.jpg", "a_01.jpg", "b_00.jpg", "b_01.jpg"):
        (folder / name).write_bytes(b"x")
    (tmp_path / "rec_gt_val.txt").write_text(
        "".join(f"train/ONE_PIECE_CARD_GAME/{n}\t{'OP01-001' if n[0] == 'a' else 'OP01-002'}\n"
                for n in ("a_00.jpg", "a_01.jpg", "b_00.jpg", "b_01.jpg"))
        + "train/ONE_PIECE_CARD_GAME/missing_00.jpg\tOP01-003\n", encoding="utf-8")
    rows = cs.read_labels(tmp_path, "rec_gt_val.txt", 0)
    assert len(rows) == 4                                              # the missing picture is left out
    labels = {path.name: label for path, label in rows}
    readers = {"rapidocr_rec": lambda image: "OP01-001" if image == "a_00.jpg" else "",
               "trained": lambda image: labels[image]}
    result = cs.compare(rows, readers, lambda path: path.name)
    assert result["all"]["trained"]["exact_pct"] == 100.0 and result["all"]["rapidocr_rec"]["exact_pct"] == 25.0
    assert result["clean"]["rapidocr_rec"]["exact_pct"] == 50.0 and result["clean_strips"] == 2
    verdict = cs.step6(result, True)
    assert verdict["beats_rapidocr_by_points"] == 75.0 and verdict["accuracy_ok"] and verdict["passes"]
    assert cs.step6(result, False)["passes"] is False                 # over the storage cap
    result["all"]["trained"]["exact_pct"] = 29.0
    assert cs.step6(result, True)["passes"] is False                  # under 5 points better
    assert cs.STEP6_MARGIN_POINTS == 5.0 and cs.STEP6_MAX_SECONDS == 0.5


def test_the_job_runs_the_comparison_after_export_and_can_run_it_alone():
    assert job.plan_for({"TCG_STRIP_JOB_COMPARE_ONLY": "yes"})["compare_only"] is True
    assert job.plan_for({})["compare_only"] is False
    assert 'report["compare"] = run_compare(' in SOURCE and 'f"{mode}-compare")' in SOURCE
    assert '"--dict", str(PADDLEOCR / "ppocr" / "utils" / "en_dict.txt")' in SOURCE


def test_training_uses_every_cpu_and_keeps_a_checkpoint_every_100_steps(tmp_path):
    """7 Dec 2026: the second pilot ran Paddle's math on one thread (14.8 s a batch of 16) and was
    stopped at its 2 h limit at step 480 of 634 with no checkpoint, so nothing was exported."""
    env = job.thread_env(8)
    assert env["FLAGS_paddle_num_threads"] == "8" and env["OMP_NUM_THREADS"] == "8" and env["MKL_NUM_THREADS"] == "8"
    assert "FLAGS_use_mkldnn" not in env and job.thread_env(8, True)["FLAGS_use_mkldnn"] == "1"
    assert job.plan_for({})["threads"] == 8 and job.plan_for({"TCG_STRIP_TRAIN_THREADS": "64"})["threads"] == 16
    assert job.plan_for({"TCG_STRIP_TRAIN_THREADS": "x"})["threads"] == 8 and job.plan_for({})["mkldnn"] is False
    assert "cwd=PADDLEOCR, env=train_env)" in SOURCE and 'run_limited([TRAIN_PYTHON, "-c", THREAD_PROBE]' in SOURCE

    overrides = job.training_overrides(tmp_path, tmp_path / "runs" / "pilot", 1, 634)
    assert "Global.eval_batch_step=[0,100]" in overrides
    assert "Global.eval_batch_step=[0,40]" in job.training_overrides(tmp_path, tmp_path / "r", 1, 40)
    assert any(o.endswith("rec_gt_val_eval.txt']") and o.startswith("Eval.dataset.label_file_list") for o in overrides)
    assert "left() - FINISH_RESERVE_S - COMPARE_RESERVE_S" in SOURCE

    (tmp_path / "rec_gt_val.txt").write_text("".join(f"train/G/c{k}_00.jpg\tN{k}\n" for k in range(1000)), encoding="utf-8")
    first = job.eval_subset(tmp_path, 640).read_text(encoding="utf-8").splitlines()
    assert len(first) == 640 and job.eval_subset(tmp_path, 640).read_text(encoding="utf-8").splitlines() == first

    log_text = ("PADDLE_THREADS {'FLAGS_paddle_num_threads': 8} omp 8 cpus 8 usable 8\n"
                "epoch: [1/1], global_step: 470, lr: 0.0002, acc: 0.84, avg_batch_cost: 14.80, ips: 1.08 samples/s\n"
                "cur metric, acc: 0.8\nepoch: [1/1], global_step: 480, avg_batch_cost: 2.10, ips: 7.61 samples/s\n")
    progress = job.training_progress(log_text)
    assert progress["last_global_step"] == 480 and progress["last_avg_batch_cost_s"] == 2.1
    assert progress["last_images_per_second"] == 7.61 and progress["evaluations"] == 1
    assert progress["paddle_threads_line"].startswith("PADDLE_THREADS")


def test_export_runs_apart_with_the_system_zlib_and_can_run_alone(tmp_path, monkeypatch):
    """7 Dec 2026: the pilot trained (val acc 0.872), then the Paddle export died with SIGABRT
    "free(): invalid pointer" in inflateReset2 (two zlib copies). Export-only mode, from the saved checkpoint."""
    zlib = tmp_path / "libz.so.1"
    zlib.write_bytes(b"")
    monkeypatch.setattr(job, "SYSTEM_ZLIB_CANDIDATES", (str(tmp_path / "missing"), str(zlib)))
    tries = job.export_envs({"PATH": "/bin"})
    assert [name for name, _ in tries] == [f"system_zlib:{zlib}", "plain"]
    assert tries[0][1]["LD_PRELOAD"] == str(zlib) and "LD_PRELOAD" not in tries[1][1]
    assert all(env["OMP_NUM_THREADS"] == "1" for _, env in tries)
    monkeypatch.setattr(job, "SYSTEM_ZLIB_CANDIDATES", (str(tmp_path / "missing"),))
    assert [name for name, _ in job.export_envs({})] == ["plain"]
    assert job.plan_for({"TCG_STRIP_JOB_EXPORT_ONLY": "yes"})["export_only"] is True
    assert job.plan_for({})["export_only"] is False
    assert 'export = export_onnx(weights, data, mode, logs, 1800.0)' in SOURCE        # no build, no training
    assert 'upload(model, report, f"{mode}-export")' in SOURCE
    assert SOURCE.index('if plan["export_only"]:') < SOURCE.index('start_watchdog(plan["total_s"])')
