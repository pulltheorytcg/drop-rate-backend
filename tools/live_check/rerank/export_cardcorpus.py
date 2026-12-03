"""One-off: turn CardCorpus's number-reader.safetensors (Apache-2.0) into an ONNX file for onnxruntime.

Safe by construction: the weights are read by safetensors_np.py (plain bytes + a JSON header; no
pickle, no torch.load), the network is Drop Rate's own copy of the published CRNN shape (Apache-2.0,
see THIRD_PARTY_NOTICES.md), and nothing from the CardCorpus package is imported or run. Needs torch
(CPU) only for the export itself.

    live-check-venv\\Scripts\\python.exe -I tools\\live_check\\rerank\\export_cardcorpus.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from rerank import safetensors_np  # noqa: E402
from rerank.cardcorpus import THIRD_PARTY  # noqa: E402


def crnn(ncls: int):
    import torch
    import torch.nn as nn

    class CRNN(nn.Module):
        """(batch, 1, 48, 384) grey strips in [0, 1] -> (batch, 96, ncls) logits, class 0 the CTC blank."""

        def __init__(self):
            super().__init__()
            self.conv = nn.Sequential(
                nn.Conv2d(1, 32, 3, padding=1), nn.BatchNorm2d(32), nn.ReLU(), nn.MaxPool2d(2),
                nn.Conv2d(32, 64, 3, padding=1), nn.BatchNorm2d(64), nn.ReLU(), nn.MaxPool2d(2),
                nn.Conv2d(64, 128, 3, padding=1), nn.BatchNorm2d(128), nn.ReLU(), nn.MaxPool2d((2, 1)),
                nn.Conv2d(128, 128, 3, padding=1), nn.BatchNorm2d(128), nn.ReLU(), nn.MaxPool2d((2, 1)),
            )
            self.proj = nn.Linear(128 * 3, 192)
            self.rnn = nn.LSTM(192, 128, num_layers=2, bidirectional=True, batch_first=True)
            self.head = nn.Linear(256, ncls)

        def forward(self, x):
            f = self.conv(x)
            b, c, h, w = f.shape
            f = self.proj(f.permute(0, 3, 1, 2).reshape(b, w, c * h))
            f, _ = self.rnn(f)
            return self.head(f)

    return CRNN()


def main(argv=None) -> int:
    import torch

    ap = argparse.ArgumentParser()
    ap.add_argument("--weights", type=Path, default=THIRD_PARTY / "hf" / "models" / "number-reader.safetensors")
    ap.add_argument("--out", type=Path, default=THIRD_PARTY / "onnx" / "number-reader.onnx")
    ap.add_argument("--expect-sha256", default="b044da4a333736a1a6734a6794aee7a230dd77f739be9a756b03a7effb359a25")
    args = ap.parse_args(argv)
    digest = hashlib.sha256(args.weights.read_bytes()).hexdigest()
    if digest != args.expect_sha256:
        print(f"Refusing: {args.weights.name} SHA-256 {digest} is not the checked file", file=sys.stderr)
        return 2
    sd = {k: torch.from_numpy(v) for k, v in safetensors_np.load(args.weights).items()}
    ncls = sd["head.weight"].shape[0]
    net = crnn(ncls)
    net.load_state_dict(sd, strict=True)
    net.eval()
    x = torch.rand(7, 1, 48, 384)
    with torch.no_grad():
        ref = net(x).numpy()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(net, (x,), str(args.out), input_names=["strips"], output_names=["logits"],
                      dynamic_axes={"strips": {0: "n"}, "logits": {0: "n"}}, opset_version=17, dynamo=False)
    import onnxruntime as ort

    got = ort.InferenceSession(str(args.out), providers=["CPUExecutionProvider"]).run(None, {"strips": x.numpy()})[0]
    err = float(np.abs(got - ref).max())
    meta = {"source": "cardcorpus/pokemon-card-scanner models/number-reader.safetensors", "source_sha256": digest,
            "licence": "Apache-2.0", "classes": int(ncls), "max_abs_diff_vs_torch": err,
            "onnx_sha256": hashlib.sha256(args.out.read_bytes()).hexdigest()}
    args.out.with_suffix(".json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    print(json.dumps(meta, indent=1))
    return 0 if err < 1e-3 else 1


if __name__ == "__main__":
    raise SystemExit(main())
