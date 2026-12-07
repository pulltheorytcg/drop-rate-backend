"""Step-6 comparison for the strip training job: the trained number reader against RapidOCR.

Plan 25 / overnight instructions of 6 Dec 2026, step 6. The full run may start only if, on the
held-out strips, the new reader's exact-number accuracy beats RapidOCR by at least 5 points, a strip
takes under 0.5 s on CPU, and the job stayed within its storage cap.

Held-out strips are rec_gt_val.txt: whole card numbers kept out of training (build_strip_set.is_val),
each the clean cut ("_00") plus its phone-like variants. Both readers see the same cut:
  - rapidocr_rec: RapidOCR as installed (its stock recogniser), recognition only on the cut;
  - rapidocr_det_rec: RapidOCR as the reader service runs it (detector then recogniser) on the cut;
  - trained: the exported ONNX, recognition only, PaddleOCR's 48x320 resize and CTC decoding.
A read is right when its comparison key (build_strip_set.label_key) equals the label exactly.

Run with the training environment's Python (onnxruntime, OpenCV and RapidOCR are there):
    /opt/train/bin/python compare_strips.py --data /data --model /data/strip-reader-pilot.onnx \
        --dict /opt/PaddleOCR/ppocr/utils/en_dict.txt --out /data/compare-pilot.json
Reads only files on the volume; writes one JSON file. Nothing is uploaded from here.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Sequence

SHAPE = (3, 48, 320)          # the size the lean config trains at (lean_config.FIXED_SHAPE)
THREADS = 1                   # one CPU thread per read, so the time is comparable to one reader request
STEP6_MARGIN_POINTS = 5.0
STEP6_MAX_SECONDS = 0.5


def label_key(text: str) -> str:
    """Same key as build_strip_set.label_key: upper case, no spaces, O in a digit run counts as 0."""
    text = re.sub(r"\s+", "", str(text or "")).upper()
    return re.sub(r"(?<=[0-9-])O|O(?=[0-9])", "0", text)


def read_labels(data: Path, labels: str, limit: int) -> list[tuple[Path, str]]:
    rows = []
    for line in (data / labels).read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[1].strip() and (data / parts[0]).exists():
            rows.append((data / parts[0], parts[1].strip()))
    rows.sort(key=lambda row: row[0].as_posix())
    return rows[:limit] if limit else rows


def game_of(path: Path) -> str:
    """train/<SYSTEM>/<id>_<k>.jpg -> SYSTEM."""
    return path.parent.name


def is_clean(path: Path) -> bool:
    return path.stem.endswith("_00")


def characters(dict_path: Path, use_space: bool = True) -> list[str]:
    chars = [line.rstrip("\r\n") for line in dict_path.read_text(encoding="utf-8").splitlines()]
    return ["blank", *chars, *([" "] if use_space else [])]


def resize_norm(image, shape: tuple[int, int, int] = SHAPE):
    """PaddleOCR's RecResizeImg: keep the aspect, height 48, width at most 320, scaled to -1..1, zero padded."""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    channels, height, width = shape
    h, w = image.shape[:2]
    resized_w = min(width, int(math.ceil(height * w / float(max(h, 1)))))
    resized = cv2.resize(image, (max(resized_w, 1), height)).astype("float32")
    resized = (resized.transpose((2, 0, 1)) / 255.0 - 0.5) / 0.5
    padded = np.zeros((channels, height, width), dtype=np.float32)
    padded[:, :, :resized.shape[2]] = resized
    return padded


def ctc_decode(probs, chars: Sequence[str]) -> str:
    """Greedy CTC: best class per step, repeats merged, blanks (index 0) dropped."""
    best = probs.argmax(axis=-1)
    out, previous = [], -1
    for index in best.tolist():
        if index != previous and index != 0 and index < len(chars):
            out.append(chars[index])
        previous = index
    return "".join(out)


def trained_reader(model: Path, chars: Sequence[str]) -> Callable[[Any], str]:
    import numpy as np  # noqa: PLC0415
    import onnxruntime as ort  # noqa: PLC0415
    options = ort.SessionOptions()
    options.intra_op_num_threads = THREADS
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
    name = session.get_inputs()[0].name

    def read(image) -> str:
        output = session.run(None, {name: resize_norm(image)[np.newaxis]})[0]
        return ctc_decode(output[0], chars)
    return read


def rapidocr_readers() -> tuple[Callable[[Any], str], Callable[[Any], str]]:
    from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
    # The reader service's detector setting (ocr_reader_service.detector_options default).
    engine = RapidOCR(det_limit_side_len=960, det_limit_type="max", intra_op_num_threads=THREADS,
                      inter_op_num_threads=1)

    def rec_only(image) -> str:
        result, _ = engine(image, use_det=False, use_cls=False, use_rec=True)
        return str(result[0][0]) if result else ""

    def det_rec(image) -> str:
        result, _ = engine(image)
        return " ".join(str(line[1]) for line in result or [])
    return rec_only, det_rec


def right(read: str, label: str) -> bool:
    return label_key(read) == label_key(label)


def contains(read: str, label: str) -> bool:
    return label_key(label) in label_key(read)


def summary(rows: list[dict[str, Any]], reader: str) -> dict[str, Any]:
    if not rows:
        return {"strips": 0}
    ms = sorted(row[f"{reader}_ms"] for row in rows)
    exact = sum(row[f"{reader}_right"] for row in rows)
    return {"strips": len(rows), "exact": exact, "exact_pct": round(100.0 * exact / len(rows), 1),
            "contains_pct": round(100.0 * sum(row[f"{reader}_contains"] for row in rows) / len(rows), 1),
            "ms_median": round(statistics.median(ms), 1), "ms_p90": round(ms[min(len(ms) - 1, int(len(ms) * 0.9))], 1)}


def compare(rows: list[tuple[Path, str]], readers: dict[str, Callable[[Any], str]],
            load: Callable[[Path], Any]) -> dict[str, Any]:
    results = []
    for path, label in rows:
        image = load(path)
        row: dict[str, Any] = {"game": game_of(path), "clean": is_clean(path)}
        for name, reader in readers.items():
            began = time.perf_counter()
            try:
                read = reader(image)
            except Exception:  # noqa: BLE001 - one bad strip is a wrong read, never a stop
                read = ""
            row[f"{name}_ms"] = (time.perf_counter() - began) * 1000
            row[f"{name}_right"] = right(read, label)
            row[f"{name}_contains"] = contains(read, label)
        results.append(row)
    by_game: dict[str, list] = defaultdict(list)
    for row in results:
        by_game[row["game"]].append(row)
    clean = [row for row in results if row["clean"]]
    out = {"strips": len(results), "clean_strips": len(clean),
           "all": {name: summary(results, name) for name in readers},
           "clean": {name: summary(clean, name) for name in readers},
           "by_game": {game: {name: summary(items, name) for name in readers} for game, items in sorted(by_game.items())},
           "both_right": dict(Counter((row.get("trained_right"), row.get("rapidocr_rec_right")) for row in results)
                              .items()) if "trained" in readers else {}}
    out["both_right"] = {f"trained={a} rapidocr={b}": n for (a, b), n in out["both_right"].items()}
    return out


def step6(result: dict[str, Any], storage_ok: bool | None) -> dict[str, Any]:
    """The step-6 test on all held-out strips against RapidOCR's own recogniser on the same cut."""
    trained, baseline = result["all"].get("trained", {}), result["all"].get("rapidocr_rec", {})
    if not trained.get("strips") or not baseline.get("strips"):
        return {"passes": False, "why": "no held-out strips or no trained model"}
    points = round(trained["exact_pct"] - baseline["exact_pct"], 1)
    fast = trained["ms_median"] / 1000.0 < STEP6_MAX_SECONDS
    checks = {"beats_rapidocr_by_points": points, "accuracy_ok": points >= STEP6_MARGIN_POINTS,
              "trained_seconds_per_strip": round(trained["ms_median"] / 1000.0, 3), "time_ok": fast,
              "storage_ok": storage_ok}
    checks["passes"] = bool(checks["accuracy_ok"] and fast and storage_ok is not False)
    return checks


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--labels", default="rec_gt_val.txt")
    parser.add_argument("--model", type=Path, help="the trained ONNX (left out: RapidOCR only)")
    parser.add_argument("--dict", type=Path, help="the character list the model was trained with")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--storage-ok", choices=("yes", "no", "unknown"), default="unknown")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    import cv2  # noqa: PLC0415

    rows = read_labels(args.data, args.labels, args.limit)
    rec_only, det_rec = rapidocr_readers()
    readers: dict[str, Callable[[Any], str]] = {"rapidocr_rec": rec_only, "rapidocr_det_rec": det_rec}
    if args.model and args.model.exists():
        readers["trained"] = trained_reader(args.model, characters(args.dict))
    result = compare(rows, readers, lambda path: cv2.imread(str(path)))
    storage = {"yes": True, "no": False}.get(args.storage_ok)
    result["model_bytes"] = args.model.stat().st_size if args.model and args.model.exists() else None
    result["threads"] = THREADS
    result["step6"] = step6(result, storage)
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({"strips": result["strips"], "step6": result["step6"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
