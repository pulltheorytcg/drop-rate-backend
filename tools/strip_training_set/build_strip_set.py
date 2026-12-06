"""Build the number-strip training set for our own number reader (Plan 25 step d, 6 Dec 2026).

The owner said yes to training on the card pictures (6 Dec 2026). Limits: internal use only; the
pictures are never republished; labels come from the card library's own numbers only (never
CardSight, never a seller's answer, never the paid reader); nothing here accepts or adds anything.

Input: a manifest (tab-separated: system_code, language, provider_id, card_number, image_url),
exported read-only from tcg.reference_cards. Output, on the external drive (never the repo):

    <out>/pictures/<system>/<id>.<ext>      the reference picture, fetched once (resumable)
    <out>/crops/<system>/<id>.png           the printed number, cut where the free detector found it
    <out>/train/<system>/<id>_<k>.jpg       phone-like versions (text 20-45 px high, blur, glare, tilt,
                                            noise, JPEG), the recogniser's training images
    <out>/rec_gt_train.txt, rec_gt_val.txt  PaddleOCR recognition labels ("path<TAB>NUMBER"); a card
                                            number is wholly in train or wholly in val (no leakage)
    <out>/report.json                       counts per game: fetched, found, missed (and why), images

Usage (from the repo root, with the training environment on D:):
    python tools/strip_training_set/build_strip_set.py --manifest M.tsv --out "D:/Drop Rate Work/Scanner and benchmark data/strip-set-v1"
Options: --games ONE_PIECE_CARD_GAME,... --limit N (per game) --augment 12 --fetch-only --skip-fetch
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import logging
import os
import random
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

log = logging.getLogger("build_strip_set")

SEED = 20261206
BAND = (0.80, 1.0)            # the bottom of the card, where the printed number sits on every game we scan
AUGMENTATIONS = 12
VAL_SHARE = 10                # percent of card numbers kept for validation
FETCH_CONCURRENCY_PER_HOST = max(1, min(2, int(os.environ.get("STRIP_FETCH_PER_HOST", "2") or 2)))
FETCH_PAUSE_S = 0.2
FETCH_TIMEOUT_S = 20.0
MAX_PICTURE_BYTES = 6_000_000
# 6 Dec 2026 (Railway volume 5 GB): stop cleanly when the disk is nearly full.
MIN_FREE_BYTES = 300 * 1024 * 1024
USER_AGENT = "Mozilla/5.0 (DropRate internal training set; one fetch per picture)"
NUMBER = re.compile(r"^([A-Za-z]{1,5}[0-9]{0,3}[A-Za-z]?-[0-9]{2,4}[A-Za-z]?|[0-9]{1,3}/[0-9]{2,3})$")


@dataclass(frozen=True)
class Card:
    system: str
    language: str
    provider_id: str
    number: str
    url: str

    @property
    def key(self) -> str:
        return hashlib.sha1(f"{self.system}|{self.language}|{self.provider_id}".encode()).hexdigest()[:16]


def read_manifest(lines: Iterable[str]) -> list[Card]:
    cards, seen = [], set()
    for line in lines:
        parts = line.rstrip("\n").split("\t")
        if len(parts) != 5 or parts[0] == "system_code":
            continue
        system, language, provider_id, number, url = (p.strip() for p in parts)
        if not NUMBER.match(number) or not url.startswith("https://"):
            continue
        card = Card(system, language, provider_id, number, url)
        if card.key not in seen:
            seen.add(card.key)
            cards.append(card)
    return cards


def label_key(text: str) -> str:
    """Comparison key for a printed number: upper case, no spaces; O read in a digit run counts as 0."""
    text = re.sub(r"\s+", "", str(text or "")).upper()
    return re.sub(r"(?<=[0-9-])O|O(?=[0-9])", "0", text)


def edit_distance(a: str, b: str) -> int:
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def best_box(results: Sequence[Any], number: str) -> tuple[list, str, tuple[float, float]] | None:
    """The detected text box that holds the library's number (exact or one character off), else None.

    A box may hold more than the number ("OP17-072 SR"): the number must appear inside it, and the
    returned span (start, end) is the share of the box's text the number takes, so the crop can be
    trimmed to the number alone (the label is the number only)."""
    wanted = label_key(number)
    best = None
    for box, text, _score in results or []:
        got = label_key(text)
        if not got:
            continue
        starts = range(max(1, len(got) - len(wanted) + 1))
        scored = [(edit_distance(wanted, got[i:i + len(wanted)]), i) for i in starts]
        distance, start = min(scored) if scored else (len(wanted), 0)
        if distance <= (1 if len(wanted) >= 6 else 0) and (best is None or distance < best[0]):
            span = (start / len(got), min(1.0, (start + len(wanted)) / len(got)))
            best = (distance, box, text, span)
    return (best[1], best[2], best[3]) if best else None


def is_val(number: str) -> bool:
    return int(hashlib.sha1(label_key(number).encode()).hexdigest(), 16) % 100 < VAL_SHARE


def crop_number(picture, box, span: tuple[float, float] = (0.0, 1.0), *, margin_x: float = 0.06,
                margin_y: float = 0.30):
    """Cut the number out of the band picture with a margin, upright, trimmed to its span in the box."""
    xs, ys = [p[0] for p in box], [p[1] for p in box]
    left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
    left, right = left + (right - left) * span[0], left + (right - left) * span[1]
    width, height = right - left, bottom - top
    # A box trimmed on the right (a rarity mark after the number) gets no right margin.
    right_margin = margin_x if span[1] >= 1.0 else 0.0
    left, right = max(0, left - width * margin_x), min(picture.width, right + width * right_margin)
    top, bottom = max(0, top - height * margin_y), min(picture.height, bottom + height * margin_y)
    return picture.crop((round(left), round(top), round(right), round(bottom)))


def augment(crop, rng: random.Random, count: int) -> list:
    """Phone-like versions of one number crop: small text, blur, glare, tilt, noise, JPEG."""
    import numpy as np  # noqa: PLC0415
    from PIL import Image, ImageEnhance, ImageFilter  # noqa: PLC0415
    out = []
    base = crop.convert("RGB")
    for _ in range(count):
        image = base.copy()
        angle = rng.uniform(-3.0, 3.0)
        image = image.rotate(angle, resample=Image.BICUBIC, expand=True, fillcolor=tuple(int(v) for v in
                             np.asarray(base).reshape(-1, 3).mean(axis=0)))
        height = rng.randint(20, 45)
        width = max(8, round(image.width * height / max(1, image.height) * rng.uniform(0.9, 1.1)))
        image = image.resize((width, height), Image.BILINEAR)
        image = ImageEnhance.Brightness(image).enhance(rng.uniform(0.6, 1.35))
        image = ImageEnhance.Contrast(image).enhance(rng.uniform(0.6, 1.3))
        if rng.random() < 0.6:
            image = image.filter(ImageFilter.GaussianBlur(rng.uniform(0.3, 1.2)))
        pixels = np.asarray(image).astype(np.float32)
        if rng.random() < 0.35:  # glare: a soft bright patch
            cy, cx = rng.uniform(0, height), rng.uniform(0, width)
            yy, xx = np.mgrid[0:height, 0:width]
            spot = np.exp(-(((yy - cy) / (height * 0.8)) ** 2 + ((xx - cx) / (width * 0.25)) ** 2))
            pixels += spot[..., None] * rng.uniform(40, 120)
        pixels += np.random.default_rng(rng.randrange(1 << 30)).normal(0, rng.uniform(0, 8), pixels.shape)
        image = Image.fromarray(np.clip(pixels, 0, 255).astype(np.uint8))
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=rng.randint(35, 90))
        out.append(Image.open(io.BytesIO(buffer.getvalue())).convert("RGB"))
    return out


def picture_path(out: Path, card: Card) -> Path:
    return out / "pictures" / card.system / card.key


def crop_path(out: Path, card: Card) -> Path:
    return out / "crops" / card.system / f"{card.key}.png"


def no_number_path(out: Path, card: Card) -> Path:
    """Marker: this picture was read and its number was not found (the picture itself may be gone)."""
    return out / "crops" / card.system / f"{card.key}.none"


class LowDisk(RuntimeError):
    """Free space on the output disk fell below MIN_FREE_BYTES."""


def check_disk(out: Path) -> None:
    import shutil  # noqa: PLC0415
    free = shutil.disk_usage(out).free
    if free < MIN_FREE_BYTES:
        raise LowDisk(f"free space {free // (1024 * 1024)} MB is below {MIN_FREE_BYTES // (1024 * 1024)} MB")


async def fetch_all(cards: Sequence[Card], out: Path) -> Counter:
    """Fetch each picture once (skipped when already on disk), politely per host."""
    import httpx  # noqa: PLC0415
    counts: Counter = Counter()
    gates: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(FETCH_CONCURRENCY_PER_HOST))
    async with httpx.AsyncClient(timeout=FETCH_TIMEOUT_S, headers={"User-Agent": USER_AGENT},
                                 follow_redirects=True) as client:
        async def one(card: Card) -> None:
            target = picture_path(out, card)
            if target.exists() or crop_path(out, card).exists() or no_number_path(out, card).exists():
                counts["already_fetched"] += 1          # on disk, or already cut (and its picture discarded)
                return
            check_disk(out)
            host = card.url.split("://", 1)[-1].split("/", 1)[0]
            async with gates[host]:
                await asyncio.sleep(FETCH_PAUSE_S)
                try:
                    response = await client.get(card.url)
                except Exception as exc:  # noqa: BLE001
                    counts[f"fetch_error:{host}:{type(exc).__name__}"] += 1
                    return
            if response.status_code != 200 or not response.content or len(response.content) > MAX_PICTURE_BYTES:
                counts[f"fetch_http:{host}:{response.status_code}"] += 1
                return
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(response.content)
            counts["fetched"] += 1
        for start in range(0, len(cards), 200):
            await asyncio.gather(*(one(card) for card in cards[start:start + 200]))
            log.info("fetch progress %s/%s %s", min(start + 200, len(cards)), len(cards), dict(counts))
    return counts


def build(cards: Sequence[Card], out: Path, *, augment_count: int, engine=None,
          discard_pictures: bool = False) -> dict[str, Any]:
    """Find, cut and vary each fetched picture's number; write PaddleOCR label files and the report.

    discard_pictures: delete each full picture once its crop and variants are written (or its number
    was not found), so only the small crops stay on a small disk; a re-run reuses the crops."""
    from PIL import Image  # noqa: PLC0415
    if engine is None:
        from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
        # Longest side 960 px: the default enlarges a thin band to a 736 px shortest side (about 30x slower).
        engine = RapidOCR(det_limit_side_len=960, det_limit_type="max")
    import numpy as np  # noqa: PLC0415
    rng = random.Random(SEED)
    per_game: dict[str, Counter] = defaultdict(Counter)
    labels = {"train": [], "val": []}
    for index, card in enumerate(cards, 1):
        game = per_game[card.system]
        game["cards"] += 1
        source = picture_path(out, card)
        crop_file = crop_path(out, card)
        if no_number_path(out, card).exists():
            game["number_not_found"] += 1
            continue
        if not source.exists() and not crop_file.exists():
            game["not_fetched"] += 1
            continue
        check_disk(out)
        try:
            if crop_file.exists():
                crop = Image.open(crop_file).convert("RGB")
            else:
                with Image.open(source) as picture:
                    picture = picture.convert("RGB")
                    band = picture.crop((0, round(picture.height * BAND[0]), picture.width, picture.height))
                    result, _ = engine(np.asarray(band), use_cls=False)
                    found = best_box(result, card.number)
                    if found is None:
                        game["number_not_found"] += 1
                        if discard_pictures:
                            no_number_path(out, card).parent.mkdir(parents=True, exist_ok=True)
                            no_number_path(out, card).touch()
                            source.unlink(missing_ok=True)
                        continue
                    crop = crop_number(band, found[0], found[2])
                crop_file.parent.mkdir(parents=True, exist_ok=True)
                crop.save(crop_file)
        except Exception as exc:  # noqa: BLE001 - one bad picture never stops the build
            game[f"error:{type(exc).__name__}"] += 1
            continue
        game["found"] += 1
        split = "val" if is_val(card.number) else "train"
        folder = out / "train" / card.system
        folder.mkdir(parents=True, exist_ok=True)
        variants = [crop] + augment(crop, random.Random(rng.randrange(1 << 30)), augment_count)
        for k, image in enumerate(variants):
            path = folder / f"{card.key}_{k:02d}.jpg"
            if not path.exists():
                image.save(path, "JPEG", quality=92)
            labels[split].append(f"{path.relative_to(out).as_posix()}\t{label_key(card.number)}")
        game["images"] += len(variants)
        if discard_pictures:
            source.unlink(missing_ok=True)
        if index % 500 == 0:
            log.info("build progress %s/%s", index, len(cards))
    for split, lines in labels.items():
        (out / f"rec_gt_{split}.txt").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    report = {"mode": "STRIP_TRAINING_SET", "seed": SEED, "band": BAND, "augmentations": augment_count,
              "train_images": len(labels["train"]), "val_images": len(labels["val"]),
              "games": {game: dict(counts) for game, counts in sorted(per_game.items())},
              "limits": "Internal training only. Pictures never republished. Labels from the card library only."}
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--games", default="", help="comma-separated system codes (default: all)")
    parser.add_argument("--limit", type=int, default=0, help="at most this many cards per game (0 = all)")
    parser.add_argument("--augment", type=int, default=AUGMENTATIONS)
    parser.add_argument("--fetch-only", action="store_true")
    parser.add_argument("--skip-fetch", action="store_true")
    parser.add_argument("--chunk", type=int, default=0,
                        help="fetch and cut this many cards at a time (0 = all at once)")
    parser.add_argument("--discard-pictures", action="store_true",
                        help="delete each full picture once its crop is written (small disks)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    drive = Path(os.path.splitdrive(str(args.out.resolve()))[0] + os.sep)
    if not drive.exists():
        raise SystemExit(f"The output drive {drive} is not there (is the external drive plugged in?)")
    args.out.mkdir(parents=True, exist_ok=True)
    cards = read_manifest(args.manifest.read_text(encoding="utf-8").splitlines())
    if args.games:
        wanted = {g.strip() for g in args.games.split(",") if g.strip()}
        cards = [c for c in cards if c.system in wanted]
    if args.limit:
        rng, grouped = random.Random(SEED), defaultdict(list)
        for card in cards:
            grouped[card.system].append(card)
        cards = [c for group in grouped.values() for c in rng.sample(group, min(args.limit, len(group)))]
    began = time.perf_counter()
    fetched: Counter = Counter()
    report: dict[str, Any] = {}
    try:
        step = args.chunk if args.chunk > 0 else max(1, len(cards))
        for start in range(0, len(cards), step):
            part = cards[start:start + step]
            if not args.skip_fetch:
                fetched.update(asyncio.run(fetch_all(part, args.out)))
            if not args.fetch_only and args.chunk > 0:
                build(part, args.out, augment_count=args.augment, discard_pictures=args.discard_pictures)
            # One line per chunk: the training job's heartbeat shows each shard's latest line.
            log.info("cards %s/%s done in %ss fetched=%s errors=%s", min(start + step, len(cards)), len(cards),
                     round(time.perf_counter() - began), fetched.get("fetched", 0) + fetched.get("already_fetched", 0),
                     sum(v for k, v in fetched.items() if k.startswith("fetch_")))
        if not args.fetch_only:
            # One last pass over every card writes the label files and the report from the crops.
            report.update(build(cards, args.out, augment_count=args.augment, discard_pictures=args.discard_pictures))
    except LowDisk as exc:
        report["stopped"] = f"LOW_DISK: {exc}"
        log.error("STRIP_SET_LOW_DISK %s", exc)
    report["fetch"] = dict(fetched)
    report["wall_clock_s"] = round(time.perf_counter() - began, 1)
    print(json.dumps(report, indent=2))
    return 3 if "stopped" in report else 0


if __name__ == "__main__":
    sys.exit(main())
