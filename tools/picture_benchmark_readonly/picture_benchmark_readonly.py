"""READ-ONLY one-off benchmark: can the picture alone name the card? (Plan 25, 4 Dec 2026)

This is NOT a production worker. It never writes card, stock, price or listing
data, and it has no option that does. It runs as a separate, stopped-between-
runs Railway job built from ``Dockerfile.picture-benchmark``; the live API
image and its memory are untouched (lead's decision, 4 Dec).

What it measures, on the kept scan photos whose card is known (the seller's
label-policy answer, else a confident AI number), by class (ordinary,
holo/foil, alternate art/parallel):

1. a small open embedding model (DINOv2 ViT-S/14, ONNX, onnxruntime on CPU):
   rank of the true card number in a fixed gallery;
2. ORB keypoints + RANSAC homography (OpenCV) re-ranking the embedding's top
   ten card numbers;
3. a diagnostic for five photos: the homography that maps the reference onto
   the photo, as shift, fill, rotation and keystone, to show the true size of
   real-capture misalignment.

The whole-card gradient hash was measured by #1311 (2 of 31) and is not
repeated here; its nearest wrong cards are put into the gallery as hard
negatives.

Gallery: every printing (all languages, all parallels) of each photo's true
card number, the hash index's ten nearest wrong card numbers per photo, and a
fixed random sample of the same games' reference pictures (seeded). Ranks are
against that gallery, not all 59k pictures, and the report says so.

Data access: kept photos only through ``tcg.benchmark_kept_photos`` (platform
admin + the TCG_BENCHMARK_PHOTO_OWNER_IDS allow-list; the function records its
own audit event); everything else in read-only snapshots. Reference pictures
are read from their public image URLs, as the picture indexer does. Output is
aggregate JSON on stdout. No photo key, run id or image URL is logged.

Usage:
    python picture_benchmark_readonly.py --self-test       # no database: checks the libraries work
    python picture_benchmark_readonly.py [--random-gallery 1500] [--limit 200]
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import math
import os
import random
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from uuid import UUID, uuid4

import numpy as np

log = logging.getLogger("picture_benchmark_readonly")

MODEL_PATH = Path(os.environ.get("TCG_PICTURE_BENCHMARK_MODEL", "/opt/models/dinov2-small.onnx"))
MODEL_SHA256 = "f22797eabf810a75e41de68d378541ebea372122b25c4ce3ef25ff618250c20a"
EMBED_SIZE = 224
IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], np.float32)
IMAGENET_STD = np.array([0.229, 0.224, 0.225], np.float32)
ORB_FEATURES = 1500
ORB_LONG_EDGE = 800
ORB_RATIO = 0.8
ORB_MIN_INLIERS = 12          # fewer inliers than this is "no match"
PRINTING_SURE_INLIERS = 25    # the printing inferred from ORB within the known number
SHORTLIST_GROUPS = 10
MAX_ORB_REFERENCES = 80
HARD_NEGATIVE_GROUPS = 10
DIAGNOSTIC_PHOTOS = 5
RANDOM_SEED = 20261204
FETCH_TIMEOUT = 15.0
FETCH_CONCURRENCY = 4
USER_AGENT = "DropRate-picture-benchmark/1 (read-only)"
CLASSES = ("ordinary", "holo_foil", "alt_art_parallel")

# Rarities printed with foil or holo treatment (One Piece and Pokemon spellings in tcg.reference_cards).
FOIL_RARITIES = {"superrare", "secretrare", "leader", "special", "sr", "sec", "l", "sp card", "spカード",
                 "treasurerare", "tr"}
FOIL_WORDS = ("holo", "ultra", "secret", "illustration", "hyper", "double rare", "shiny", "radiant", "amazing",
              "ace spec", "prism", "rainbow", "gold")

# Every statement this job sends is a read, except the allow-listed photo function (which audits itself).
READ_SQL = {
    "own_owners": "select m.owner_id from tcg.owner_memberships m where m.user_id=$1 and m.active",
    "photos": "select * from tcg.benchmark_kept_photos($1::uuid[])",
    "references": ("select system_code, provider, language, provider_id, card_number, name, rarity, finish, "
                   "image_url from tcg.reference_cards where image_url like 'https://%' "
                   "and system_code = any($1::text[])"),
}


def statements_are_reads(statements: Iterable[str]) -> bool:
    """True when every statement is a plain select (the job's own guard, also tested)."""
    banned = ("insert", "update", "delete", "merge", "truncate", "alter", "drop", "create", "grant", "copy")
    for sql in statements:
        words = sql.strip().lower().replace("(", " ").split()
        if not words or words[0] != "select" or any(word in banned for word in words):
            return False
    return True


# --- Pure parts (numpy only; tested in the normal test suite) ---

def is_parallel(row: Mapping[str, Any]) -> bool:
    """A parallel or alternate-art printing: One Piece '_p' ids, or the rarity/name says so."""
    provider_id = str(row.get("provider_id") or "").lower()
    words = " ".join(str(row.get(k) or "") for k in ("rarity", "finish", "name")).lower()
    return "_p" in provider_id or "parallel" in words or "alternate art" in words or "alt art" in words


def is_foil(row: Mapping[str, Any]) -> bool:
    rarity = str(row.get("rarity") or "").strip().lower()
    finish = str(row.get("finish") or "").strip().lower()
    return rarity in FOIL_RARITIES or any(word in rarity or word in finish for word in FOIL_WORDS)


def photo_class(base_rows: Sequence[Mapping[str, Any]], inferred: Mapping[str, Any] | None) -> str:
    """Class of a photo: the printing ORB found within the known number when sure, else the base printing."""
    if inferred is not None:
        if is_parallel(inferred):
            return "alt_art_parallel"
        return "holo_foil" if is_foil(inferred) else "ordinary"
    base = [r for r in base_rows if not is_parallel(r)] or list(base_rows)
    return "holo_foil" if any(is_foil(r) for r in base) else "ordinary"


def group_rank(scores: Mapping[int, float], true_group: int) -> int | None:
    """1-based rank of the true group by descending score (ties count against it); None if absent."""
    if true_group not in scores:
        return None
    mine = scores[true_group]
    return 1 + sum(1 for group, score in scores.items() if group != true_group and score >= mine)


def homography_geometry(h: np.ndarray, ref_size: tuple[int, int], photo_size: tuple[int, int]) -> dict[str, float]:
    """Where the reference card lands in the photo, as plain numbers.

    shift_x/shift_y: card centre's offset from the photo centre, as a share of the photo's width/height;
    fill_w/fill_h: card width/height as a share of the photo's; rotation_deg: tilt of the card's top edge;
    keystone_tb: top edge / bottom edge length; keystone_lr: left edge / right edge length (1.0 = square).
    """
    rw, rh = ref_size
    pw, ph = photo_size
    corners = np.array([[0, 0, 1], [rw, 0, 1], [rw, rh, 1], [0, rh, 1]], np.float64).T
    mapped = np.asarray(h, np.float64) @ corners
    pts = (mapped[:2] / mapped[2]).T            # TL, TR, BR, BL
    tl, tr, br, bl = pts
    centre = pts.mean(axis=0)
    top, bottom = np.linalg.norm(tr - tl), np.linalg.norm(br - bl)
    left, right = np.linalg.norm(bl - tl), np.linalg.norm(br - tr)
    return {
        "shift_x": round(float(centre[0] / pw - 0.5), 4), "shift_y": round(float(centre[1] / ph - 0.5), 4),
        "fill_w": round(float((top + bottom) / 2 / pw), 4), "fill_h": round(float((left + right) / 2 / ph), 4),
        "rotation_deg": round(math.degrees(math.atan2(float(tr[1] - tl[1]), float(tr[0] - tl[0]))), 2),
        "keystone_tb": round(float(top / bottom), 4) if bottom else None,
        "keystone_lr": round(float(left / right), 4) if right else None,
    }


def summarise(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Right-first and top-3 per method, overall and per class."""
    def block(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {"photos": len(rows)}
        for method in ("embedding", "orb_rerank"):
            ranks = [r[method + "_rank"] for r in rows]
            out[method] = {"right_first": sum(1 for k in ranks if k == 1),
                           "top_three": sum(1 for k in ranks if k is not None and k <= 3),
                           "share_right_first": round(sum(1 for k in ranks if k == 1) / len(rows), 3) if rows else None}
        times = [r["embed_ms"] for r in rows if r.get("embed_ms") is not None]
        orb = [r["orb_ms"] for r in rows if r.get("orb_ms") is not None]
        out["embed_ms_p50"] = statistics.median(times) if times else None
        out["orb_ms_p50"] = statistics.median(orb) if orb else None
        return out

    by_class = {name: block([r for r in results if r["class"] == name]) for name in CLASSES}
    return {"total": block(results), "by_class": by_class,
            "class_from_orb_printing": sum(1 for r in results if r.get("class_source") == "ORB_PRINTING")}


def gallery_rows(references: Sequence[Mapping[str, Any]], true_groups: set[int], hard_groups: set[int],
                 random_count: int, group_of_row) -> list[Mapping[str, Any]]:
    """True printings, hash-nearest wrong cards, then a seeded random sample; each picture once."""
    chosen: dict[str, Mapping[str, Any]] = {}
    others = []
    for row in references:
        group = group_of_row(row)
        if group in true_groups or group in hard_groups:
            chosen.setdefault(str(row["image_url"]), row)
        else:
            others.append(row)
    rng = random.Random(RANDOM_SEED)
    others.sort(key=lambda r: (str(r["system_code"]), str(r["provider"]), str(r["language"]), str(r["provider_id"])))
    for row in rng.sample(others, min(random_count, len(others))):
        chosen.setdefault(str(row["image_url"]), row)
    return list(chosen.values())


# --- Heavy parts (OpenCV and onnxruntime, imported only here) ---

def _cv2():
    import cv2  # noqa: PLC0415 - only the benchmark image has OpenCV
    return cv2


class Embedder:
    def __init__(self, path: Path = MODEL_PATH):
        import hashlib  # noqa: PLC0415
        import onnxruntime as ort  # noqa: PLC0415 - only the benchmark image has onnxruntime
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != MODEL_SHA256:
            raise RuntimeError("The embedding model file is not the pinned one.")
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, (os.cpu_count() or 2) - 1)
        self.session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
        self.input = self.session.get_inputs()[0].name

    def embed(self, image) -> np.ndarray:
        rgb = image.convert("RGB").resize((EMBED_SIZE, EMBED_SIZE))
        array = (np.asarray(rgb, np.float32) / 255.0 - IMAGENET_MEAN) / IMAGENET_STD
        tensor = array.transpose(2, 0, 1)[None].astype(np.float32)
        out = self.session.run(None, {self.input: tensor})[0]
        vector = out[0, 0] if out.ndim == 3 else out[0]      # CLS token of last_hidden_state
        vector = vector.astype(np.float32)
        return vector / (np.linalg.norm(vector) or 1.0)


def orb_prepare(image) -> tuple[Any, Any, tuple[int, int]]:
    cv2 = _cv2()
    grey = np.asarray(image.convert("L"))
    scale = ORB_LONG_EDGE / max(grey.shape)
    if scale < 1:
        grey = cv2.resize(grey, (round(grey.shape[1] * scale), round(grey.shape[0] * scale)),
                          interpolation=cv2.INTER_AREA)
    keypoints, descriptors = cv2.ORB_create(ORB_FEATURES).detectAndCompute(grey, None)
    return keypoints, descriptors, (grey.shape[1], grey.shape[0])


def orb_match(reference, photo) -> tuple[int, np.ndarray | None]:
    """Inliers of the RANSAC homography mapping reference onto photo (0 when none), and the homography."""
    cv2 = _cv2()
    ref_kp, ref_desc, _ = reference
    photo_kp, photo_desc, _ = photo
    if ref_desc is None or photo_desc is None or len(ref_kp) < 8 or len(photo_kp) < 8:
        return 0, None
    pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(ref_desc, photo_desc, k=2)
    good = [p[0] for p in pairs if len(p) == 2 and p[0].distance < ORB_RATIO * p[1].distance]
    if len(good) < 8:
        return 0, None
    src = np.float32([ref_kp[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst = np.float32([photo_kp[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    h, mask = cv2.findHomography(src, dst, cv2.RANSAC, 5.0)
    if h is None or mask is None:
        return 0, None
    return int(mask.sum()), h


def self_test() -> dict[str, Any]:
    """No database: the pinned model loads and embeds; ORB recovers a known shift, tilt and keystone."""
    from PIL import Image, ImageDraw  # noqa: PLC0415
    cv2 = _cv2()
    rng = np.random.default_rng(7)
    card = Image.fromarray(rng.integers(0, 255, (88 * 6, 63 * 6, 3), dtype=np.uint8)).convert("RGB")
    draw = ImageDraw.Draw(card)
    for _ in range(40):
        x, y = rng.integers(0, 330), rng.integers(0, 480)
        draw.rectangle([x, y, x + rng.integers(10, 60), y + rng.integers(10, 60)], fill=tuple(rng.integers(0, 255, 3).tolist()))
    w, h = card.size
    photo_size = (int(w * 1.15), int(h * 1.15))
    target = np.float32([[40, 30], [w + 30, 50], [w + 20, h + 40], [30, h + 25]])
    matrix = cv2.getPerspectiveTransform(np.float32([[0, 0], [w, 0], [w, h], [0, h]]), target)
    warped = Image.fromarray(cv2.warpPerspective(np.asarray(card), matrix, photo_size))
    inliers, found = orb_match(orb_prepare(card), orb_prepare(warped))
    geometry = homography_geometry(found, (w, h), photo_size) if found is not None else None
    expected = homography_geometry(matrix, (w, h), photo_size)
    embedder = Embedder()
    same = float(embedder.embed(card) @ embedder.embed(warped))
    other = float(embedder.embed(card) @ embedder.embed(Image.fromarray(rng.integers(0, 255, (528, 378, 3), dtype=np.uint8))))
    ok = (inliers >= ORB_MIN_INLIERS and geometry is not None
          and abs(geometry["rotation_deg"] - expected["rotation_deg"]) < 1.5 and same > other)
    return {"mode": "SELF_TEST", "ok": bool(ok), "orb_inliers": inliers, "found": geometry, "expected": expected,
            "embedding_same_card": round(same, 3), "embedding_other": round(other, 3)}


# --- The run (database, storage, outside picture reads) ---

async def _fetch_pictures(urls: Sequence[str]) -> dict[str, bytes]:
    import httpx  # noqa: PLC0415
    out: dict[str, bytes] = {}
    gate = asyncio.Semaphore(FETCH_CONCURRENCY)
    async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, headers={"User-Agent": USER_AGENT},
                                 follow_redirects=True) as client:
        async def one(url: str) -> None:
            async with gate:
                try:
                    response = await client.get(url)
                    if response.status_code == 200 and response.content:
                        out[url] = response.content
                except httpx.HTTPError:
                    pass
        await asyncio.gather(*(one(url) for url in urls))
    return out


async def run(random_gallery: int, limit: int) -> dict[str, Any]:
    from PIL import Image  # noqa: PLC0415
    from app import recognition_quick_index as quick_index  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import (  # noqa: PLC0415
        allowed_owner_ids, known_group, nearest_groups, policy_label)
    from app.settings import get_settings  # noqa: PLC0415

    assert statements_are_reads([READ_SQL["own_owners"], READ_SQL["references"]])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    actor = UUID(actor_text)
    settings = get_settings()
    started = time.perf_counter()
    pool = await create_pool(settings, min_size=1, max_size=2, context="picture_benchmark_readonly",
                             application_name="picture-benchmark-readonly")
    request_id = f"picture-benchmark-readonly:{uuid4()}"
    try:
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            own = {str(r["owner_id"]) for r in await connection.fetch(READ_SQL["own_owners"], actor)}
        owners = sorted(allowed_owner_ids(own, settings))
        async with user_connection(pool, actor, request_id) as connection:   # the function audits itself
            photos = [policy_label(dict(r)) for r in
                      await connection.fetch(READ_SQL["photos"], [UUID(o) for o in owners])]

        known = [(row, known_group(row)) for row in photos]
        known = [(row, group, source) for row, (group, source) in known if group is not None][:limit]
        systems = sorted(({str(row.get("label_system") or "") for row, _, src in known if src == "SELLER_ANSWER"}
                          | _ai_systems(known)) - {""})
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            references = [dict(r) for r in await connection.fetch(READ_SQL["references"], systems)]

        async def fetch_page(after_updated_at, after_id, page_limit):
            async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                return await connection.fetch(quick_index.PAGE_SQL, after_updated_at, after_id,
                                              min(int(page_limit), quick_index.PAGE_ROWS))
        index, why = await quick_index.STORE.get(
            fetch_page, max_rows=getattr(settings, "recognition_quick_index_max_rows", quick_index.DEFAULT_MAX_ROWS),
            wait_seconds=60.0)

        def group_of_row(row: Mapping[str, Any]) -> int:
            return quick_index.card_group(row["system_code"], row["card_number"], "")

        photo_bytes: list[tuple[dict, int, str, bytes]] = []
        failures: dict[str, int] = defaultdict(int)
        hard: set[int] = set()
        for row, group, source in known:
            try:
                data = await read_kept_photo_bytes(row["object_key"], row["sha256"], row["size_bytes"])
            except PhotoUnavailable as exc:
                failures[str(exc)] += 1
                continue
            photo_bytes.append((row, group, source, data))
            stored = row.get("source_fingerprints")
            stored = json.loads(stored) if isinstance(stored, str) else stored
            hashes = tuple(int(str(v), 16) for v in (stored or []) if str(v).strip())
            if index is not None and hashes:
                hard |= {g for g, _ in nearest_groups(index, hashes, limit=HARD_NEGATIVE_GROUPS + 1) if g != group}

        true_groups = {group for _, group, _, _ in photo_bytes}
        gallery = gallery_rows(references, true_groups, hard, random_gallery, group_of_row)
        pictures = await _fetch_pictures([str(r["image_url"]) for r in gallery])
        if len(pictures) < len(gallery):
            failures["REFERENCE_PICTURE_NOT_FETCHED"] += len(gallery) - len(pictures)
        gallery = [r for r in gallery if str(r["image_url"]) in pictures]

        embedder = Embedder()
        Image.MAX_IMAGE_PIXELS = 40_000_000
        vectors, groups, kept_rows = [], [], []
        orb_cache: dict[str, Any] = {}
        for row in gallery:
            try:
                with Image.open(io.BytesIO(pictures[str(row["image_url"])])) as image:
                    image.load()
                    vectors.append(embedder.embed(image))
            except Exception:  # noqa: BLE001 - one bad picture must not stop the run
                failures["REFERENCE_PICTURE_UNREADABLE"] += 1
                continue
            groups.append(group_of_row(row))
            kept_rows.append(row)
        matrix = np.stack(vectors) if vectors else np.zeros((0, 384), np.float32)
        group_array = np.array(groups, dtype=object)
        by_group: dict[int, list[int]] = defaultdict(list)
        for position, group in enumerate(groups):
            by_group[group].append(position)

        def orb_reference(position: int):
            url = str(kept_rows[position]["image_url"])
            if url not in orb_cache:
                with Image.open(io.BytesIO(pictures[url])) as image:
                    image.load()
                    orb_cache[url] = orb_prepare(image)
            return orb_cache[url]

        results, diagnostics = [], []
        for row, group, source, data in photo_bytes:
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                began = time.perf_counter()
                vector = embedder.embed(image)
                embed_ms = round((time.perf_counter() - began) * 1000, 1)
                photo_orb = orb_prepare(image)
                photo_size = photo_orb[2]
            similarity = matrix @ vector if len(matrix) else np.zeros(0)
            embed_scores: dict[int, float] = {}
            for position, score in enumerate(similarity):
                g = group_array[position]
                embed_scores[g] = max(embed_scores.get(g, -1.0), float(score))
            shortlist = sorted(embed_scores, key=embed_scores.get, reverse=True)[:SHORTLIST_GROUPS]
            began = time.perf_counter()
            orb_scores: dict[int, float] = {}
            checked = 0
            for g in shortlist:
                best = 0
                for position in by_group[g]:
                    if checked >= MAX_ORB_REFERENCES:
                        break
                    checked += 1
                    inliers, _ = orb_match(orb_reference(position), photo_orb)
                    best = max(best, inliers if inliers >= ORB_MIN_INLIERS else 0)
                # Ties on ORB fall back to the embedding order (tiny tie-breaker).
                orb_scores[g] = best + embed_scores[g] * 1e-3
            orb_ms = round((time.perf_counter() - began) * 1000, 1)
            # The printing within the known number, from ORB, used for the class and the diagnostic.
            inferred, inferred_inliers, inferred_h, inferred_pos = None, 0, None, None
            for position in by_group.get(group, []):
                inliers, h = orb_match(orb_reference(position), photo_orb)
                if inliers > inferred_inliers:
                    inferred, inferred_inliers, inferred_h, inferred_pos = kept_rows[position], inliers, h, position
            sure = inferred if inferred_inliers >= PRINTING_SURE_INLIERS else None
            base_rows = [kept_rows[p] for p in by_group.get(group, [])]
            results.append({
                "class": photo_class(base_rows, sure), "class_source": "ORB_PRINTING" if sure else "BASE_PRINTING",
                "known_from": source, "true_in_gallery": group in embed_scores,
                "embedding_rank": group_rank(embed_scores, group),
                "orb_rerank_rank": group_rank(orb_scores, group) if group in orb_scores else None,
                "embed_ms": embed_ms, "orb_ms": orb_ms,
            })
            if sure is not None and inferred_h is not None and len(diagnostics) < DIAGNOSTIC_PHOTOS:
                ref_size = orb_reference(inferred_pos)[2]
                diagnostics.append({"photo": len(diagnostics) + 1, "class": results[-1]["class"],
                                    "inliers": inferred_inliers,
                                    **homography_geometry(inferred_h, ref_size, photo_size)})
        return {
            "mode": "PICTURE_BENCHMARK_READ_ONLY", "kept_photos": len(photos), "photos_with_known_card": len(known),
            "photos_read": len(photo_bytes), "gallery_pictures": len(kept_rows),
            "gallery_card_numbers": len(by_group), "gallery_rule": {
                "true_card_numbers": len(true_groups), "hash_nearest_wrong_card_numbers": len(hard),
                "random_sample": random_gallery, "seed": RANDOM_SEED,
                "note": "Ranks are against this gallery, not all 59k pictures; the full library is harder."},
            "picture_index": "ready" if index is not None else why,
            "summary": summarise(results), "homography_diagnostic": diagnostics,
            "failures": dict(failures), "wall_clock_s": round(time.perf_counter() - started, 1),
            "model": {"name": "DINOv2 ViT-S/14 (onnx-community/dinov2-small, fp32)", "sha256": MODEL_SHA256},
            "note": "Read-only. No AI call. Wrote nothing except the photo function's own audit event.",
        }
    finally:
        await pool.close()


def _ai_systems(known: Sequence[tuple[Mapping[str, Any], int, str]]) -> set[str]:
    from app.recognition_games import SYSTEM_BY_GAME  # noqa: PLC0415
    return {SYSTEM_BY_GAME[str(row.get("ai_game"))] for row, _, source in known
            if source == "AI_CONFIDENT" and str(row.get("ai_game")) in SYSTEM_BY_GAME}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="READ-ONLY picture benchmark (embedding + ORB). Writes nothing.")
    parser.add_argument("--self-test", action="store_true", help="check the libraries and model; no database")
    parser.add_argument("--random-gallery", type=int, default=1500, help="random reference pictures in the gallery")
    parser.add_argument("--limit", type=int, default=200, help="most photos with a known card to measure")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s")
    # httpx logs every request URL at INFO (the reference pictures); the job logs no URLs.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.self_test:
        report = self_test()
    else:
        report = asyncio.run(run(max(0, min(args.random_gallery, 20000)), max(1, min(args.limit, 500))))
    print(json.dumps(report, ensure_ascii=False, default=str))
    return 0 if report.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
