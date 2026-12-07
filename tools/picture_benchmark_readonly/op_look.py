"""The One Piece look (7 Dec 2026, Fable's spec; read-only toward the database, writes one private zip).

OP_DETECTION: 38 One Piece scans never showed their number under any RapidOCR setting, with strips as
large as the hits. Fable's spec: take up to MAX_EACH One Piece MISSES and MAX_EACH HITS from current-size
photos only (5-7 Dec, long edge >= CURRENT_MIN_LONG), and for each record:

1. where the printed number is against today's cut: inside, clipped, outside right, below, above,
   outside left, or not found anywhere in the photo's bottom part (found by reading that part with a
   generous RapidOCR and keeping the line that carries the true number's text);
2. how straight the card is: the card's four corners (OpenCV contour), the bottom edge's angle, the
   perspective (opposite sides' length difference), the share of today's strip that is not card
   (background, sleeve, top-loader edge), and the number's TEXT height in photo pixels;
3. the card kind (from the answer), how the number is printed (light on dark or dark on light, on a
   busy background), and glare across it (share of near-white pixels).

Then three routes, each giving number seen / right / wrong:
(a) today's cut (strip + lower, production's rule);
(b) corner-rectified: the card warped flat from its four corners, the number box cut at One Piece's
    print place (OP_BOX, card fractions, bottom right) and read by today's reader;
(c) picture-aligned: the scan's first suggestion's reference picture, ORB matches mapping the photo onto
    it, the number box read at the reference's own number position; accepted ONLY if the number read
    equals that suggestion's number (two independent signals).
The reference's number position is measured too (card fractions), to set OP_BOX from data.

Pictures (each photo with today's boxes, the found card and the found number drawn; the rectified card
with route (b)'s box; route (c)'s crop) go into ONE zip in the private store (exports); the run prints
its key and every figure.
"""
from __future__ import annotations

import io
import json
import os
import re
import statistics
import tempfile
import time
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

MAX_EACH = 12
CURRENT_MIN_LONG = 2300
OP_BOX = (0.50, 0.885, 1.0, 1.0)          # x0, y0, x1, y1 as card fractions: generous, bottom right
RECT_SIZE = (1260, 1760)                  # a flat card, 63 x 88
READ_UPSCALE = 2.5
LOCATE_FROM = 0.60                        # the number is looked for in the photo's lower part only
MIN_INLIERS = 15
REFERENCE_LONG_EDGE = 2000                # reference pictures are enlarged to this before reading
THUMB = 900


def text_key(text: str) -> str:
    """Upper case, every O as 0, zero padding dropped from each digit run, then no spaces, hyphens or
    slashes. 7 Dec 2026: the catalogue keeps some numbers unpadded ("005/71") while the card prints
    "005/071"; without dropping the padding first, 10 of 14 Pokemon "misses" were read numbers."""
    text = str(text or "").upper().replace("O", "0")
    text = re.sub(r"\d+", lambda found: str(int(found.group(0))), text)
    return re.sub(r"[\s\-/|]+", "", text)


def number_seen(lines: Sequence[str], truth: str) -> bool:
    want = text_key(truth)
    return bool(want) and want in text_key("".join(lines))


def kind_of(truth: Mapping[str, Any]) -> str:
    ids = [str(p) for p in (truth.get("truth_provider_ids") or [])]
    name, number = str(truth.get("truth_name") or ""), str(truth.get("truth_number") or "").upper()
    if re.search(r"\bDON\b", name, re.I):
        return "DON"
    if number.startswith("P-") or re.search(r"promo|event pack|tournament|championship", name, re.I):
        return "PROMO"
    if any(re.search(r"_p\d+$", p, re.I) for p in ids) or re.search(r"parallel|alternate art|alt art", name, re.I):
        return "PARALLEL"
    if re.search(r"\bSP\b|special", name, re.I):
        return "SP"
    if any(re.search(r"_r\d+$", p, re.I) for p in ids) or re.search(r"reprint", name, re.I):
        return "REPRINT"
    if number.endswith("-001"):
        return "LEADER?"
    return "BASE?"


# --- geometry ---------------------------------------------------------------------------------------

def order_corners(points):
    """Top-left, top-right, bottom-right, bottom-left."""
    import numpy as np  # noqa: PLC0415
    pts = np.asarray(points, dtype="float32").reshape(4, 2)
    total, diff = pts.sum(axis=1), np.diff(pts, axis=1).ravel()
    return np.array([pts[total.argmin()], pts[diff.argmin()], pts[total.argmax()], pts[diff.argmax()]], dtype="float32")


def find_card(rgb):
    """The card's four corners in photo pixels (the largest four-sided outline over a quarter of the
    photo), or None."""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    h, w = rgb.shape[:2]
    scale = min(1.0, 1000.0 / max(h, w))
    small = cv2.resize(rgb, (round(w * scale), round(h * scale))) if scale < 1 else rgb
    grey = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_RGB2GRAY), (5, 5), 0)
    edges = cv2.dilate(cv2.Canny(grey, 40, 120), np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    area = small.shape[0] * small.shape[1]
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:5]:
        if cv2.contourArea(contour) < 0.25 * area:
            break
        approx = cv2.approxPolyDP(contour, 0.02 * cv2.arcLength(contour, True), True)
        quad = approx.reshape(-1, 2) if len(approx) == 4 else cv2.boxPoints(cv2.minAreaRect(contour))
        return order_corners(np.asarray(quad, dtype="float32") / scale)
    return None


def geometry(quad) -> dict[str, float]:
    import numpy as np  # noqa: PLC0415
    tl, tr, br, bl = quad
    bottom = br - bl
    length = lambda v: float(np.hypot(*v))  # noqa: E731
    top_len, bottom_len, left_len, right_len = length(tr - tl), length(bottom), length(bl - tl), length(br - tr)
    return {"bottom_angle_deg": round(float(np.degrees(np.arctan2(bottom[1], bottom[0]))), 2),
            "perspective": round(max(abs(top_len - bottom_len) / max(top_len, bottom_len, 1),
                                     abs(left_len - right_len) / max(left_len, right_len, 1)), 3)}


def sharpness(rgb, box: Sequence[float] | None = None) -> float | None:
    """Variance of the Laplacian (focus): over the box when given, else the whole picture, at a fixed
    1000 px long edge so photos of different sizes compare."""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    if box is not None:
        x0, y0, x1, y1 = (max(0, int(v)) for v in box)
        rgb = rgb[y0:y1, x0:x1]
    if rgb.size == 0:
        return None
    h, w = rgb.shape[:2]
    scale = 1000.0 / max(h, w)
    grey = cv2.cvtColor(cv2.resize(rgb, (max(1, round(w * scale)), max(1, round(h * scale)))), cv2.COLOR_RGB2GRAY)
    return round(float(cv2.Laplacian(grey, cv2.CV_64F).var()), 1)


def fill(quad, size: tuple[int, int]) -> dict[str, float]:
    """The found card's width and height as shares of the photo."""
    import numpy as np  # noqa: PLC0415
    xs, ys = quad[:, 0], quad[:, 1]
    return {"card_width_share": round(float(np.ptp(xs)) / size[0], 3),
            "card_height_share": round(float(np.ptp(ys)) / size[1], 3)}


def outside_share(box: Sequence[int], quad, size: tuple[int, int]) -> float:
    """Share of a box (x0, y0, x1, y1) that is not card."""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    mask = np.zeros((size[1], size[0]), np.uint8)
    cv2.fillPoly(mask, [np.round(quad).astype(np.int32)], 1)
    x0, y0, x1, y1 = (max(0, int(v)) for v in box)
    region = mask[y0:y1, x0:x1]
    return round(1.0 - float(region.mean()), 3) if region.size else 1.0


def rectify(rgb, quad):
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    w, h = RECT_SIZE
    target = np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]], dtype="float32")
    return cv2.warpPerspective(rgb, cv2.getPerspectiveTransform(quad, target), (w, h))


def fraction_box(fractions: Sequence[float], size: tuple[int, int]) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = fractions
    return round(x0 * size[0]), round(y0 * size[1]), round(x1 * size[0]), round(y1 * size[1])


def where(number: Sequence[float], cut: Sequence[float]) -> str:
    """The number's box against the cut: inside, clipped, or which side it lies out."""
    nx0, ny0, nx1, ny1 = number
    cx0, cy0, cx1, cy1 = cut
    if nx0 >= cx0 and nx1 <= cx1 and ny0 >= cy0 and ny1 <= cy1:
        return "inside"
    if nx1 <= cx0:
        return "outside_left"
    if nx0 >= cx1:
        return "outside_right"
    if ny0 >= cy1:
        return "below"
    if ny1 <= cy0:
        return "above"
    return "clipped"


def print_style(rgb, box: Sequence[int]) -> dict[str, Any]:
    """Light on dark or dark on light (Otsu: the smaller class is the text), a busy background, glare."""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    x0, y0, x1, y1 = (max(0, int(v)) for v in box)
    crop = rgb[y0:y1, x0:x1]
    if crop.size == 0:
        return {"style": None, "busy": None, "glare_share": None}
    grey = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    threshold, mask = cv2.threshold(grey, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    light = mask > 0
    text_is_light = light.mean() < 0.5
    background = grey[~light] if text_is_light else grey[light]
    return {"style": "light_on_dark" if text_is_light else "dark_on_light",
            "busy": bool(background.size and float(background.std()) > 40.0),
            "glare_share": round(float((grey > 245).mean()), 3)}


# --- reading ----------------------------------------------------------------------------------------

def read(service: Any, rgb) -> list[str]:
    from PIL import Image  # noqa: PLC0415
    picture = Image.fromarray(rgb)
    picture = picture.resize((round(picture.width * READ_UPSCALE), round(picture.height * READ_UPSCALE)), Image.LANCZOS)
    lines, _, _ = service.read_image_scored(picture)
    return lines


def locate(engine: Any, rgb, text: str, start: float = LOCATE_FROM) -> tuple[list[float] | None, float | None]:
    """The box (x0, y0, x1, y1, photo px) and height of the line carrying ``text``, read in the lower part."""
    import numpy as np  # noqa: PLC0415
    h = rgb.shape[0]
    top = int(h * start)
    result, _ = engine(np.ascontiguousarray(rgb[top:]))
    want = text_key(text)
    for line in result or []:
        if want and want in text_key(str(line[1])):
            xs, ys = [float(p[0]) for p in line[0]], [float(p[1]) + top for p in line[0]]
            return [min(xs), min(ys), max(xs), max(ys)], round(max(ys) - min(ys), 1)
    return None, None


def orb_homography(photo_grey, reference_grey):
    """Photo -> reference homography from ORB matches (RANSAC), and its inliers."""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    orb = cv2.ORB_create(3000)
    kp_p, des_p = orb.detectAndCompute(photo_grey, None)
    kp_r, des_r = orb.detectAndCompute(reference_grey, None)
    if des_p is None or des_r is None or len(kp_p) < 8 or len(kp_r) < 8:
        return None, 0
    pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(des_p, des_r, k=2)
    good = [p[0] for p in pairs if len(p) == 2 and p[0].distance < 0.75 * p[1].distance]
    if len(good) < 8:
        return None, 0
    src = np.float32([kp_p[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst = np.float32([kp_r[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    matrix, mask = cv2.findHomography(src, dst, cv2.RANSAC, 5.0)
    return (matrix, int(mask.sum())) if matrix is not None and mask is not None else (None, 0)


def jpeg(rgb, long_edge: int = THUMB, drawn: Mapping[str, Any] | None = None) -> bytes:
    from PIL import Image, ImageDraw  # noqa: PLC0415
    picture = Image.fromarray(rgb).convert("RGB")
    if drawn:
        draw = ImageDraw.Draw(picture)
        width = max(2, round(max(picture.size) / 300))
        colours = {"strip": (255, 0, 0), "lower": (0, 160, 255), "number": (255, 0, 255), "route_b": (255, 0, 255)}
        for name, shape in drawn.items():
            if shape is None:
                continue
            if name == "card":
                draw.polygon([tuple(map(float, p)) for p in shape], outline=(0, 255, 0), width=width)
            else:
                draw.rectangle([float(v) for v in shape], outline=colours.get(name, (255, 255, 0)), width=width)
    picture.thumbnail((long_edge, long_edge))
    buffer = io.BytesIO()
    picture.save(buffer, "JPEG", quality=85)
    return buffer.getvalue()


def quantiles(values: Sequence[float]) -> dict[str, float | None]:
    values = sorted(v for v in values if v is not None)
    if not values:
        return {"n": 0, "p50": None, "min": None, "max": None}
    return {"n": len(values), "p50": round(statistics.median(values), 3), "min": values[0], "max": values[-1]}


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for group in ("miss", "hit"):
        chosen = [r for r in rows if r["group"] == group]
        out[group] = {
            "scans": len(chosen),
            "number_location": dict(Counter(r["location"] for r in chosen)),
            "card_found": sum(1 for r in chosen if r.get("card_found")),
            "bottom_angle_deg": quantiles([abs(r["bottom_angle_deg"]) for r in chosen if r.get("bottom_angle_deg") is not None]),
            "perspective": quantiles([r.get("perspective") for r in chosen]),
            "strip_not_card_share": quantiles([r.get("strip_not_card") for r in chosen]),
            "number_text_height_px": quantiles([r.get("text_h") for r in chosen]),
            "card_width_share": quantiles([r.get("card_width_share") for r in chosen]),
            "sharpness_card": quantiles([r.get("sharpness_card") for r in chosen]),
            "sharpness_bottom": quantiles([r.get("sharpness_bottom") for r in chosen]),
            "sharpness_photo": quantiles([r.get("sharpness_photo") for r in chosen]),
            "c_status": dict(Counter(str(r.get("c_status")) for r in chosen)),
            "kinds": dict(Counter(r["kind"] for r in chosen)),
            "print_style": dict(Counter(str(r.get("style")) for r in chosen)),
            "busy_background": sum(1 for r in chosen if r.get("busy")),
            "glare_over_5pct": sum(1 for r in chosen if (r.get("glare_share") or 0) > 0.05),
            "routes": {route: {"seen": sum(1 for r in chosen if r[route]["seen"]),
                               "right": sum(1 for r in chosen if r[route]["right"]),
                               "wrong": sum(1 for r in chosen if r[route]["wrong"])}
                       for route in ("a_today", "b_rectified", "c_picture")}}
    boxes = [r["reference_number_box"] for r in rows if r.get("reference_number_box")]
    out["reference_number_box_fractions"] = {
        side: quantiles([b[i] for b in boxes]) for i, side in enumerate(("x0", "y0", "x1", "y1"))}
    out["op_box_used"] = list(OP_BOX)
    return out


async def run(limit: int = MAX_EACH) -> dict[str, Any]:
    import base64  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415

    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    from app import free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.object_storage import configured_object_storage  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import recall_replay  # noqa: PLC0415
    import version_art_replay  # noqa: PLC0415 - the scan's stored suggestions with their pictures

    assert bench.statements_are_reads([recall_replay.ANSWERS_SQL, version_art_replay.CANDIDATES_SQL,
                                       fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    storage = configured_object_storage()
    if storage is None:
        raise SystemExit("The private object store is not configured.")
    service = recall_replay._reader_service()
    finder = RapidOCR(det_limit_side_len=2000, det_limit_type="max", max_side_len=4000, text_score=0.0,
                      intra_op_num_threads=1, inter_op_num_threads=1)
    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    failures: Counter = Counter()
    rows: list[dict[str, Any]] = []
    files: dict[str, bytes] = {}
    pool = await create_pool(settings, min_size=1, max_size=2, context="op_look", application_name="op-look")
    request_id = f"op-look:{uuid4()}"
    try:
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            own = {str(r["owner_id"]) for r in await connection.fetch(bench.READ_SQL["own_owners"], actor)}
        owners = [UUID(o) for o in sorted(allowed_owner_ids(own, settings))]
        async with user_connection(pool, actor, request_id) as connection:   # the functions audit themselves
            photos = [dict(r) for r in await connection.fetch(bench.READ_SQL["photos"], owners)]
            answers = [dict(r) for r in await connection.fetch(recall_replay.ANSWERS_SQL, owners)]
        latest: dict[str, dict] = {}
        for photo in photos:
            run_id = str(photo.get("run_id") or "")
            if run_id and (run_id not in latest or str(photo.get("kept_at")) > str(latest[run_id].get("kept_at"))):
                latest[run_id] = photo
        truths = {str(r["run_id"]): r for r in answers if recall_replay.answer_allowed(r) and str(r["run_id"]) in latest
                  and "ONE_PIECE" in str(r.get("truth_system") or r.get("truth_game") or "")}
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            prefixes = await fr._prefixes(connection)
            suggestions: dict[str, dict] = {}
            for row in await connection.fetch(version_art_replay.CANDIDATES_SQL, [UUID(k) for k in truths]):
                # Rank order: the first suggestion that has a reference picture.
                if str(row["image_url"] or "").startswith("https://"):
                    suggestions.setdefault(str(row["run_id"]), dict(row))
        counts = Counter()
        for run_id in sorted(truths):
            if counts["miss"] >= limit and counts["hit"] >= limit:
                break
            photo, truth = latest[run_id], truths[run_id]
            want = str(truth.get("truth_number") or "")
            try:
                blob = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
                image = service.decode(base64.b64encode(blob).decode("ascii"))
                if max(image.size) < CURRENT_MIN_LONG:
                    continue                                        # old small photos are left out
                strip_lines, _, _ = service.read_image_scored(service.cut(image, "strip", fr.STRIP_FILL))
                lower_lines, _, _ = service.read_image_scored(service.cut(image, "lower", fr.STRIP_FILL))
                today = [*strip_lines, *[l for l in lower_lines if l not in strip_lines]]
                group = "hit" if number_seen(today, want) else "miss"
                if counts[group] >= limit:
                    continue
                counts[group] += 1
                rgb = np.asarray(image.convert("RGB"))
                left, top, card_w, card_h = service.card_box(image.size, fr.STRIP_FILL)
                strip_box = (left, top + card_h * service.STRIP[0], left + card_w, min(image.size[1], top + card_h * service.STRIP[1]))
                lower_box = (left, top + card_h * service.LOWER_BAND[0], left + card_w,
                             min(image.size[1], top + card_h * service.LOWER_BAND[1]))
                row: dict[str, Any] = {"group": group, "run": run_id[:8], "truth_number": want,
                                       "truth_name": truth.get("truth_name"), "kind": kind_of(truth),
                                       "photo_px": list(image.size)}
                number_box, text_h = locate(finder, rgb, want)
                row.update(location=where(number_box, strip_box) if number_box else "not_found", text_h=text_h,
                           number_box=[round(v) for v in number_box] if number_box else None)
                if number_box:
                    row.update(print_style(rgb, number_box))
                quad = find_card(rgb)
                row["card_found"] = quad is not None
                rectified = None
                row.update(sharpness_photo=sharpness(rgb), sharpness_bottom=sharpness(rgb, lower_box))
                if quad is not None:
                    row.update(geometry(quad), fill(quad, image.size), strip_not_card=outside_share(strip_box, quad, image.size))
                    xs, ys = quad[:, 0], quad[:, 1]
                    row["sharpness_card"] = sharpness(rgb, (xs.min(), ys.min(), xs.max(), ys.max()))
                    rectified = rectify(rgb, quad)
                # (a) today
                async def outcome(lines):
                    reads = fr.restricted_numbers(" | ".join(lines), prefixes)
                    async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                        candidates = await fr._candidates(connection, reads) if reads else {}
                    snapped = fr.snap_number(reads, candidates)[0] if reads and candidates else None
                    right = recall_replay.same_number(snapped, want)
                    return {"seen": number_seen(lines, want), "right": right, "wrong": bool(snapped) and not right,
                            "snapped": snapped}
                row["a_today"] = await outcome(today)
                # (b) corner-rectified
                route_b_box = fraction_box(OP_BOX, RECT_SIZE)
                if rectified is not None:
                    x0, y0, x1, y1 = route_b_box
                    row["b_rectified"] = await outcome(read(service, np.ascontiguousarray(rectified[y0:y1, x0:x1])))
                else:
                    row["b_rectified"] = {"seen": False, "right": False, "wrong": False, "snapped": None, "why": "NO_CORNERS"}
                # (c) picture-aligned on the first suggestion's reference picture
                row["c_picture"] = {"seen": False, "right": False, "wrong": False, "snapped": None}
                suggestion = suggestions.get(run_id) or {}
                url = str(suggestion.get("image_url") or "")
                crop_c = None
                row["c_status"] = "NO_PICTURE"
                if url.startswith("https://"):
                    pictures = await bench._fetch_pictures([url])
                    row["c_status"] = "FETCH_FAILED"
                    if url in pictures:
                        from PIL import Image  # noqa: PLC0415
                        with Image.open(io.BytesIO(pictures[url])) as raw:
                            picture = raw.convert("RGB")
                        # Library pictures are small (~600 px wide): enlarged so their printed number is read.
                        if max(picture.size) < REFERENCE_LONG_EDGE:
                            factor = REFERENCE_LONG_EDGE / max(picture.size)
                            picture = picture.resize((round(picture.width * factor), round(picture.height * factor)), Image.LANCZOS)
                        reference = np.asarray(picture)
                        ref_box, _ = locate(finder, reference, str(suggestion.get("number") or ""), start=0.0)
                        row["c_status"] = "NO_NUMBER_ON_REFERENCE"
                        if ref_box:
                            row["c_status"] = "FEW_INLIERS"
                            rh, rw = reference.shape[:2]
                            row["reference_number_box"] = [round(ref_box[0] / rw, 3), round(ref_box[1] / rh, 3),
                                                           round(ref_box[2] / rw, 3), round(ref_box[3] / rh, 3)]
                            matrix, inliers = orb_homography(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY),
                                                             cv2.cvtColor(reference, cv2.COLOR_RGB2GRAY))
                            row["c_inliers"] = inliers
                            if matrix is not None and inliers >= MIN_INLIERS:
                                row["c_status"] = "READ"
                                warped = cv2.warpPerspective(rgb, matrix, (rw, rh))
                                pad_x, pad_y = (ref_box[2] - ref_box[0]) * 0.3, (ref_box[3] - ref_box[1]) * 0.6
                                x0, y0 = max(0, int(ref_box[0] - pad_x)), max(0, int(ref_box[1] - pad_y))
                                x1, y1 = min(rw, int(ref_box[2] + pad_x)), min(rh, int(ref_box[3] + pad_y))
                                crop_c = np.ascontiguousarray(warped[y0:y1, x0:x1])
                                lines = read(service, crop_c)
                                agrees = number_seen(lines, str(suggestion.get("number") or ""))
                                right = agrees and recall_replay.same_number(suggestion.get("number"), want)
                                row["c_picture"] = {"seen": number_seen(lines, want), "right": right,
                                                    "wrong": agrees and not right,
                                                    "snapped": suggestion.get("number") if agrees else None}
                tag = f"{group}_{counts[group]:02d}"
                files[f"{tag}_photo.jpg"] = jpeg(rgb, drawn={"strip": strip_box, "lower": lower_box,
                                                             "card": quad, "number": number_box})
                if rectified is not None:
                    files[f"{tag}_rectified.jpg"] = jpeg(rectified, drawn={"route_b": route_b_box})
                if crop_c is not None and crop_c.size:
                    files[f"{tag}_picture_aligned.jpg"] = jpeg(crop_c, long_edge=1200)
                row["tag"] = tag
                rows.append(row)
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
            except Exception as exc:  # noqa: BLE001 - measurement never stops
                failures[f"ERROR_{type(exc).__name__}"] += 1
    finally:
        await pool.close()
    result = {"mode": "OP_LOOK", "scans": len(rows), "failures": dict(failures), "result": summary(rows),
              "rows": rows, "seconds": round(time.perf_counter() - began, 1), "ok": bool(rows)}
    if files:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("report.json", json.dumps(result, indent=2, default=str, ensure_ascii=False))
            for name, data in files.items():
                archive.writestr(name, data)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "op-look.zip"
            path.write_bytes(buffer.getvalue())
            result["zip"] = storage.put_verified_file(path, category="exports", content_type="application/zip")
    return result
