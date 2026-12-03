"""CardCorpus's QuadDet card detector (Apache-2.0), rebuilt as Drop Rate's own torch code so it can be
measured against our trained finder without installing timm or their package.

The network shape is MobileNetV4-conv-small (as published in timm, Apache-2.0) with QuadDet's FPN head
(from cardcorpus_scanner/detector.py, Apache-2.0, Copyright 2026 The CardCorpus Authors; see
tools/live_check/THIRD_PARTY_NOTICES.md). The weights load with strict=True from detector.safetensors through
safetensors_np.py (no pickle), which checks every layer name and shape. `export` writes an ONNX copy
to Google Drive; `CardCorpusDetector` runs that copy with onnxruntime + numpy and gives the same
(class, quad) list the gate script scores.

    live-check-venv\\Scripts\\python.exe -I tools\\live_check\\rerank\\quaddet.py export
    live-check-venv\\Scripts\\python.exe -I tools\\live_check\\rerank\\quaddet.py gate
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from rerank.cardcorpus import THIRD_PARTY  # noqa: E402

WEIGHTS = THIRD_PARTY / "hf" / "models" / "detector.safetensors"
WEIGHTS_SHA256 = "68c9e9ead66dd2ad29f25cd7dfd81f58c71c3ec1939eac1b1151018afba807b9"
ONNX = THIRD_PARTY / "onnx" / "detector.onnx"
STRIDE, SIDE, CONF = 4, 1280, 0.2
CANVASES = [(960, 1280), (1280, 960), (1280, 1280)]   # (width, height)

# MobileNetV4-conv-small, timm's block list: (kind, kernel(s), stride, expanded, out)
#   cn: conv k x k + BN + ReLU;  uir: (start dw k, mid dw k) inverted residual, 0 = absent
ARCH = [
    [("cn", 3, 2, None, 32), ("cn", 1, 1, None, 32)],
    [("cn", 3, 2, None, 96), ("cn", 1, 1, None, 64)],
    [("uir", (5, 5), 2, 192, 96)] + [("uir", (0, 3), 1, 192, 96)] * 4 + [("uir", (3, 0), 1, 384, 96)],
    [("uir", (3, 3), 2, 576, 128), ("uir", (5, 5), 1, 512, 128), ("uir", (0, 5), 1, 512, 128),
     ("uir", (0, 5), 1, 384, 128), ("uir", (0, 3), 1, 512, 128), ("uir", (0, 3), 1, 512, 128)],
    [("cn", 1, 1, None, 960)],
]


def build():
    import torch
    import torch.nn as nn
    import torch.nn.functional as F

    class CNA(nn.Module):   # timm ConvNormAct: .conv, .bn
        def __init__(self, cin, cout, k, s=1, groups=1, act=True):
            super().__init__()
            self.conv = nn.Conv2d(cin, cout, k, s, k // 2, groups=groups, bias=False)
            self.bn = nn.BatchNorm2d(cout)
            self.act = act

        def forward(self, x):
            x = self.bn(self.conv(x))
            return F.relu(x) if self.act else x

    class ConvBnAct(nn.Module):   # timm ConvBnAct: .conv, .bn1 (no skip)
        def __init__(self, cin, cout, k, s):
            super().__init__()
            self.conv = nn.Conv2d(cin, cout, k, s, k // 2, bias=False)
            self.bn1 = nn.BatchNorm2d(cout)

        def forward(self, x):
            return F.relu(self.bn1(self.conv(x)))

    class UIR(nn.Module):   # timm UniversalInvertedResidual (no SE, no layer scale)
        def __init__(self, cin, cout, ks, s, mid):
            super().__init__()
            k0, k1 = ks
            self.dw_start = CNA(cin, cin, k0, s if not k1 else 1, groups=cin, act=False) if k0 else None
            self.pw_exp = CNA(cin, mid, 1)
            self.dw_mid = CNA(mid, mid, k1, s, groups=mid) if k1 else None
            self.pw_proj = CNA(mid, cout, 1, act=False)
            self.skip = cin == cout and s == 1

        def forward(self, x):
            y = x
            if self.dw_start is not None:
                y = self.dw_start(y)
            y = self.pw_exp(y)
            if self.dw_mid is not None:
                y = self.dw_mid(y)
            y = self.pw_proj(y)
            return x + y if self.skip else y

    class Backbone(nn.Module):
        def __init__(self):
            super().__init__()
            self.conv_stem = nn.Conv2d(3, 32, 3, 2, 1, bias=False)
            self.bn1 = nn.BatchNorm2d(32)
            stages, cin = [], 32
            for stage in ARCH:
                blocks = []
                for kind, k, s, mid, cout in stage:
                    blocks.append(ConvBnAct(cin, cout, k, s) if kind == "cn" else UIR(cin, cout, k, s, mid))
                    cin = cout
                stages.append(nn.Sequential(*blocks))
            self.blocks = nn.Sequential(*stages)

        def forward(self, x):
            x = F.relu(self.bn1(self.conv_stem(x)))
            feats = []
            for i, st in enumerate(self.blocks):
                x = st(x)
                if i in (0, 1, 2, 4):
                    feats.append(x)
            return feats

    class ConvBN(nn.Sequential):
        def __init__(self, cin, cout, k=1, groups=1, act=True):
            super().__init__(nn.Conv2d(cin, cout, k, padding=k // 2, groups=groups, bias=False), nn.BatchNorm2d(cout),
                             nn.ReLU() if act else nn.Identity())

    class SepBlock(nn.Module):
        def __init__(self, c, k=3):
            super().__init__()
            self.dw = ConvBN(c, c, k, groups=c, act=False)
            self.pw = ConvBN(c, c, 1)

        def forward(self, x):
            return x + self.pw(self.dw(x))

    class Context(nn.Module):
        def __init__(self, c):
            super().__init__()
            self.pool = nn.MaxPool2d(5, 1, 2)
            self.mix = ConvBN(4 * c, c)

        def forward(self, x):
            a = self.pool(x)
            b = self.pool(a)
            return self.mix(torch.cat([x, a, b, self.pool(b)], 1))

    class QuadDet(nn.Module):
        def __init__(self, width=64):
            super().__init__()
            self.backbone = Backbone()
            chans = [32, 64, 96, 960]
            self.lateral = nn.ModuleList(ConvBN(c, width) for c in chans)
            self.context = Context(width)
            self.smooth = nn.ModuleList(SepBlock(width, 5) for _ in chans[:-1])
            self.head = nn.Sequential(*[SepBlock(width, 5) for _ in range(2)])
            self.heat = nn.Conv2d(width, 1, 1)
            self.reg = nn.Conv2d(width, 11, 1)
            self.corner = nn.Conv2d(width, 3, 1)

        def forward(self, x):
            feats = self.backbone(x)
            p = self.context(self.lateral[-1](feats[-1]))
            for i in range(len(feats) - 2, -1, -1):
                p = self.smooth[i](self.lateral[i](feats[i]) + F.interpolate(p, scale_factor=2.0, mode="nearest"))
            y = self.head(p)
            heat, reg, corner = self.heat(y), self.reg(y), self.corner(y)
            # export_tensor: peak scores (3x3 local maxima), raw regression, corner peaks and offsets
            score = torch.sigmoid(heat)
            peak = (F.max_pool2d(score, 3, 1, 1) == score).to(score.dtype)
            cscore = torch.sigmoid(corner[:, :1])
            cpeak = (F.max_pool2d(cscore, 3, 1, 1) == cscore).to(cscore.dtype)
            return torch.cat([score * peak, reg, cscore * cpeak, corner[:, 1:]], 1)

    return QuadDet()


def export(weights: Path = WEIGHTS, out: Path = ONNX) -> dict:
    import torch

    from rerank import safetensors_np

    digest = hashlib.sha256(weights.read_bytes()).hexdigest()
    if digest != WEIGHTS_SHA256:
        raise SystemExit(f"Refusing: {weights.name} SHA-256 {digest} is not the checked file")
    net = build()
    net.load_state_dict({k: torch.from_numpy(v) for k, v in safetensors_np.load(weights).items()}, strict=True)
    net.eval()
    x = torch.rand(1, 3, 1280, 960)
    with torch.no_grad():
        ref = net(x).numpy()
    out.parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(net, (x,), str(out), input_names=["image"], output_names=["out"],
                      dynamic_axes={"image": {2: "h", 3: "w"}, "out": {2: "h4", 3: "w4"}}, opset_version=17, dynamo=False)
    import onnxruntime as ort

    got = ort.InferenceSession(str(out), providers=["CPUExecutionProvider"]).run(None, {"image": x.numpy()})[0]
    meta = {"source": "cardcorpus/pokemon-card-scanner models/detector.safetensors", "source_sha256": digest,
            "licence": "Apache-2.0", "max_abs_diff_vs_torch": float(np.abs(got - ref).max()),
            "onnx_sha256": hashlib.sha256(out.read_bytes()).hexdigest()}
    out.with_suffix(".json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return meta


def fit_canvas(rgb: np.ndarray):
    import cv2

    h, w = rgb.shape[:2]
    gain = SIDE / max(h, w)
    nw, nh = round(w * gain), round(h * gain)
    fitting = [c for c in CANVASES if c[0] >= nw and c[1] >= nh]
    cw, ch = min(fitting, key=lambda c: c[0] * c[1]) if fitting else max(CANVASES, key=lambda c: c[0] * c[1])
    canvas = np.full((ch, cw, 3), 114, np.uint8)
    canvas[:nh, :nw] = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_LINEAR)
    return canvas, (nw / w, nh / h)


def decode(out: np.ndarray, conf: float = CONF, top: int = 50, corner_conf: float = 0.1, snap: float = 0.08):
    """(15, h, w) -> [(score, quad 4x2 in canvas pixels)], best first (CardCorpus's decode rule)."""
    score = out[0]
    cy_, cx_ = np.nonzero(out[12] > corner_conf)
    peaks = np.stack([(cx_ + 0.5 + out[13, cy_, cx_]) * STRIDE, (cy_ + 0.5 + out[14, cy_, cx_]) * STRIDE,
                      out[12, cy_, cx_]], 1) if len(cy_) else np.zeros((0, 3))
    ys, xs = np.nonzero(score > conf)
    order = np.argsort(-score[ys, xs], kind="stable")[:top]
    found = []
    for i in order:
        y, x = int(ys[i]), int(xs[i])
        r = out[1:12, y, x].astype(np.float64)
        cx, cy = (x + 0.5 + r[0]) * STRIDE, (y + 0.5 + r[1]) * STRIDE
        size = float(np.exp(np.clip(r[2], -4.0, 8.0))) * STRIDE
        quad = [[cx + r[3 + 2 * k] * size, cy + r[4 + 2 * k] * size] for k in range(4)]
        for k in range(4):
            if len(peaks):
                d = np.hypot(peaks[:, 0] - quad[k][0], peaks[:, 1] - quad[k][1])
                near = np.nonzero(d <= snap * size)[0]
                if len(near):
                    j = near[np.argmax(peaks[near, 2])]
                    quad[k] = [float(peaks[j, 0]), float(peaks[j, 1])]
        found.append((float(score[y, x]), np.array(quad, np.float32)))
    return found


class CardCorpusDetector:
    name = "cardcorpus-quaddet"

    def __init__(self, path: Path = ONNX, threads: int = 0):
        import onnxruntime as ort

        opts = ort.SessionOptions()
        if threads:
            opts.intra_op_num_threads = threads
        self.session = ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])

    def detect(self, rgb: np.ndarray):
        """[(score, quad in frame pixels)], best first."""
        canvas, (gx, gy) = fit_canvas(rgb)
        x = (canvas.astype(np.float32) / 255.0).transpose(2, 0, 1)[None]
        out = self.session.run(None, {"image": x})[0][0]
        return [(s, q / [gx, gy]) for s, q in decode(out)]


def gate(bench: Path, threads: int, which: str = "gate") -> dict:
    from engine.recognise import read_frame
    from train import gate_finder

    det = CardCorpusDetector(threads=threads)
    results = []
    for row in gate_finder.gate_rows(bench, which):
        rgb = read_frame(bench / row["frame"])
        h, w = rgb.shape[:2]
        t0 = time.perf_counter()
        found = det.detect(rgb)
        ms = (time.perf_counter() - t0) * 1000
        dets = [("card_front", q) for _, q in found[:4]]
        results.append({**row, "ms": ms, "score": gate_finder.score_frame(row, dets, float(np.hypot(w, h)), (w, h))})
    s = gate_finder.summarise(results)
    s["note"] = "CardCorpus QuadDet has no card-back or slab class: every box counts as a card front; best 4 boxes kept"
    return s


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=("export", "gate"))
    ap.add_argument("--bench", type=Path, default=Path(r"C:\Users\daiya\Documents\Drop Rate\live-check-benchmark"))
    ap.add_argument("--threads", type=int, default=1)
    args = ap.parse_args(argv)
    res = export() if args.step == "export" else gate(args.bench, args.threads)
    print(json.dumps(res, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
