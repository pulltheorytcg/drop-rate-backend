"""One-off Railway job: build the number-strip training set and fine-tune the free number reader.

Plan 25 step (d), owner yes 6 Dec 2026 (pilot about $0.80; full run capped at 12 h of training and
$12 in all). It runs once and exits; Railway restart policy NEVER.

1. Reads the card-library manifest READ-ONLY (number and public picture link; no seller data).
2. Fetches the pictures and builds the strip set on the job volume (tools/strip_training_set), in
   parallel shards; resumable, so a re-run continues where it stopped.
3. Fine-tunes PaddleOCR's PP-OCRv4 English recogniser on CPU, from the published weights.
4. Exports the model to ONNX (what RapidOCR, the reader we run, loads).
5. Uploads ONLY the model and report.json to the app's private object store, then exits.

Limits (Plan 25): internal use only; the pictures and crops stay on the job volume and are never
uploaded or republished; labels come from the card library only, never CardSight, never a seller's
answer, never the paid reader. The time limits are enforced here, not only by whoever starts it.
Nothing runs unless TCG_STRIP_JOB_ENABLED=yes, and a finished run is not repeated.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from uuid import UUID, uuid4

log = logging.getLogger("strip_training_job")

ROOT = Path(__file__).resolve().parents[2]
BUILDER = ROOT / "tools" / "strip_training_set" / "build_strip_set.py"
TRAIN_PYTHON = os.environ.get("TCG_STRIP_TRAIN_PYTHON", "/opt/train/bin/python")
PADDLEOCR = Path(os.environ.get("TCG_STRIP_PADDLEOCR_DIR", "/opt/PaddleOCR"))
PRETRAINED = Path(os.environ.get("TCG_STRIP_PRETRAINED", "/opt/models/en_PP-OCRv4_rec_train/best_accuracy"))

GAMES = ("ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_FUSION_WORLD", "POKEMON_TCG")
PER_GAME_LIMIT = 5000
AUGMENT = 12
# 7 Dec 2026: the first pilot fetched about 0.2 cards a second per shard and would not reach training
# within its 4 hours. The pilot now takes PILOT_PER_GAME cards a game, cards already cut on the volume
# first, so it reaches training in minutes; the full run keeps PER_GAME_LIMIT and its own shard layout,
# and resumes over restarts (cut cards are never fetched again).
PILOT_PER_GAME = 300
MODES = {"pilot": {"epochs": 1, "train_hours": 2.0, "total_hours": 4.0, "per_game": PILOT_PER_GAME},
         "full": {"epochs": 10, "train_hours": 12.0, "total_hours": 14.0, "per_game": PER_GAME_LIMIT}}
FETCH_PER_HOST = "2"                 # per shard; the builder allows at most 2 (polite to each source)
HARD_MAX_TRAIN_HOURS = 12.0          # owner cap: never more training than this, whatever a variable says
HARD_MAX_TOTAL_HOURS = 14.0
FINISH_RESERVE_S = 30 * 60           # kept back from training for export, report and upload
MAX_EPOCHS = 20
MAX_BUILD_WORKERS = 8
CHUNK = 100                          # cards fetched and cut at a time per shard, pictures then deleted
MIN_FREE_FOR_TRAINING = 1024 ** 3    # 1 GB: two checkpoints, the export and the logs
# 6 Dec 2026: the first pilot printed nothing after "Starting Container" and then sat at 0 CPU. Every
# step now says when it starts and ends on stdout, a heartbeat every HEARTBEAT_S says what is running
# (with each shard's or training's latest log line and the disk free), a failed step prints its log's
# tail, and the library read has a time limit.
HEARTBEAT_S = 60
# 7 Dec 2026: the pilot's training died at 29 s with no Python error (8 GB service; batch 96 with
# multi-scale up to 320x64 and 4 loader workers). Smaller batches and fewer workers.
# 7 Dec 2026, later: batch 32 with 2 workers was still killed at 30 s (exit -9, 7.05 GB of 8 GB).
# Training now uses a low-memory copy of the config (lean_config.py): one fixed 48x320 size instead
# of the multi-scale sampler, no RecConAug, no loader workers, batch 16 and eval batch 32.
TRAIN_BATCH = 16
TRAIN_WORKERS = 0
EVAL_BATCH = 32
BASE_CONFIG = "configs/rec/PP-OCRv4/en_PP-OCRv4_rec.yml"
LEAN_CONFIG_SCRIPT = Path(__file__).resolve().parent / "lean_config.py"
# 7 Dec 2026: step 6 of the overnight instructions compares the trained reader with RapidOCR on the
# held-out strips (exact number, time per strip, storage). compare_strips.py does it on the volume
# after export; TCG_STRIP_JOB_COMPARE_ONLY=yes runs only that on a finished run's model and strips.
COMPARER = Path(__file__).resolve().parent / "compare_strips.py"
COMPARE_LIMIT_S = 30 * 60
COMPARE_RESERVE_S = 20 * 60          # kept back from training for the step-6 comparison
# 7 Dec 2026: the second pilot trained at about 14.8 s per batch of 16 on 8 vCPU (1.08 images/s) and
# was stopped at its 2 h limit at step 480 of 634 with no checkpoint: PaddlePaddle's math library runs
# FLAGS_paddle_num_threads threads, which is 1 unless set. Training and export now get TRAIN_THREADS
# (TCG_STRIP_TRAIN_THREADS, default 8); the train log starts with what Paddle reports. Evaluation
# (and with it the best_accuracy checkpoint) runs every EVAL_EVERY_STEPS steps on at most
# EVAL_MAX_LINES held-out strips, so a run stopped at its time limit still has weights to export.
DEFAULT_TRAIN_THREADS = 8
EVAL_EVERY_STEPS = 100
EVAL_MAX_LINES = 640
LAST_EXIT: dict[str, Any] = {"code": None}
MANIFEST_TIMEOUT_S = 300
LOG_TAIL_LINES = 40
# 6 Dec 2026: the Railway volume is 5 GB. Full pictures (about 0.3-0.6 MB each, 15,000 of them) would
# not fit, so each is deleted once its crop and variants are written; about 1 GB of crops stays.

MANIFEST_SQL = """
select c.system_code, c.language, c.provider_id, c.card_number, c.image_url
from tcg.reference_cards c
where c.system_code = any($1::text[])
  and c.image_url like 'https://%'
  and c.image_url not like '%/preview_%'
  and c.card_number ~ '^([A-Za-z]{1,5}[0-9]{0,3}[A-Za-z]?-[0-9]{2,4}[A-Za-z]?|[0-9]{1,3}/[0-9]{2,3})$'
order by c.system_code, c.provider_id, c.language
"""


def is_read_only(sql: str) -> bool:
    """Only a plain SELECT, with no statement that writes."""
    text = " ".join(sql.split()).lower()
    return text.startswith("select ") and not re.search(
        r"\b(insert|update|delete|merge|truncate|alter|create|drop|grant|revoke|copy|call|do)\b", text)


def _hours(environ: dict[str, str], name: str, default: float, cap: float) -> float:
    try:
        value = float(environ.get(name, "") or default)
    except ValueError:
        value = default
    return max(0.05, min(value, cap))


def plan_for(environ: dict[str, str] | None = None) -> dict[str, Any]:
    """The run's mode, epochs and time limits, clamped to the owner's caps."""
    environ = environ if environ is not None else dict(os.environ)
    mode = environ.get("TCG_STRIP_JOB_MODE", "pilot").strip().lower()
    if mode not in MODES:
        raise SystemExit(f"TCG_STRIP_JOB_MODE must be one of {sorted(MODES)}")
    base = MODES[mode]
    train = _hours(environ, "TCG_STRIP_JOB_MAX_TRAIN_HOURS", base["train_hours"], HARD_MAX_TRAIN_HOURS)
    total = _hours(environ, "TCG_STRIP_JOB_MAX_TOTAL_HOURS", base["total_hours"], HARD_MAX_TOTAL_HOURS)
    try:
        epochs = int(environ.get("TCG_STRIP_JOB_EPOCHS", "") or base["epochs"])
    except ValueError:
        epochs = base["epochs"]
    try:
        workers = int(environ.get("TCG_STRIP_BUILD_WORKERS", "") or 6)
    except ValueError:
        workers = 6
    try:
        per_game = int(environ.get("TCG_STRIP_JOB_PER_GAME", "") or base["per_game"])
    except ValueError:
        per_game = base["per_game"]
    return {"mode": mode, "epochs": max(1, min(epochs, MAX_EPOCHS)), "train_s": train * 3600,
            "per_game": max(50, min(per_game, PER_GAME_LIMIT)),
            "total_s": min(total, HARD_MAX_TOTAL_HOURS) * 3600, "workers": max(1, min(workers, MAX_BUILD_WORKERS)),
            "data_dir": Path(environ.get("TCG_STRIP_DATA_DIR", "/data")),
            "force": environ.get("TCG_STRIP_JOB_FORCE", "").strip().lower() == "yes",
            "compare_only": environ.get("TCG_STRIP_JOB_COMPARE_ONLY", "").strip().lower() == "yes",
            "export_only": environ.get("TCG_STRIP_JOB_EXPORT_ONLY", "").strip().lower() == "yes",
            "threads": train_threads(environ),
            "mkldnn": environ.get("TCG_STRIP_TRAIN_MKLDNN", "").strip().lower() == "yes"}


def train_threads(environ: dict[str, str]) -> int:
    try:
        return max(1, min(int(environ.get("TCG_STRIP_TRAIN_THREADS", "") or DEFAULT_TRAIN_THREADS), 16))
    except ValueError:
        return DEFAULT_TRAIN_THREADS


def thread_env(threads: int, mkldnn: bool = False) -> dict[str, str]:
    """Environment for training and export: every CPU math library told how many threads to use."""
    count = str(threads)
    env = {**os.environ, "OMP_NUM_THREADS": count, "MKL_NUM_THREADS": count, "OPENBLAS_NUM_THREADS": count,
           "FLAGS_paddle_num_threads": count}
    if mkldnn:
        env["FLAGS_use_mkldnn"] = "1"
    return env


THREAD_PROBE = ("import os, paddle; print('PADDLE_THREADS', paddle.get_flags(['FLAGS_paddle_num_threads']), "
                "'omp', os.environ.get('OMP_NUM_THREADS'), 'cpus', os.cpu_count(), "
                "'usable', len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else '-', flush=True)")


def eval_subset(data: Path, limit: int = EVAL_MAX_LINES) -> Path:
    """At most ``limit`` held-out lines for evaluation during training, the same ones on every run
    (chosen by a hash of the path); the step-6 comparison still reads every held-out strip."""
    import hashlib  # noqa: PLC0415
    lines = [line for line in (data / "rec_gt_val.txt").read_text(encoding="utf-8").splitlines() if line.strip()]
    lines.sort(key=lambda line: hashlib.sha1(line.split("\t")[0].encode("utf-8")).hexdigest())
    out = data / "rec_gt_val_eval.txt"
    chosen = lines[:limit]
    out.write_text("\n".join(chosen) + ("\n" if chosen else ""), encoding="utf-8")
    return out


def start_watchdog(total_s: float) -> threading.Timer:
    """Kill the whole job (and every child) at the total deadline, whatever it is doing."""
    def stop() -> None:
        log.error("STRIP_JOB_DEADLINE total_s=%s: stopping", int(total_s))
        try:
            os.killpg(os.getpgrp(), signal.SIGKILL)
        finally:
            os._exit(3)
    timer = threading.Timer(total_s, stop)
    timer.daemon = True
    timer.start()
    return timer


# ------------------------------------------------------------------ what is running (stdout)
_now: dict[str, Any] = {"step": "starting", "since": time.monotonic(), "logs": [], "data": None}


def say(message: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} STRIP_JOB {message}", flush=True)


def last_line(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 4096))
            lines = [line for line in handle.read().decode("utf-8", "replace").splitlines() if line.strip()]
        return lines[-1][:200] if lines else "-"
    except OSError:
        return "-"


def log_tail(path: Path, lines: int = LOG_TAIL_LINES) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return "(no log)"


def begin_step(name: str, logs: Sequence[Path] = ()) -> float:
    _now.update(step=name, since=time.monotonic(), logs=list(logs))
    say(f"STEP_START {name}")
    return time.monotonic()


def step_end(name: str, began: float, outcome: object, failed_log: Path | None = None) -> None:
    say(f"STEP_END {name} outcome={outcome} seconds={round(time.monotonic() - began)}")
    if failed_log is not None:
        say(f"LOG_TAIL {failed_log.name} (last {LOG_TAIL_LINES} lines):\n{log_tail(failed_log)}")


def heartbeat_line() -> str:
    data = _now.get("data")
    free = f"{shutil.disk_usage(data).free // (1024 * 1024)}MB" if data and Path(data).exists() else "?"
    parts = [f"HEARTBEAT step={_now['step']} for={round(time.monotonic() - _now['since'])}s disk_free={free}"]
    for path in _now.get("logs") or []:
        parts.append(f"  {path.name}: {last_line(path)}")
    return "\n".join(parts)


def start_heartbeat() -> threading.Thread:
    def beat() -> None:
        while True:
            time.sleep(HEARTBEAT_S)
            try:
                say(heartbeat_line())
            except Exception as exc:  # noqa: BLE001 - the heartbeat never stops the job
                say(f"HEARTBEAT error={type(exc).__name__}")
    thread = threading.Thread(target=beat, name="strip-heartbeat", daemon=True)
    thread.start()
    return thread


# ------------------------------------------------------------------ manifest (read-only)
async def read_manifest_rows() -> list[dict[str, Any]]:
    """The card library's numbered pictures, through the app's read-only snapshot connection."""
    sys.path.insert(0, str(ROOT / "backend"))
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415

    assert is_read_only(MANIFEST_SQL)
    actor_text = os.environ.get("TCG_STRIP_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_STRIP_ACTOR_USER_ID to the founder's user id (as for the picture benchmark).")
    pool = await create_pool(get_settings(), min_size=1, max_size=1, context="strip_training_job",
                             application_name="strip-training-job")
    try:
        async with user_connection(pool, UUID(actor_text), f"strip-training-job:{uuid4()}",
                                   readonly_snapshot=True) as connection:
            return [dict(row) for row in await connection.fetch(MANIFEST_SQL, list(GAMES))]
    finally:
        await pool.close()


def write_manifests(rows: Sequence[dict[str, Any]], data: Path, workers: int,
                    per_game: int = PER_GAME_LIMIT) -> tuple[Path, list[Path], dict]:
    """The sampled manifest (same rule as the builder: up to PER_GAME_LIMIT a game, fixed seed) and
    one shard per build worker.

    Every card keeps the shard the full sample gives it, so a smaller run (the pilot, per_game) reuses
    the crops already on the volume: it takes cut cards first, then the rest in sample order."""
    sys.path.insert(0, str(BUILDER.parent))
    import build_strip_set as builder  # noqa: PLC0415 - standard library only at import

    header = "system_code\tlanguage\tprovider_id\tcard_number\timage_url"
    lines = [header] + ["\t".join(str(row[k] or "") for k in ("system_code", "language", "provider_id",
                                                             "card_number", "image_url")) for row in rows]
    cards = builder.read_manifest(lines)
    rng, grouped = random.Random(builder.SEED), defaultdict(list)
    for card in cards:
        grouped[card.system].append(card)
    chosen = [c for system in sorted(grouped) for c in rng.sample(grouped[system], min(PER_GAME_LIMIT, len(grouped[system])))]
    by_key = {f"{c.system}\t{c.language}\t{c.provider_id}": c for c in chosen}
    keep = [line for line in lines[1:] if "\t".join(line.split("\t")[:3]) in by_key]
    data.mkdir(parents=True, exist_ok=True)
    manifest = data / "manifest.tsv"
    manifest.write_text("\n".join([header, *keep]) + "\n", encoding="utf-8")
    shard_of = {"\t".join(line.split("\t")[:3]): i % workers for i, line in enumerate(keep)}
    if per_game < PER_GAME_LIMIT:
        def cut(card) -> bool:
            out = data / "shards" / str(shard_of[f"{card.system}\t{card.language}\t{card.provider_id}"])
            return builder.crop_path(out, card).exists()
        picked = set()
        for system in sorted(grouped):
            ours = [c for c in chosen if c.system == system]
            ordered = [c for c in ours if cut(c)] + [c for c in ours if not cut(c)]
            picked.update(f"{c.system}\t{c.language}\t{c.provider_id}" for c in ordered[:per_game])
        keep = [line for line in keep if "\t".join(line.split("\t")[:3]) in picked]
        chosen = [c for c in chosen if f"{c.system}\t{c.language}\t{c.provider_id}" in picked]
        manifest.write_text("\n".join([header, *keep]) + "\n", encoding="utf-8")
    shards = []
    for k in range(workers):
        path = data / "shards" / f"{k}" / "manifest.tsv"
        path.parent.mkdir(parents=True, exist_ok=True)
        part = [line for line in keep if shard_of["\t".join(line.split("\t")[:3])] == k]
        path.write_text("\n".join([header, *part]) + "\n", encoding="utf-8")
        shards.append(path)
    counts = {system: len([c for c in chosen if c.system == system]) for system in sorted(grouped)}
    return manifest, shards, counts


def disk_report(data: Path) -> dict[str, int]:
    """Megabytes used and free on the job volume, for the report."""
    usage = shutil.disk_usage(data)
    return {"used_mb": usage.used // (1024 * 1024), "free_mb": usage.free // (1024 * 1024)}


def merge_labels(data: Path, shards: Sequence[Path]) -> dict[str, int]:
    """One train and one val label file, with each shard's image paths made relative to the data folder."""
    totals = {}
    for split in ("train", "val"):
        merged = []
        for shard in shards:
            source = shard.parent / f"rec_gt_{split}.txt"
            if source.exists():
                prefix = shard.parent.relative_to(data).as_posix()
                merged += [f"{prefix}/{line}" for line in source.read_text(encoding="utf-8").splitlines() if line.strip()]
        (data / f"rec_gt_{split}.txt").write_text("\n".join(merged) + ("\n" if merged else ""), encoding="utf-8")
        totals[split] = len(merged)
    return totals


# ------------------------------------------------------------------ training
def validate_labels(data: Path) -> dict[str, int]:
    """Keep only well-formed label lines: "<image path>\t<label>", a non-empty label, an image that exists.
    7 Dec 2026: PaddleOCR stopped with "list index out of range" right after reading rec_gt_train.txt,
    which is what a line without its tab does."""
    dropped = {}
    for split in ("train", "val"):
        path = data / f"rec_gt_{split}.txt"
        if not path.exists():
            continue
        kept, bad = [], 0
        for line in path.read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and parts[0].strip() and parts[1].strip() and (data / parts[0]).exists():
                kept.append(line)
            else:
                bad += 1
        path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
        dropped[split] = bad
    return dropped


def training_overrides(data: Path, run_dir: Path, epochs: int, steps_per_epoch: int) -> list[str]:
    """PaddleOCR -o overrides on configs/rec/PP-OCRv4/en_PP-OCRv4_rec.yml for a CPU fine-tune."""
    return [
        "Global.use_gpu=False", "Global.distributed=False", f"Global.epoch_num={epochs}",
        f"Global.save_model_dir={run_dir}", f"Global.pretrained_model={PRETRAINED}",
        # Only latest and best_accuracy are kept (each about 100 MB): no per-epoch copies on a 5 GB volume.
        f"Global.save_epoch_step={epochs + 1}", "Global.print_batch_step=50", "Global.use_visualdl=False",
        # A best_accuracy checkpoint at every evaluation, every EVAL_EVERY_STEPS steps.
        f"Global.eval_batch_step=[0,{max(1, min(EVAL_EVERY_STEPS, steps_per_epoch))}]",
        "Optimizer.lr.learning_rate=0.0002", "Optimizer.lr.warmup_epoch=0",
        f"Train.dataset.data_dir={data}", f"Train.dataset.label_file_list=['{data / 'rec_gt_train.txt'}']",
        # Shared memory off: Paddle's loader workers hang silently on a container's small /dev/shm.
        f"Train.loader.num_workers={TRAIN_WORKERS}", "Train.loader.use_shared_memory=False",
        # No Train.sampler: the lean config has none (a fixed size instead of the multi-scale sampler).
        f"Train.loader.batch_size_per_card={TRAIN_BATCH}",
        f"Eval.loader.batch_size_per_card={EVAL_BATCH}",
        f"Eval.dataset.data_dir={data}", f"Eval.dataset.label_file_list=['{data / 'rec_gt_val_eval.txt'}']",
        f"Eval.loader.num_workers={TRAIN_WORKERS}", "Eval.loader.use_shared_memory=False",
    ]


def run_limited(command: Sequence[str], seconds: float, log_file: Path, cwd: Path | None = None,
                env: dict[str, str] | None = None) -> str:
    """Run one step in its own process group; stop it at the time limit. Returns DONE, FAILED or TIMED_OUT."""
    with log_file.open("a", encoding="utf-8") as out:
        if env is None and "build_strip_set" in " ".join(command):
            env = {**os.environ, "OMP_NUM_THREADS": "1"}
        process = subprocess.Popen(list(command), cwd=cwd, stdout=out, stderr=subprocess.STDOUT,
                                   start_new_session=True, env=env)
        try:
            # The exit code is kept for the STEP_END line: a negative code is the signal (-9: killed,
            # usually out of memory), which leaves no Python error in the log.
            LAST_EXIT["code"] = process.wait(timeout=max(1.0, seconds))
            return "DONE" if LAST_EXIT["code"] == 0 else "FAILED"
        except subprocess.TimeoutExpired:
            LAST_EXIT["code"] = "timeout"
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
            return "TIMED_OUT"


def best_accuracy(train_log: str) -> float | None:
    """The best validation accuracy PaddleOCR logged ("best metric, acc: 0.93...")."""
    found = re.findall(r"best metric,\s*acc:\s*([0-9.]+)", train_log)
    return float(found[-1]) if found else None


# 7 Dec 2026: the pilot trained (val acc 0.872), then the Paddle export died with SIGABRT "free(): invalid
# pointer" in inflateReset2: two zlib copies in one process (OpenCV's wheel bundles its own; Paddle uses
# the system's). The export now runs in its own process with the system zlib preloaded, so every library
# uses that one copy, and one thread for OpenMP; if that still fails it is tried once more without the
# preload. TCG_STRIP_JOB_EXPORT_ONLY=yes runs only export, ONNX conversion and the step-6 comparison from
# the saved checkpoint: no build, no training.
SYSTEM_ZLIB_CANDIDATES = ("/lib/x86_64-linux-gnu/libz.so.1", "/usr/lib/x86_64-linux-gnu/libz.so.1",
                          "/lib/aarch64-linux-gnu/libz.so.1", "/usr/lib/libz.so.1")


def export_envs(base: dict[str, str] | None = None) -> list[tuple[str, dict[str, str]]]:
    """The environments the Paddle export is tried in, in order: system zlib preloaded, then plain."""
    base = dict(base if base is not None else os.environ)
    base.update(OMP_NUM_THREADS="1", MKL_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
    zlib = next((path for path in SYSTEM_ZLIB_CANDIDATES if Path(path).exists()), None)
    tries = []
    if zlib:
        preload = " ".join(x for x in (zlib, base.get("LD_PRELOAD", "")) if x)
        tries.append((f"system_zlib:{zlib}", {**base, "LD_PRELOAD": preload}))
    tries.append(("plain", base))
    return tries


def export_onnx(weights: Path, data: Path, mode: str, logs: Path, seconds: float) -> dict[str, Any]:
    """Paddle inference export (each environment of export_envs until one works), then paddle2onnx."""
    inference = data / "export" / mode
    onnx = data / f"strip-reader-{mode}.onnx"
    attempts = []
    exported = "SKIPPED"
    for name, env in export_envs():
        shutil.rmtree(inference, ignore_errors=True)
        exported = run_limited([TRAIN_PYTHON, "tools/export_model.py", "-c", BASE_CONFIG,
                                "-o", f"Global.pretrained_model={weights}", f"Global.save_inference_dir={inference}",
                                "Global.use_gpu=False", "Global.distributed=False"],
                               min(1200.0, seconds), logs / "export.log", cwd=PADDLEOCR, env=env)
        attempts.append({"env": name, "status": exported, "exit": LAST_EXIT["code"]})
        if exported == "DONE" and (inference / "inference.pdmodel").exists():
            break
    converted = "SKIPPED"
    if exported == "DONE":
        converted = run_limited([TRAIN_PYTHON, "-m", "paddle2onnx.command", "--model_dir", str(inference),
                                 "--model_filename", "inference.pdmodel", "--params_filename", "inference.pdiparams",
                                 "--save_file", str(onnx), "--opset_version", "11"],
                                min(900.0, seconds), logs / "export.log", env=export_envs()[0][1])
    return {"paddle": exported, "onnx": converted, "attempts": attempts,
            "model": onnx if converted == "DONE" and onnx.exists() else None}


def run_compare(data: Path, mode: str, model: Path, storage_ok: bool | None, seconds: float, logs: Path) -> dict[str, Any]:
    """Step 6: the trained reader against RapidOCR on the held-out strips (compare_strips.py)."""
    out = data / f"compare-{mode}.json"
    out.unlink(missing_ok=True)
    storage = {True: "yes", False: "no"}.get(storage_ok, "unknown")
    step_mark = begin_step("compare", [logs / "compare.log"])
    status = run_limited([TRAIN_PYTHON, str(COMPARER), "--data", str(data), "--model", str(model),
                          "--dict", str(PADDLEOCR / "ppocr" / "utils" / "en_dict.txt"),
                          "--storage-ok", storage, "--out", str(out)],
                         max(60.0, seconds), logs / "compare.log", cwd=PADDLEOCR)
    result = json.loads(out.read_text(encoding="utf-8")) if status == "DONE" and out.exists() else {"status": status}
    step_end("compare", step_mark, f"{status} step6={result.get('step6')}", None if status == "DONE" else logs / "compare.log")
    return result


def training_progress(train_log: str) -> dict[str, Any]:
    """How far training got and how fast, from PaddleOCR's log, for a run stopped at its time limit too."""
    steps = re.findall(r"global_step:\s*(\d+)", train_log)
    costs = re.findall(r"avg_batch_cost:\s*([0-9.]+)", train_log)
    ips = re.findall(r"ips:\s*([0-9.]+)", train_log)
    threads = re.findall(r"^PADDLE_THREADS .*$", train_log, flags=re.M)
    return {"last_global_step": int(steps[-1]) if steps else None,
            "last_avg_batch_cost_s": float(costs[-1]) if costs else None,
            "last_images_per_second": float(ips[-1]) if ips else None,
            "evaluations": len(re.findall(r"cur metric,", train_log)),
            "paddle_threads_line": threads[-1][:200] if threads else None}


def upload(model: Path | None, report: dict[str, Any], mode: str) -> dict[str, Any]:
    """Only the model file and the report go to the private object store; nothing else ever does."""
    sys.path.insert(0, str(ROOT / "backend"))
    from app.object_storage import configured_object_storage  # noqa: PLC0415

    storage = configured_object_storage()
    if storage is None:
        raise SystemExit("The private object store is not configured (TCG_OBJECT_STORE_* variables).")
    if model is not None:
        report["model"] = storage.put_verified_file(model, category="exports", content_type="application/octet-stream")
    storage.put_job_state(f"strip-reader-{mode}", json.dumps(report, indent=2, default=str).encode("utf-8"))
    return report


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
    if os.environ.get("TCG_STRIP_JOB_ENABLED", "").strip().lower() != "yes":
        log.warning("STRIP_JOB_OFF: set TCG_STRIP_JOB_ENABLED=yes to run; exiting without doing anything")
        return 0
    plan = plan_for()
    data, mode = plan["data_dir"], plan["mode"]
    marker = data / f"done-{mode}.json"
    if plan["compare_only"]:
        # A finished run's model and held-out strips are on the volume: compare only, report apart.
        logs = data / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        _now["data"] = data
        model = data / f"strip-reader-{mode}.onnx"
        if not model.exists() or not (data / "rec_gt_val.txt").exists():
            log.error("STRIP_JOB_COMPARE_NOTHING_TO_COMPARE model=%s", model)
            return 5
        result = run_compare(data, mode, model, None, COMPARE_LIMIT_S, logs)
        upload(None, {"mode": f"{mode}-compare", "finished_at": datetime.now(timezone.utc).isoformat(),
                      "compare": result, "disk": disk_report(data)}, f"{mode}-compare")
        return 0 if result.get("step6") else 1
    if plan["export_only"]:
        # The checkpoint a run saved is on the volume: export, convert and compare only (no retraining).
        logs = data / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        _now["data"] = data
        run_dir = data / "runs" / mode
        weights = run_dir / "best_accuracy" if (run_dir / "best_accuracy.pdparams").exists() else run_dir / "latest"
        if not weights.with_suffix(".pdparams").exists():
            log.error("STRIP_JOB_EXPORT_NOTHING_TO_EXPORT weights=%s", weights)
            return 5
        step_mark = begin_step("export", [logs / "export.log"])
        export = export_onnx(weights, data, mode, logs, 1800.0)
        step_end("export", step_mark, f"paddle={export['paddle']} onnx={export['onnx']}",
                 None if export["onnx"] == "DONE" else logs / "export.log")
        model = export.pop("model")
        report = {"mode": f"{mode}-export", "weights": str(weights), "export": export,
                  "train_log_best_val_accuracy": best_accuracy((logs / f"train-{mode}.log").read_text(
                      encoding="utf-8", errors="replace")) if (logs / f"train-{mode}.log").exists() else None}
        if model is not None:
            report["compare"] = run_compare(data, mode, model, None, COMPARE_LIMIT_S, logs)
        report.update(status="DONE" if model is not None else "EXPORT_FAILED",
                      finished_at=datetime.now(timezone.utc).isoformat(), disk=disk_report(data))
        step_mark = begin_step("upload")
        upload(model, report, f"{mode}-export")
        step_end("upload", step_mark, report["status"])
        log.warning("STRIP_JOB_EXPORT_FINISHED mode=%s status=%s step6=%s", mode, report["status"],
                    (report.get("compare") or {}).get("step6"))
        return 0 if model is not None else 1
    if marker.exists() and not plan["force"]:
        log.warning("STRIP_JOB_ALREADY_DONE mode=%s (%s); set TCG_STRIP_JOB_FORCE=yes to run it again", mode, marker)
        return 0
    began = time.monotonic()
    start_watchdog(plan["total_s"])
    left = lambda: plan["total_s"] - (time.monotonic() - began)  # noqa: E731
    report: dict[str, Any] = {"mode": mode, "started_at": datetime.now(timezone.utc).isoformat(), "plan": {
        k: (str(v) if isinstance(v, Path) else v) for k, v in plan.items()},
        "limits": "Internal training only. Pictures never uploaded or republished. Labels from the card library only."}
    logs = data / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    _now["data"] = data
    say(f"START mode={mode} epochs={plan['epochs']} train_h={plan['train_s'] / 3600:.1f} "
        f"total_h={plan['total_s'] / 3600:.1f} workers={plan['workers']}")
    start_heartbeat()

    began_step = begin_step("manifest")
    try:
        rows = asyncio.run(asyncio.wait_for(read_manifest_rows(), MANIFEST_TIMEOUT_S))
    except asyncio.TimeoutError:
        step_end("manifest", began_step, f"TIMED_OUT after {MANIFEST_TIMEOUT_S}s")
        report["status"] = "MANIFEST_TIMED_OUT"
        upload(None, report, mode)
        return 4
    manifest, shards, chosen = write_manifests(rows, data, plan["workers"], plan["per_game"])
    report["manifest"] = {"library_rows": len(rows), "chosen": chosen}
    step_end("manifest", began_step, f"rows={len(rows)} chosen={chosen}")

    # Each shard fetches and cuts its cards CHUNK at a time and deletes each full picture once cut
    # (one fetch per host per shard), so the volume holds crops, not pictures.
    build_logs = [logs / f"build-{k}.log" for k in range(len(shards))]
    step_mark = begin_step("build", build_logs)
    processes = [subprocess.Popen([TRAIN_PYTHON, str(BUILDER), "--manifest", str(shard), "--out", str(shard.parent),
                                   "--augment", str(AUGMENT), "--chunk", str(CHUNK), "--discard-pictures"],
                                  stdout=(logs / f"build-{k}.log").open("a"), stderr=subprocess.STDOUT,
                                  env={**os.environ, "OMP_NUM_THREADS": "1", "STRIP_FETCH_PER_HOST": FETCH_PER_HOST})
                 for k, shard in enumerate(shards)]
    codes = []
    for process in processes:
        try:
            codes.append(process.wait(timeout=max(1.0, left() - FINISH_RESERVE_S)))
        except subprocess.TimeoutExpired:
            process.kill()
            codes.append("TIMED_OUT")
    labels = merge_labels(data, shards)
    dropped = validate_labels(data)
    labels = {split: max(0, labels.get(split, 0) - dropped.get(split, 0)) for split in labels}
    report["build"] = {"seconds": round(time.monotonic() - step_mark), "shard_exit_codes": codes, **labels,
                       "dropped_label_lines": dropped, "disk": disk_report(data)}
    failed_shard = next((build_logs[k] for k, code in enumerate(codes) if code != 0), None)
    step_end("build", step_mark, f"codes={codes} train={labels.get('train')} val={labels.get('val')}", failed_shard)
    if 3 in codes:
        report["build"]["stopped"] = "LOW_DISK: a shard stopped with less than 300 MB free"
    if not labels.get("train"):
        report["status"] = "NO_TRAINING_DATA"
        upload(None, report, mode)
        return 2

    if shutil.disk_usage(data).free < MIN_FREE_FOR_TRAINING:
        report["status"] = "LOW_DISK"
        log.error("STRIP_JOB_LOW_DISK free=%s before training", shutil.disk_usage(data).free)
        upload(None, report, mode)
        return 3

    # Fine-tune, stopped at the training limit (and always leaving time to export and upload).
    run_dir = data / "runs" / mode
    steps = max(1, labels["train"] // TRAIN_BATCH)
    train_budget = min(plan["train_s"], left() - FINISH_RESERVE_S - COMPARE_RESERVE_S)
    step_mark = begin_step("train", [logs / f"train-{mode}.log"])
    lean_config = data / "lean_rec.yml"
    eval_subset(data)
    train_env = thread_env(plan["threads"], plan["mkldnn"])
    report["threads"] = {"threads": plan["threads"], "mkldnn": plan["mkldnn"]}
    run_limited([TRAIN_PYTHON, "-c", THREAD_PROBE], 120, logs / f"train-{mode}.log", env=train_env)
    status = run_limited([TRAIN_PYTHON, str(LEAN_CONFIG_SCRIPT), BASE_CONFIG, str(lean_config),
                          str(TRAIN_BATCH), str(EVAL_BATCH)], 120, logs / f"train-{mode}.log", cwd=PADDLEOCR)
    if status == "DONE":
        status = run_limited([TRAIN_PYTHON, "tools/train.py", "-c", str(lean_config), "-o",
                              *training_overrides(data, run_dir, plan["epochs"], steps)],
                             train_budget, logs / f"train-{mode}.log", cwd=PADDLEOCR, env=train_env)
    train_seconds = time.monotonic() - step_mark
    step_end("train", step_mark, f"{status} exit={LAST_EXIT['code']}", None if status == "DONE" else logs / f"train-{mode}.log")
    train_log = (logs / f"train-{mode}.log").read_text(encoding="utf-8", errors="replace")
    report["train"] = {"status": status, "seconds": round(train_seconds), "epochs": plan["epochs"],
                       "train_images": labels["train"], "best_val_accuracy": best_accuracy(train_log),
                       "images_per_second": round(labels["train"] * plan["epochs"] / train_seconds, 1)
                       if status == "DONE" and train_seconds > 0 else None, **training_progress(train_log)}

    # Export the best weights (the latest if training was stopped) to ONNX for RapidOCR.
    weights = run_dir / "best_accuracy" if (run_dir / "best_accuracy.pdparams").exists() else run_dir / "latest"
    model = None
    if weights.with_suffix(".pdparams").exists():
        step_mark = begin_step("export", [logs / "export.log"])
        export = export_onnx(weights, data, mode, logs, max(60.0, left() - 300))
        model = export.pop("model")
        report["export"] = export
        step_end("export", step_mark, f"paddle={export['paddle']} onnx={export['onnx']}",
                 None if export["onnx"] == "DONE" else logs / "export.log")
    if model is not None and left() > FINISH_RESERVE_S / 2:
        storage_ok = "stopped" not in report.get("build", {})
        report["compare"] = run_compare(data, mode, model, storage_ok, min(COMPARE_LIMIT_S, left() - 600), logs)
    report["status"] = "DONE" if status == "DONE" and model else ("TIMED_OUT" if status == "TIMED_OUT" else "INCOMPLETE")
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["seconds"] = round(time.monotonic() - began)
    report["disk"] = disk_report(data)
    step_mark = begin_step("upload")
    upload(model, report, mode)
    step_end("upload", step_mark, report["status"])
    # 7 Dec 2026: an INCOMPLETE pilot wrote this marker and the next start refused to run. Only a run
    # that finished (trained and exported) is marked done; anything else simply runs again (crops kept).
    if report["status"] == "DONE":
        marker.write_text(json.dumps({"status": report["status"], "finished_at": report["finished_at"]}),
                          encoding="utf-8")
    elif marker.exists() and plan["force"]:
        marker.unlink()
    log.warning("STRIP_JOB_FINISHED mode=%s status=%s seconds=%s", mode, report["status"], report["seconds"])
    return 0 if report["status"] == "DONE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
