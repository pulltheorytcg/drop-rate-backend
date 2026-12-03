"""Adapters for the CardCorpus Pokémon scanner's Apache-2.0 language classifier and number reader.

Third-party models, used only through the readers.py interface so Drop Rate's own models can replace
them. The weights stay on Google Drive (never in this repository):

    G:\\My Drive\\Drop Rate - Live Check\\third_party\\cardcorpus\\hf\\models\\language-classifier.onnx
    ...\\third_party\\cardcorpus\\onnx\\number-reader.onnx   (made by export_cardcorpus.py from
                                                             number-reader.safetensors)

What is copied from the CardCorpus scanner (https://github.com/cardcorpus/pokemon-card-scanner,
Apache-2.0, Copyright 2026 The CardCorpus Authors; see tools/live_check/THIRD_PARTY_NOTICES.md): the
classifier's crop layout (name bar, foot, rules text; 448 wide; ImageNet mean/std) and language
order, the number reader's strip cutting (six slots, offset grid, 1.55 x 2.1 box growth, 48 x 384
grey strips) and its vote rule. The code here is Drop Rate's own (numpy + OpenCV + onnxruntime; no
PIL, no torch, no timm, nothing from their package is imported or run).

Not used: their DINOv3 matcher (DINOv3 licence), their print picker and index (not needed), their
OCR language reader (needs RapidOCR).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Sequence

import numpy as np

from .ctc import greedy, log_softmax, loglik
from .readers import LanguageGuess, NumberRead

THIRD_PARTY = Path(r"G:\My Drive\Drop Rate - Live Check\third_party\cardcorpus")
LANGUAGE_MODEL = THIRD_PARTY / "hf" / "models" / "language-classifier.onnx"
NUMBER_SETTINGS = THIRD_PARTY / "hf" / "models" / "number-reader.json"
NUMBER_MODEL = THIRD_PARTY / "onnx" / "number-reader.onnx"

# ------------------------------------------------------------------ language classifier

CLASSIFIER_LANGUAGES = ["en", "fr", "de", "es", "it", "pt", "ja", "ko", "zh-Hans", "zh-Hant", "th", "id"]
CLASSIFIER_WIDTH = 448
# (x0, y0, x1, y1) as fractions of the upright card, then the height each part is resized to; stacked top to bottom
PARTS_336 = (((0.0, 0.02, 0.75, 0.11), 80), ((0.0, 0.88, 0.75, 0.99), 80), ((0.04, 0.58, 0.96, 0.84), 176))
MEAN = np.array([0.485, 0.456, 0.406], np.float32)
STD = np.array([0.229, 0.224, 0.225], np.float32)


def _session(path: Path, threads: int):
    import onnxruntime as ort

    opts = ort.SessionOptions()
    if threads:
        opts.intra_op_num_threads = threads
    return ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])


class CardCorpusLanguage:
    """LanguageReader over the CardCorpus LCNet-050 classifier (12 languages)."""
    name = "cardcorpus-language-classifier"

    def __init__(self, path: Path = LANGUAGE_MODEL, threads: int = 0):
        self.session = _session(path, threads)
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        if inp.shape[2] != 336:
            raise ValueError(f"expected the 336-high classifier, got input {inp.shape}")

    def input(self, rgb: np.ndarray) -> np.ndarray:
        import cv2

        h, w = rgb.shape[:2]
        parts = []
        for (x0, y0, x1, y1), ph in PARTS_336:
            part = rgb[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)]
            parts.append(cv2.resize(part, (CLASSIFIER_WIDTH, ph), interpolation=cv2.INTER_CUBIC).astype(np.float32) / 255)
        x = (np.concatenate(parts, 0) - MEAN) / STD
        return x.transpose(2, 0, 1)[None].astype(np.float32)

    def logits(self, rgb: np.ndarray) -> np.ndarray:
        return self.session.run(None, {self.input_name: self.input(rgb)})[0][0].astype(np.float64)

    def guess(self, rgb: np.ndarray) -> LanguageGuess:
        z = self.logits(rgb)
        p = np.exp(z - z.max())
        p /= p.sum()
        best = int(np.argmax(p))
        return LanguageGuess(CLASSIFIER_LANGUAGES[best], float(p[best]),
                             {lang: round(float(v), 5) for lang, v in zip(CLASSIFIER_LANGUAGES, p)})


# ------------------------------------------------------------------ number reader

STRIP_H, STRIP_W = 48, 384
GRID = ((-0.025, -0.012, 0, 0.012, 0.025), (-0.04, 0, 0.04), (0.92, 1.12))   # dy, dx, scale
CODE_RE = re.compile(r"^[0-9A-Z][0-9A-Z/.\-]{1,11}$")


def parse_nd(s: str):
    m = re.fullmatch(r"(\d{1,3})/(\d{1,3})", s)
    if not m:
        return None
    n, d = int(m.group(1)), int(m.group(2))
    if d < 10 or d > 300 or n < 1 or n > d + 60:
        return None
    return (n, d)


def plausible_code(s: str) -> bool:
    return bool(CODE_RE.fullmatch(s) and any(c.isdigit() for c in s) and len(s) >= 3)


class CardCorpusNumber:
    """NumberReader over the CardCorpus CRNN (ONNX export of number-reader.safetensors).

    slots: where numbers are printed, as fractions of the card. The defaults are CardCorpus's six
    Pokémon slots; `extra_slots` adds Drop Rate's own (e.g. One Piece's foot, bottom right)."""
    name = "cardcorpus-number-reader"

    def __init__(self, model: Path = NUMBER_MODEL, settings: Path = NUMBER_SETTINGS, threads: int = 0,
                 extra_slots: Sequence[dict] = (), grid=GRID):
        s = json.loads(Path(settings).read_text(encoding="utf-8"))
        self.charset = s["charset"]
        self.slots = list(s["slots"]) + list(extra_slots)
        self.denoms = set(s.get("denominators") or [])
        self.grid = grid
        self.session = _session(model, threads)
        self.input_name = self.session.get_inputs()[0].name

    def strips(self, rgb: np.ndarray) -> np.ndarray:
        import cv2

        grey = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        H, W = grey.shape
        dys, dxs, scs = self.grid
        out = []
        for s in self.slots:
            for dy in dys:
                for dx in dxs:
                    for sc in scs:
                        bw, bh = s["w"] * W * 1.55 * sc, s["h"] * H * 2.1 * sc
                        cx, cy = (s["cx"] + dx) * W, (s["cy"] + dy) * H
                        x0, y0, x1, y1 = int(cx - bw / 2), int(cy - bh / 2), int(cx + bw / 2), int(cy + bh / 2)
                        # outside the card reads as black, as a PIL crop does
                        pad = np.zeros((max(1, y1 - y0), max(1, x1 - x0)), np.uint8)
                        sx0, sy0, sx1, sy1 = max(0, x0), max(0, y0), min(W, x1), min(H, y1)
                        if sx1 > sx0 and sy1 > sy0:
                            pad[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0] = grey[sy0:sy1, sx0:sx1]
                        out.append(self._to_input(pad))
        return np.stack(out)[:, None]

    @staticmethod
    def _to_input(strip: np.ndarray) -> np.ndarray:
        import cv2

        h, w = strip.shape
        nw = min(STRIP_W, max(16, int(w * STRIP_H / max(1, h))))
        interp = cv2.INTER_AREA if h > STRIP_H else cv2.INTER_CUBIC
        small = cv2.resize(strip, (nw, STRIP_H), interpolation=interp)
        arr = np.full((STRIP_H, STRIP_W), 0.5, np.float32)
        arr[:, :nw] = small.astype(np.float32) / 255.0
        return arr

    def logits(self, rgb: np.ndarray) -> np.ndarray:
        x = self.strips(rgb)
        out = [self.session.run(None, {self.input_name: x[i:i + 90]})[0] for i in range(0, len(x), 90)]
        return np.concatenate(out).astype(np.float64)      # (variants, T, classes)

    def free_read(self, logits: np.ndarray) -> tuple[str | None, int]:
        votes: dict = {}
        for j in range(logits.shape[0]):
            text = greedy(logits[j], self.charset)
            nd = parse_nd(text)
            key = nd if nd else (text if plausible_code(text) else None)
            if key is not None:
                v = votes.setdefault(key, [text, 0])
                v[1] += 1
        if not votes:
            return None, 0
        key, (text, n) = max(votes.items(), key=lambda kv: (
            kv[1][1] + (6 if isinstance(kv[0], tuple) and kv[0][1] in self.denoms else 0)
            + (2 if isinstance(kv[0], tuple) else 0)))
        return text, n

    def spellings(self, number: str) -> list[str]:
        t = re.sub(r"\s+", "", number or "").upper()
        out = {t}
        m = re.fullmatch(r"(\d{1,3})/(\d{1,3})", t)
        if m:
            n, d = m.groups()
            out |= {f"{int(n)}/{d}", f"{int(n):0{len(d)}d}/{d}"}
        return [x for x in out if x and all(c in self.charset for c in x)]

    def fit(self, logits: np.ndarray, numbers: Sequence[str]) -> dict:
        lp = log_softmax(logits)
        out = {}
        for number in dict.fromkeys(numbers):
            best = None
            for sp in self.spellings(number):
                ll = float(loglik(lp, [self.charset.index(c) + 1 for c in sp]).max())
                best = ll if best is None else max(best, ll)
            if best is not None:
                out[number] = round(best, 3)
        return out

    def read(self, rgb: np.ndarray, numbers: Sequence[str] = ()) -> NumberRead:
        z = self.logits(rgb)
        text, votes = self.free_read(z)
        return NumberRead(text, votes, self.fit(z, numbers) if numbers else {})
