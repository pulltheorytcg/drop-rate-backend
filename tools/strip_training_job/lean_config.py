"""Write a low-memory copy of PaddleOCR's en_PP-OCRv4_rec.yml for the strip training job.

7 Dec 2026: the pilot's training was killed at 30 s (exit -9) with memory at 7.05 GB of the
service's 8 GB, even at batch 32 with 2 loader workers. This copy trains at one fixed size
(48x320, the size the strip reader reads at) instead of the multi-scale sampler's three, with no
RecConAug (which glues extra pictures onto each one), loader workers off, and small batches.
The label file is a plain list of "<path>\t<label>" lines read once; pictures are read per batch.

Run with the training environment's Python (it has PyYAML; the app's environment may not):
    /opt/train/bin/python lean_config.py <source.yml> <out.yml> <train batch> <eval batch>
"""
from __future__ import annotations

import sys
from typing import Any

FIXED_SHAPE = [3, 48, 320]
TRAIN_WORKERS = 0
EVAL_WORKERS = 0


def _name(op: Any) -> str:
    return next(iter(op)) if isinstance(op, dict) and op else str(op)


def lean(config: dict[str, Any], train_batch: int, eval_batch: int) -> dict[str, Any]:
    """Return the config changed in place for low memory. Every other setting is kept."""
    train = config["Train"]
    dataset = train["dataset"]
    dataset["name"] = "SimpleDataSet"
    dataset.pop("ds_width", None)
    ops = [op for op in dataset["transforms"] if _name(op) != "RecConAug"]
    if not any(_name(op) == "RecResizeImg" for op in ops):
        # MultiScaleDataSet resized inside the sampler; SimpleDataSet needs the resize as a transform,
        # after the label encoder and before KeepKeys (the same order the Eval set already uses).
        keep = next((k for k, op in enumerate(ops) if _name(op) == "KeepKeys"), len(ops))
        ops.insert(keep, {"RecResizeImg": {"image_shape": list(FIXED_SHAPE)}})
    dataset["transforms"] = ops
    train.pop("sampler", None)
    train["loader"].update({"batch_size_per_card": train_batch, "num_workers": TRAIN_WORKERS,
                            "use_shared_memory": False, "drop_last": True})
    config["Eval"]["loader"].update({"batch_size_per_card": eval_batch, "num_workers": EVAL_WORKERS,
                                     "use_shared_memory": False})
    return config


def main(argv: list[str]) -> int:
    import yaml  # noqa: PLC0415  (training environment only)

    source, out, train_batch, eval_batch = argv[1], argv[2], int(argv[3]), int(argv[4])
    with open(source, encoding="utf-8") as handle:
        config = yaml.load(handle, Loader=yaml.SafeLoader)
    with open(out, "w", encoding="utf-8") as handle:
        yaml.safe_dump(lean(config, train_batch, eval_batch), handle, sort_keys=False, allow_unicode=True)
    print(f"lean config written: {out} train_batch={train_batch} eval_batch={eval_batch}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
