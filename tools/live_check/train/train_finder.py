"""Train the card finder (plan 21b section 6.2), export it to ONNX, and check the export.

Training pictures, all from the TUNING split:
  * the hand-checked "train" frames in <bench>/labels/corners.jsonl (corners.py), with random
    scale, shift, small turn, mirror, colour, blur and JPEG changes;
  * made-up scenes (21b 6.2 synth): library card pictures warped onto empty tuning frames, flat
    colours or a blurred wall of cards, sometimes inside a drawn slab case or toploader, with a
    finger shape, glare streak, blur and JPEG damage; a card back (cut from labelled tuning frames)
    in place of a front one time in six.
The "gate" frames in corners.jsonl are never trained on (gate_finder.py measures them).

    python train_finder.py --steps 3000 --out "G:\\My Drive\\Drop Rate - Live Check\\work\\finder\\model"

Writes finder.pt (weights), finder.onnx + finder.json (export and its constants) and train_log.json.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from engine import finder  # noqa: E402
from finder_net import (CLASSES, GRID_H, GRID_W, IN_H, IN_W, MEAN, QUAD_UNIT, STD, STRIDE,  # noqa: E402
                        FinderNet, focal_loss)

DEFAULT_BENCH = Path(r"C:\Users\daiya\Documents\Drop Rate\live-check-benchmark")
DEFAULT_LIBRARY = Path(r"G:\My Drive\Drop Rate - Live Check\library\v20261201")
DEFAULT_OUT = Path(r"G:\My Drive\Drop Rate - Live Check\work\finder\model")
CLS_INDEX = {c: i for i, c in enumerate(CLASSES)}
WORK_W, WORK_H = 360, 640


# ------------------------------------------------------------------ geometry helpers

def to_px(corners, w, h):
    return np.asarray(corners, np.float32).reshape(4, 2) * [w, h]


def jpeg(img: np.ndarray, q: int) -> np.ndarray:
    import cv2
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, int(q)])
    return cv2.imdecode(buf, cv2.IMREAD_COLOR) if ok else img


def photometric(img: np.ndarray, rng: random.Random) -> np.ndarray:
    import cv2
    out = img.astype(np.float32)
    out = out * rng.uniform(0.7, 1.3) + rng.uniform(-25, 25)
    out = out * np.array([rng.uniform(0.85, 1.15) for _ in range(3)], np.float32)
    out = np.clip(out, 0, 255).astype(np.uint8)
    r = rng.random()
    if r < 0.25:
        k = rng.choice([3, 5, 7])
        out = cv2.GaussianBlur(out, (k, k), 0)
    elif r < 0.4:
        k = rng.randint(5, 13)
        kern = np.zeros((k, k), np.float32)
        if rng.random() < 0.5:
            kern[k // 2, :] = 1.0 / k
        else:
            kern[:, k // 2] = 1.0 / k
        out = cv2.filter2D(out, -1, kern)
    if rng.random() < 0.5:
        out = jpeg(out, rng.randint(35, 85))
    return out


def random_affine(rng: random.Random, w: int, h: int, scale=(0.75, 1.3), rot=10.0, shift=0.12):
    import cv2
    s = rng.uniform(*scale)
    a = rng.uniform(-rot, rot)
    m = cv2.getRotationMatrix2D((w / 2, h / 2), a, s)
    m[0, 2] += rng.uniform(-shift, shift) * w
    m[1, 2] += rng.uniform(-shift, shift) * h
    return m


def apply_affine(m, pts):
    pts = np.asarray(pts, np.float32).reshape(-1, 2)
    return pts @ m[:, :2].T + m[:, 2]


# ------------------------------------------------------------------ targets

def make_target(objs):
    """objs: [(cls, quad in network-input pixels)] -> heat (C,H,W), quad (8,H,W), mask (H,W)."""
    heat = np.zeros((len(CLASSES), GRID_H, GRID_W), np.float32)
    quad = np.zeros((8, GRID_H, GRID_W), np.float32)
    mask = np.zeros((GRID_H, GRID_W), np.float32)
    ys, xs = np.mgrid[0:GRID_H, 0:GRID_W]
    for cls, q in objs:
        c = q.mean(0) / STRIDE
        ci, cj = int(np.floor(c[1])), int(np.floor(c[0]))
        if not (0 <= ci < GRID_H and 0 <= cj < GRID_W):
            continue
        wq = np.linalg.norm(q[1] - q[0]) / STRIDE
        hq = np.linalg.norm(q[3] - q[0]) / STRIDE
        sigma = max(0.6, min(wq, hq) / 6.0)
        g = np.exp(-((xs + 0.5 - c[0]) ** 2 + (ys + 0.5 - c[1]) ** 2) / (2 * sigma ** 2))
        k = CLS_INDEX[cls]
        heat[k] = np.maximum(heat[k], g)
        heat[k, ci, cj] = 1.0
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                i, j = ci + di, cj + dj
                if 0 <= i < GRID_H and 0 <= j < GRID_W and (mask[i, j] == 0 or (di == 0 and dj == 0)):
                    centre = np.array([(j + 0.5) * STRIDE, (i + 0.5) * STRIDE], np.float32)
                    quad[:, i, j] = ((q - centre) / QUAD_UNIT).reshape(-1)
                    mask[i, j] = 1.0 if (di == 0 and dj == 0) else 0.5
    return heat, quad, mask


def normalise(img_rgb: np.ndarray) -> np.ndarray:
    x = img_rgb.astype(np.float32) / 255.0
    return ((x - np.array(MEAN, np.float32)) / np.array(STD, np.float32)).transpose(2, 0, 1)


# ------------------------------------------------------------------ data

class Data:
    def __init__(self, bench: Path, library: Path, n_cards: int = 2500, seed: int = 0, cache_dir=None):
        from engine.recognise import read_frame
        import cv2

        self.rng = random.Random(seed)
        rows = [json.loads(l) for l in (bench / "labels" / "corners.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        latest = {}
        for r in rows:
            latest[r["frame"]] = r
        self.train = [r for r in latest.values() if r["set"] == "train"]
        print(f"real train frames: {len(self.train)}")
        self.frames = {}
        for r in self.train:   # worked on at 360 x 640 (the network sees 256 x 448)
            self.frames[r["frame"]] = cv2.resize(read_frame(bench / r["frame"]), (WORK_W, WORK_H), interpolation=cv2.INTER_AREA)
        self.empty = [self.frames[r["frame"]] for r in self.train if not r["objects"]]
        # card backs cut from labelled train frames
        self.backs = []
        for r in self.train:
            for o in r["objects"]:
                if o["cls"] == "card_back":
                    img = self.frames[r["frame"]]
                    q = finder.order_corners(to_px(o["corners"], img.shape[1], img.shape[0]))
                    self.backs.append(finder.warp(img, q, 200, 280))
        # library pictures: a fair share of One Piece
        cards = json.loads((library / "cards.json").read_text(encoding="utf-8"))
        op = [c for c in cards if c["system_code"].startswith("ONE_PIECE")]
        pk = [c for c in cards if not c["system_code"].startswith("ONE_PIECE")]
        pick = self.rng.sample(op, min(len(op), n_cards // 2)) + self.rng.sample(pk, min(len(pk), n_cards - n_cards // 2))
        self.cards = []
        t0 = time.time()
        cache = Path(cache_dir) / f"thumb_cache_{n_cards}_{seed}.npy" if cache_dir else None
        if cache and cache.exists():
            self.cards = list(np.load(cache))
        else:
            for c in pick:
                p = library / "thumbs" / (c["ref_key"].split(":", 1)[1] + ".jpg")
                img = cv2.imread(str(p), cv2.IMREAD_COLOR)
                if img is not None and img.shape[:2] == (134, 96):
                    self.cards.append(img[:, :, ::-1].copy())
            if cache:
                cache.parent.mkdir(parents=True, exist_ok=True)
                np.save(cache, np.stack(self.cards))
        print(f"library pictures: {len(self.cards)} ({time.time() - t0:.0f} s), card backs: {len(self.backs)}, empty frames: {len(self.empty)}")

    # real frame with augmentation
    def real(self):
        import cv2
        r = self.rng.choice(self.train)
        img = self.frames[r["frame"]]
        h, w = img.shape[:2]
        m = random_affine(self.rng, w, h)
        out = cv2.warpAffine(img, m, (w, h), borderMode=cv2.BORDER_REFLECT)
        objs = [(o["cls"], apply_affine(m, to_px(o["corners"], w, h))) for o in r["objects"]]
        if self.rng.random() < 0.5:
            out = out[:, ::-1].copy()
            objs = [(c, np.stack([w - q[:, 0], q[:, 1]], 1)) for c, q in objs]
        return photometric(out, self.rng), objs

    def background(self, w=WORK_W, h=WORK_H):
        import cv2
        r = self.rng.random()
        if r < 0.5 and self.empty:
            img = self.rng.choice(self.empty)
            m = random_affine(self.rng, w, h, scale=(1.0, 1.6), rot=5)
            return cv2.warpAffine(img, m, (w, h), borderMode=cv2.BORDER_REFLECT)
        if r < 0.75:
            # a wall of cards (blurred), like a seller's display behind them
            cw = self.rng.randint(40, 80)
            ch = int(cw * 1.4)
            wall = np.zeros((h, w, 3), np.uint8)
            for y in range(0, h, ch + 6):
                for x in range(0, w, cw + 6):
                    wall[y:y + ch, x:x + cw] = cv2.resize(self.rng.choice(self.cards), (cw, ch))[: max(0, min(ch, h - y)), : max(0, min(cw, w - x))]
            k = self.rng.choice([9, 15, 21, 31])
            return cv2.GaussianBlur(wall, (k, k), 0)
        col = np.array([self.rng.randint(0, 255) for _ in range(3)], np.uint8)
        img = np.full((h, w, 3), col, np.uint8)
        noise = np.random.default_rng(self.rng.randint(0, 1 << 30)).normal(0, 12, (h // 8, w // 8, 3))
        return np.clip(img + cv2.resize(noise, (w, h))[..., :].astype(np.float32), 0, 255).astype(np.uint8)

    def paste(self, bg: np.ndarray, card: np.ndarray, quad: np.ndarray, alpha: float = 1.0):
        import cv2
        h, w = bg.shape[:2]
        src = np.array([[0, 0], [card.shape[1] - 1, 0], [card.shape[1] - 1, card.shape[0] - 1], [0, card.shape[0] - 1]], np.float32)
        m = cv2.getPerspectiveTransform(src, quad.astype(np.float32))
        warped = cv2.warpPerspective(card, m, (w, h), flags=cv2.INTER_LINEAR)
        mask = cv2.warpPerspective(np.full(card.shape[:2], 255, np.uint8), m, (w, h)).astype(np.float32)[..., None] / 255 * alpha
        return (bg * (1 - mask) + warped * mask).astype(np.uint8)

    def synth(self):
        import cv2
        h, w = WORK_H, WORK_W
        img = self.background(w, h)
        objs = []
        placed = []
        for _ in range(self.rng.choice([0, 1, 1, 1, 1, 2]) if self.rng.random() > 0.08 else 0):
            back = self.backs and self.rng.random() < 1 / 6
            card = self.rng.choice(self.backs) if back else self.rng.choice(self.cards)
            cw = self.rng.uniform(0.18, 0.9) * w
            chh = cw * 88 / 63
            if chh > 0.95 * h:
                chh = 0.95 * h
                cw = chh * 63 / 88
            cx = self.rng.uniform(0.15, 0.85) * w
            cy = self.rng.uniform(0.15, 0.85) * h
            base = np.array([[-cw / 2, -chh / 2], [cw / 2, -chh / 2], [cw / 2, chh / 2], [-cw / 2, chh / 2]], np.float32)
            jit = np.array([[self.rng.uniform(-0.07, 0.07) * cw, self.rng.uniform(-0.05, 0.05) * chh] for _ in range(4)], np.float32)
            a = np.deg2rad(self.rng.uniform(-25, 25))
            rot = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]], np.float32)
            q = (base + jit) @ rot.T + [cx, cy]
            from engine.finder_net_onnx import quad_iou
            if any(quad_iou(q, p) > 0.02 for p in placed):     # no card hidden under another
                continue
            placed.append(q)
            wrapper = self.rng.random()
            cls = "card_back" if back else "card_front"
            if wrapper < 0.25 and not back:          # slab: case with a label strip above the card
                cls = "slab"
                c = q.mean(0)
                case = c + (q - c) * [1.12, 1.1]
                top = (case[0] + case[1]) / 2 - (case[3] + case[2]) / 2
                case_top = case.copy()
                case_top[0] += top * 0.32
                case_top[1] += top * 0.32
                shade = np.full((10, 7, 3), self.rng.randint(170, 235), np.uint8)
                img = self.paste(img, shade, case_top, 0.35)
                label = np.full((20, 70, 3), 255, np.uint8)
                label[:, :, self.rng.randint(0, 2)] = self.rng.randint(150, 255)
                cv2.putText(label, "GEM MT 10", (3, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (20, 20, 20), 1)
                lq = np.array([case_top[0] + (case[0] - case_top[0]) * 0.1 + (case[1] - case[0]) * 0.04,
                               case_top[1] + (case[1] - case_top[1]) * 0.1 - (case[1] - case[0]) * 0.04,
                               case[1] - top * 0.04 - (case[1] - case[0]) * 0.04,
                               case[0] - top * 0.04 + (case[1] - case[0]) * 0.04], np.float32)
                img = self.paste(img, label, lq)
            elif wrapper < 0.5:                       # toploader / sleeve: a clear, slightly bigger border
                c = q.mean(0)
                tl = c + (q - c) * self.rng.uniform(1.04, 1.14)
                shade = np.full((10, 7, 3), self.rng.randint(180, 250), np.uint8)
                img = self.paste(img, shade, tl, self.rng.uniform(0.15, 0.35))
            img = self.paste(img, card, q)
            if self.rng.random() < 0.4:               # a finger over an edge
                e = self.rng.randint(0, 3)
                p = q[e] + (q[(e + 1) % 4] - q[e]) * self.rng.uniform(0.2, 0.8)
                col = (self.rng.randint(150, 230), self.rng.randint(110, 170), self.rng.randint(90, 140))
                cv2.ellipse(img, (int(p[0]), int(p[1])), (int(cw * 0.12), int(cw * 0.25)), self.rng.uniform(0, 180), 0, 360, col, -1)
            if self.rng.random() < 0.3:               # glare streak
                over = np.zeros_like(img)
                p0 = q[self.rng.randint(0, 3)].astype(int)
                p1 = q[self.rng.randint(0, 3)].astype(int)
                cv2.line(over, tuple(map(int, p0)), tuple(map(int, p1)), (255, 255, 255), int(cw * 0.12))
                over = cv2.GaussianBlur(over, (21, 21), 0)
                img = np.clip(img.astype(np.int32) + over.astype(np.int32) * 0.7, 0, 255).astype(np.uint8)
            objs.append((cls, q))
        return photometric(img, self.rng), objs

    def sample(self, real_share: float = 0.5):
        import cv2
        img, objs = self.real() if self.rng.random() < real_share else self.synth()
        h, w = img.shape[:2]
        small = cv2.resize(img, (IN_W, IN_H), interpolation=cv2.INTER_AREA)
        s = np.array([IN_W / w, IN_H / h], np.float32)
        objs = [(c, finder.order_corners(q * s)) for c, q in objs]
        return normalise(small), make_target(objs)

    def batch(self, n: int, real_share: float = 0.5):
        xs, hs, qs, ms = [], [], [], []
        for _ in range(n):
            x, (hh, qq, mm) = self.sample(real_share)
            xs.append(x); hs.append(hh); qs.append(qq); ms.append(mm)
        return np.stack(xs), np.stack(hs), np.stack(qs), np.stack(ms)


# ------------------------------------------------------------------ training

def train(args):
    import torch

    torch.manual_seed(0)
    torch.set_num_threads(args.threads)
    data = Data(args.bench, args.library, args.cards, cache_dir=args.out.parent)
    net = FinderNet(pretrained=True)
    opt = torch.optim.AdamW(net.parameters(), lr=args.lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=args.lr, total_steps=args.steps, pct_start=0.05)
    log = []
    args.out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    net.train()
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(1)              # the next batch is drawn while the network trains (OpenCV frees the GIL)
    nxt = pool.submit(data.batch, args.batch, args.real_share)
    for step in range(1, args.steps + 1):
        x, th, tq, tm = (torch.from_numpy(a) for a in nxt.result())
        nxt = pool.submit(data.batch, args.batch, args.real_share)
        heat, quad = net(x)
        lh = focal_loss(heat, th)
        m = tm[:, None]
        lq = (torch.abs(quad - tq) * m).sum() / m.sum().clamp(min=1) / 8 * 8   # mean L1 per coordinate x 8
        loss = lh + args.quad_weight * lq
        opt.zero_grad()
        loss.backward()
        opt.step()
        sched.step()
        if step % 25 == 0 or step == 1:
            rec = {"step": step, "loss": round(loss.item(), 4), "heat": round(lh.item(), 4), "quad": round(lq.item(), 4),
                   "s_per_step": round((time.time() - t0) / step, 2)}
            log.append(rec)
            print(rec, flush=True)
        if step % 500 == 0 or step == args.steps:
            torch.save(net.state_dict(), args.out / "finder.pt")
    (args.out / "train_log.json").write_text(json.dumps({"args": {k: str(v) for k, v in vars(args).items()}, "log": log}, indent=0))
    return net


def export(net, out: Path, version: str):
    import torch

    net.eval()
    x = torch.zeros(1, 3, IN_H, IN_W)
    path = out / "finder.onnx"
    try:
        torch.onnx.export(net, (x,), str(path), input_names=["image"], output_names=["heat", "quad"],
                          opset_version=17, dynamo=False)
    except Exception as e:  # newer torch: the TorchScript exporter may be gone
        print(f"legacy export failed ({e}); trying the dynamo exporter")
        torch.onnx.export(net, (x,), str(path), input_names=["image"], output_names=["heat", "quad"], dynamo=True)
    meta = {"version": version, "in_w": IN_W, "in_h": IN_H, "stride": STRIDE, "quad_unit": QUAD_UNIT,
            "classes": list(CLASSES), "backbone": "torchvision mobilenet_v3_small IMAGENET1K_V1 (BSD-3-Clause)",
            "code": "Drop Rate tools/live_check/train/finder_net.py"}
    (out / "finder.json").write_text(json.dumps(meta, indent=1))
    return path


def check_export(net, onnx_path: Path, bench: Path, n: int = 100) -> dict:
    """21b 6.2: run real frames through the original and the export; corners must agree within 2% of
    the frame diagonal."""
    import torch
    sys.path.insert(0, str(HERE.parent))
    from engine.finder_net_onnx import TrainedFinder, decode, prepare
    from engine.recognise import read_frame

    rows = [json.loads(l) for l in (bench / "labels" / "corners.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    frames = sorted({r["frame"] for r in rows})[:n]
    tf = TrainedFinder(onnx_path)
    worst, compared = 0.0, 0
    net.eval()
    for f in frames:
        rgb = read_frame(bench / f)
        with torch.no_grad():
            h, q = net(torch.from_numpy(prepare(rgb)))
        a = decode(h[0].numpy(), q[0].numpy())
        b = tf.detect(rgb)
        for da, db in zip(a, b):
            d = np.abs(np.array(da.corners) - np.array(db.corners)) * [rgb.shape[1], rgb.shape[0]]
            worst = max(worst, float(np.linalg.norm(d, axis=1).max() / np.hypot(*rgb.shape[:2])))
            compared += 1
    return {"frames": len(frames), "detections_compared": compared, "worst_corner_gap_of_diagonal": worst,
            "passes_2pct": worst <= 0.02}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bench", type=Path, default=DEFAULT_BENCH)
    ap.add_argument("--library", type=Path, default=DEFAULT_LIBRARY)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--steps", type=int, default=3000)
    ap.add_argument("--batch", type=int, default=16)
    ap.add_argument("--lr", type=float, default=2e-3)
    ap.add_argument("--cards", type=int, default=2500)
    ap.add_argument("--real-share", type=float, default=0.5)
    ap.add_argument("--quad-weight", type=float, default=1.0)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--version", default="trained-1")
    ap.add_argument("--export-only", action="store_true")
    args = ap.parse_args(argv)
    if args.export_only:
        import torch
        net = FinderNet(pretrained=False)
        net.load_state_dict(torch.load(args.out / "finder.pt"))
    else:
        net = train(args)
    path = export(net, args.out, args.version)
    print(json.dumps(check_export(net, path, args.bench), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
