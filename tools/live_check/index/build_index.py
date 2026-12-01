"""Build the Live Check reference library (plan 21 WP-B build step 1, plan 21b section 7.1).

For each reference card in the launch games with a verified picture, read the picture once from
Drop Rate's own Supabase Storage (read-only login, at most 8 at a time), check its SHA-256
against tcg.reference_image_mirrors, make its signature with the picture model, and write a
versioned library:

    <out>/<version>/manifest.json    model file and hash, licence, signature length, counts, build date
    <out>/<version>/signatures.f16   one row per card, unit length, float16, in cards.json order
    <out>/<version>/cards.json       ref_key, name, set, number, language, system_code, provider_id
    <out>/<version>/thumbs/<hex>.jpg 96x134 JPEG per card, for panels
    <out>/<version>/failed.json      cards that could not be read or did not match their hash

Resumable: finished cards are kept in <out>/<version>/parts/ and skipped on a re-run. The same
inputs and model give the same files. Nothing here touches Cloudflare (removed from the stack on
1 Dec 2026) or writes anywhere except <out>.

Inputs:
    --cards     CSV with ref_key,name,set,number,language,system_code,provider_id,object_key,content_sha256
                (a read-only export; see export_card_list.sql beside this file)
    --secrets   a file with SUPABASE_URL, SUPABASE_ANON_KEY, LIVE_CHECK_EMAIL, LIVE_CHECK_PASSWORD
                (a dedicated read-only login; the values are never printed or logged)
    --model     the ONNX picture model (DINOv2 small, 224x224 input)
    --out       the library folder (Google Drive: G:\\My Drive\\Drop Rate - Live Check\\library)

Run with the Live Check environment (numpy, opencv-python-headless, onnxruntime; standard library
for everything else):
    live-check-venv\\Scripts\\python.exe tools\\live_check\\index\\build_index.py --cards ... --secrets ... --out ...
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

BUCKET = "drop-rate-private"
KEY_PREFIX = "drop-rate/private-media/"
MAX_PARALLEL = 8                      # owner's limit, 1 Dec 2026
INPUT = 224                           # the ONNX export accepts 224x224 only
THUMB = (96, 134)
MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
PAD_RGB = tuple(int(round(v * 255)) for v in MEAN)  # pads to zero after normalising
PART_SIZE = 256
MAX_FAIL_RATE = 0.05                  # stop if more than 5% of reads fail


# ----------------------------------------------------------------------------- pictures

def trim_plain_border(rgb: np.ndarray, tol: float = 10.0, max_frac: float = 0.08) -> np.ndarray:
    """Cut a plain (near one-colour) border a provider added round the scan (21b 7.1)."""
    h, w = rgb.shape[:2]
    top, bottom, left, right = 0, h, 0, w

    def plain(strip):
        return strip.size and float(np.abs(strip.astype(np.float32) - strip.reshape(-1, 3).mean(0)).mean()) < tol

    lim_h, lim_w = int(h * max_frac), int(w * max_frac)
    while top < lim_h and plain(rgb[top:top + 1, left:right]):
        top += 1
    while h - bottom < lim_h and plain(rgb[bottom - 1:bottom, left:right]):
        bottom -= 1
    while left < lim_w and plain(rgb[top:bottom, left:left + 1]):
        left += 1
    while w - right < lim_w and plain(rgb[top:bottom, right - 1:right]):
        right -= 1
    return rgb[top:bottom, left:right]


def letterbox(rgb: np.ndarray, size: int = INPUT) -> np.ndarray:
    """Fit the whole card into a size x size square, padded with the model's mean colour.

    The model export takes squares only (plan 21 Log, 1 Dec), so the 5:7 card keeps its shape and
    the sides are padded. Benchmark crops must go through exactly the same function."""
    import cv2

    h, w = rgb.shape[:2]
    scale = size / max(h, w)
    nh, nw = max(1, round(h * scale)), max(1, round(w * scale))
    small = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_AREA)
    out = np.empty((size, size, 3), dtype=np.uint8)
    out[:] = PAD_RGB
    y0, x0 = (size - nh) // 2, (size - nw) // 2
    out[y0:y0 + nh, x0:x0 + nw] = small
    return out


def to_input(square_rgb: np.ndarray) -> np.ndarray:
    x = (square_rgb.astype(np.float32) / 255.0 - MEAN) / STD
    return x.transpose(2, 0, 1)


def decode(data: bytes) -> np.ndarray:
    import cv2

    arr = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if arr is None:
        raise ValueError("picture could not be decoded")
    return arr[:, :, ::-1].copy()  # BGR -> RGB


def thumbnail_jpeg(rgb: np.ndarray) -> bytes:
    import cv2

    small = cv2.resize(rgb, THUMB, interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", small[:, :, ::-1], [cv2.IMWRITE_JPEG_QUALITY, 80])
    if not ok:
        raise ValueError("thumbnail could not be encoded")
    return buf.tobytes()


class OnnxEmbedder:
    """The picture model: the class-token output, made unit length (384 numbers for DINOv2 small)."""

    def __init__(self, model_path: Path, threads: int = 0):
        import onnxruntime as ort

        opts = ort.SessionOptions()
        if threads:
            opts.intra_op_num_threads = threads
        self.session = ort.InferenceSession(str(model_path), opts, providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name
        self.model_sha256 = hashlib.sha256(Path(model_path).read_bytes()).hexdigest()
        self.model_file = Path(model_path).name

    def __call__(self, batch: np.ndarray) -> np.ndarray:
        out = self.session.run(None, {self.input_name: batch.astype(np.float32)})[0][:, 0, :]
        return out / np.linalg.norm(out, axis=1, keepdims=True)


# ----------------------------------------------------------------------------- reading from Supabase

def read_secrets(path: Path) -> dict:
    """KEY=value lines. Values are returned, never printed."""
    values = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip()
    missing = [k for k in ("SUPABASE_URL", "SUPABASE_ANON_KEY", "LIVE_CHECK_EMAIL", "LIVE_CHECK_PASSWORD")
               if not values.get(k)]
    if missing:
        raise SystemExit(f"the secrets file is missing: {', '.join(missing)}")
    if not values["SUPABASE_URL"].startswith("https://"):
        raise SystemExit("SUPABASE_URL must start with https://")
    return values


class SupabaseReader:
    """Signs in with the dedicated read-only login and reads private-media pictures."""

    def __init__(self, secrets: dict, opener=urllib.request.urlopen, timeout: float = 30.0):
        self.base = secrets["SUPABASE_URL"].rstrip("/")
        self._anon = secrets["SUPABASE_ANON_KEY"]
        self._email = secrets["LIVE_CHECK_EMAIL"]
        self._password = secrets["LIVE_CHECK_PASSWORD"]
        self._open = opener
        self.timeout = timeout
        self._lock = threading.Lock()
        self._token = None
        self._refresh = None
        self._expires = 0.0

    def _auth(self, grant: str, body: dict) -> None:
        req = urllib.request.Request(
            f"{self.base}/auth/v1/token?grant_type={grant}", data=json.dumps(body).encode(),
            headers={"apikey": self._anon, "Content-Type": "application/json"}, method="POST")
        try:
            with self._open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise SystemExit(f"sign-in refused (HTTP {exc.code}); check the read-only login") from None
        self._token, self._refresh = data["access_token"], data.get("refresh_token")
        self._expires = time.time() + float(data.get("expires_in", 3600)) - 120

    def token(self) -> str:
        with self._lock:
            if self._token is None:
                self._auth("password", {"email": self._email, "password": self._password})
            elif time.time() >= self._expires:
                if self._refresh:
                    self._auth("refresh_token", {"refresh_token": self._refresh})
                else:
                    self._auth("password", {"email": self._email, "password": self._password})
            return self._token

    def get(self, object_key: str) -> bytes:
        if not object_key.startswith(KEY_PREFIX) or ".." in object_key:
            raise ValueError("only private-media pictures may be read")
        url = f"{self.base}/storage/v1/object/authenticated/{BUCKET}/{urllib.parse.quote(object_key)}"
        last = None
        for attempt in range(3):
            req = urllib.request.Request(url, headers={"apikey": self._anon,
                                                       "Authorization": f"Bearer {self.token()}"})
            try:
                with self._open(req, timeout=self.timeout) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                last = f"HTTP {exc.code}"
                if exc.code in (400, 401, 403, 404):
                    break
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                last = type(exc).__name__
            time.sleep(2 ** attempt)
        raise IOError(last or "read failed")


# ----------------------------------------------------------------------------- the build

@dataclass(frozen=True)
class Card:
    ref_key: str
    name: str
    set: str
    number: str
    language: str
    system_code: str
    provider_id: str
    object_key: str
    content_sha256: str


def read_cards(path: Path) -> list[Card]:
    with open(path, newline="", encoding="utf-8") as fh:
        rows = [Card(**{k: (r.get(k) or "") for k in Card.__dataclass_fields__}) for r in csv.DictReader(fh)]
    seen, out = set(), []
    for c in sorted(rows, key=lambda c: c.ref_key):
        if c.ref_key in seen or not c.object_key:
            continue
        seen.add(c.ref_key)
        out.append(c)
    return out


def fetch_one(reader, card: Card) -> tuple[Card, bytes | None, str | None]:
    try:
        data = reader.get(card.object_key)
    except (IOError, ValueError) as exc:
        return card, None, str(exc)
    if card.content_sha256 and hashlib.sha256(data).hexdigest() != card.content_sha256:
        return card, None, "picture does not match its recorded SHA-256"
    return card, data, None


def build(cards: list[Card], reader, embed, out: Path, version: str, parallel: int = MAX_PARALLEL,
          log=print) -> dict:
    if not 1 <= parallel <= MAX_PARALLEL:
        raise ValueError(f"parallel must be 1..{MAX_PARALLEL}")
    root = out / version
    parts, thumbs = root / "parts", root / "thumbs"
    parts.mkdir(parents=True, exist_ok=True)
    thumbs.mkdir(parents=True, exist_ok=True)
    done: dict[str, np.ndarray] = {}
    for p in sorted(parts.glob("part-*.npz")):
        z = np.load(p)
        done.update(zip(z["keys"].tolist(), z["sigs"]))
    failed = {}
    fail_path = root / "failed.json"
    if fail_path.exists():
        failed = json.loads(fail_path.read_text(encoding="utf-8"))
    todo = [c for c in cards if c.ref_key not in done]
    log(f"{len(cards)} cards, {len(done)} already done, {len(todo)} to read")
    part_no = len(list(parts.glob("part-*.npz")))
    tried = 0
    for start in range(0, len(todo), PART_SIZE):
        chunk = todo[start:start + PART_SIZE]
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            results = list(pool.map(lambda c: fetch_one(reader, c), chunk))
        keys, inputs = [], []
        for card, data, err in results:
            tried += 1
            if err:
                failed[card.ref_key] = err
                continue
            try:
                rgb = trim_plain_border(decode(data))
                (thumbs / f"{card.ref_key[2:]}.jpg").write_bytes(thumbnail_jpeg(rgb))
                inputs.append(to_input(letterbox(rgb)))
                keys.append(card.ref_key)
                failed.pop(card.ref_key, None)
            except ValueError as exc:
                failed[card.ref_key] = str(exc)
        if tried >= 50 and len(failed) / max(tried, 1) > MAX_FAIL_RATE:
            fail_path.write_text(json.dumps(failed, indent=1), encoding="utf-8")
            raise SystemExit(f"stopping: {len(failed)} of {tried} reads failed (over 5%); see failed.json")
        if keys:
            sigs = np.concatenate([embed(np.stack(inputs[i:i + 8])) for i in range(0, len(inputs), 8)])
            part_no += 1
            np.savez(parts / f"part-{part_no:05d}.npz", keys=np.array(keys), sigs=sigs.astype(np.float32))
            done.update(zip(keys, sigs))
        fail_path.write_text(json.dumps(failed, indent=1, sort_keys=True), encoding="utf-8")
        log(f"  {min(start + PART_SIZE, len(todo))}/{len(todo)} read, {len(failed)} failed so far")
    return finish(cards, done, failed, embed, root, version)


def finish(cards, done, failed, embed, root: Path, version: str) -> dict:
    kept = [c for c in cards if c.ref_key in done]
    sigs = np.stack([done[c.ref_key] for c in kept]).astype(np.float32) if kept else np.zeros((0, 384), np.float32)
    if len(sigs):
        sigs /= np.linalg.norm(sigs, axis=1, keepdims=True)
    sigs.astype(np.float16).tofile(root / "signatures.f16")
    card_rows = [{"ref_key": c.ref_key, "name": c.name, "set": c.set, "number": c.number,
                  "language": c.language, "system_code": c.system_code, "provider_id": c.provider_id}
                 for c in kept]
    (root / "cards.json").write_text(json.dumps(card_rows, ensure_ascii=False, indent=0), encoding="utf-8")
    counts: dict[str, int] = {}
    for c in kept:
        counts[f"{c.system_code}/{c.language}"] = counts.get(f"{c.system_code}/{c.language}", 0) + 1
    manifest = {
        "version": version,
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": {"file": getattr(embed, "model_file", "test"), "sha256": getattr(embed, "model_sha256", "test"),
                  "source": "huggingface.co/Xenova/dinov2-small (ONNX copy of facebook/dinov2-small)",
                  "licence": "Apache-2.0", "input": f"{INPUT}x{INPUT} letterboxed, ImageNet mean/std"},
        "signature_length": int(sigs.shape[1]) if len(sigs) else 384, "dtype": "float16",
        "cards": len(kept), "failed": len(failed), "counts": dict(sorted(counts.items())),
        "signatures_sha256": hashlib.sha256((root / "signatures.f16").read_bytes()).hexdigest(),
        "cards_sha256": hashlib.sha256((root / "cards.json").read_bytes()).hexdigest(),
    }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build the Live Check reference library")
    ap.add_argument("--cards", type=Path, required=True)
    ap.add_argument("--secrets", type=Path, required=True)
    ap.add_argument("--model", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--version", default=datetime.now(timezone.utc).strftime("v%Y%m%d"))
    ap.add_argument("--parallel", type=int, default=MAX_PARALLEL)
    ap.add_argument("--limit", type=int, default=0, help="only the first N cards (a trial run)")
    args = ap.parse_args(argv)
    repo = Path(__file__).resolve().parents[3]
    for p in (args.out, args.secrets):
        try:
            p.resolve().relative_to(repo)
            raise SystemExit(f"refusing to use a path inside the repository: {p}")
        except ValueError:
            pass
    cards = read_cards(args.cards)
    if args.limit:
        cards = cards[:args.limit]
    reader = SupabaseReader(read_secrets(args.secrets))
    manifest = build(cards, reader, OnnxEmbedder(args.model), args.out, args.version, args.parallel)
    print(json.dumps({k: manifest[k] for k in ("version", "cards", "failed", "counts")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
