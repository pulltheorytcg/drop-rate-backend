"""Internal free OCR reader (Plan 25, architecture decision 5 Dec 2026).

A small private service: it reads text on a card photo with RapidOCR (PP-OCRv4,
ONNX, CPU) and returns the text lines and how long each read took. It knows
nothing about cards, prices or accounts, writes nothing, and keeps nothing.
The API decides what the text means (game pattern, valid numbers, names).

Runs as its own Railway service on private networking only (no public domain).
Every request but the health check needs the shared key in X-OCR-Reader-Key;
with no key configured, every read is refused.

Routes:
    GET  /healthz        engine loaded or not (no key needed, no data)
    POST /v1/read        {"image_b64": ..., "cuts": [{"name": "strip", "fill": 0.86}, {"name": "name"}]}

Usage:
    python tools/ocr_reader/ocr_reader_service.py --self-test     # no network: reads a printed number
    python tools/ocr_reader/ocr_reader_service.py                 # the service, on $PORT (default 8080)
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hmac
import io
import json
import logging
import os
import sys
import time
from typing import Any

import numpy as np
# Module-level on purpose (5 Dec 2026): with postponed annotations FastAPI resolves a route's
# "Request" from these globals. Imported inside build_app it could not, took `request` for a
# required query parameter and answered 422 to every read.
from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

log = logging.getLogger("ocr_reader")

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 30_000_000
STRIP = (0.80, 1.03)        # number band, as shares of the card's height (benchmark run 3)
NAME_BAND = (0.0, 0.20)     # name band at the top of the card
STRIP_UPSCALE = 2.5
# Recall step 3 (6 Dec 2026): the lower part of the card, wider than the strip, for numbers the fixed
# strip misses (DBS Masters bottom left, cards framed a little high or low). Enlarged like the strip.
LOWER_BAND = (0.60, 1.04)
# Overnight part 2, section D (7 Dec 2026): the number strip read three ways and at two sizes, so a read
# can be accepted when two variants agree: as is, contrast-equalised, glare-reduced, and larger.
STRIP_VARIANTS = ("strip_eq", "strip_deglare", "strip_big")
STRIP_BIG_UPSCALE = 4.0
CUT_NAMES = ("strip", "name", "photo", "lower", *STRIP_VARIANTS)
MAX_CUTS = 8
_engine: Any = None


def detector_options() -> dict[str, Any]:
    """How large the text detector looks (6 Dec 2026).

    RapidOCR's default enlarges a picture until its SHORTEST side is 736 px, so a 1200x100 number
    strip was read at about 8800x736 (detection alone took about 3 s per strip on a laptop, and the
    shadow reads took 2-3 s). Limiting the LONGEST side to 960 px makes detection about 30x faster;
    the text itself is still read from the full-size picture. Overridable for the benchmark:
    OCR_DET_LIMIT_SIDE_LEN (pixels) and OCR_DET_LIMIT_TYPE ("max" or "min"; "min" with 736 is the
    old behaviour)."""
    side = os.environ.get("OCR_DET_LIMIT_SIDE_LEN", "960").strip()
    kind = os.environ.get("OCR_DET_LIMIT_TYPE", "max").strip().lower()
    return {"det_limit_side_len": int(side) if side.isdigit() and 320 <= int(side) <= 4096 else 960,
            "det_limit_type": kind if kind in {"max", "min"} else "max"}


def engine():
    """RapidOCR, loaded once (None when it cannot load)."""
    global _engine
    if _engine is None:
        try:
            from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
            _engine = RapidOCR(**detector_options())
        except Exception as exc:  # noqa: BLE001
            log.warning("OCR_ENGINE_UNAVAILABLE type=%s", type(exc).__name__)
            _engine = False
    return _engine or None


def card_box(size: tuple[int, int], fill: float) -> tuple[float, float, float, float]:
    """The card as the scanner's guide crop frames it: centred, ``fill`` of the width, card-shaped."""
    width, height = size
    card_w = width * fill
    card_h = min(height, card_w * 88 / 63)
    left, top = (width - card_w) / 2, (height - card_h) / 2
    return left, top, card_w, card_h


def cut(image, name: str, fill: float):
    """A strip, the name band, or the whole photo, ready for reading."""
    from PIL import Image  # noqa: PLC0415
    if name == "photo":
        return image
    left, top, card_w, card_h = card_box(image.size, fill)
    low, high = {"strip": STRIP, "lower": LOWER_BAND}.get(name, STRIP if name in STRIP_VARIANTS else NAME_BAND)
    band = image.crop((round(left), round(top + card_h * low), round(left + card_w),
                       round(min(image.size[1], top + card_h * high))))
    if name in ("strip", "lower", "strip_eq", "strip_deglare"):
        band = band.resize((round(band.width * STRIP_UPSCALE), round(band.height * STRIP_UPSCALE)), Image.LANCZOS)
    elif name == "strip_big":
        band = band.resize((round(band.width * STRIP_BIG_UPSCALE), round(band.height * STRIP_BIG_UPSCALE)), Image.LANCZOS)
    if name == "strip_eq":
        band = equalised(band)
    elif name == "strip_deglare":
        band = deglared(band)
    return band


def equalised(image):
    """Local contrast evened out (CLAHE on the lightness), for faint or low-contrast print."""
    import cv2  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415
    lab = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2LAB)
    lab[:, :, 0] = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(lab[:, :, 0])
    return Image.fromarray(cv2.cvtColor(lab, cv2.COLOR_LAB2RGB))


def deglared(image):
    """Highlights pulled down (sleeves and foil): bright pixels compressed, the rest kept."""
    from PIL import Image  # noqa: PLC0415
    array = np.asarray(image.convert("RGB")).astype(np.float32)
    bright = array > 200
    array[bright] = 200 + (array[bright] - 200) * 0.25
    return Image.fromarray(np.clip(array * (255.0 / 215.0), 0, 255).astype(np.uint8))


def read_image_scored(image) -> tuple[list[str], list[float], float]:
    """Text lines, the engine's confidence for each line (0-1), and milliseconds for one image."""
    reader = engine()
    if reader is None:
        raise RuntimeError("OCR_ENGINE_UNAVAILABLE")
    began = time.perf_counter()
    result, _ = reader(np.asarray(image.convert("RGB")))
    lines = [str(line[1]) for line in (result or [])]
    scores = []
    for line in result or []:
        try:
            scores.append(round(float(line[2]), 3))
        except (IndexError, TypeError, ValueError):
            scores.append(0.0)
    return lines, scores, round((time.perf_counter() - began) * 1000, 1)


def read_image(image) -> tuple[list[str], float]:
    """Text lines and milliseconds for one image."""
    lines, _scores, ms = read_image_scored(image)
    return lines, ms


def decode(image_b64: str):
    from PIL import Image  # noqa: PLC0415
    try:
        data = base64.b64decode(image_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("BAD_IMAGE") from exc
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("IMAGE_SIZE")
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:  # noqa: BLE001
        raise ValueError("BAD_IMAGE") from exc
    return image.convert("RGB")


def parse_cuts(raw: Any) -> list[tuple[str, float]]:
    cuts = raw if isinstance(raw, list) and raw else [{"name": "strip", "fill": 0.86}]
    out = []
    for item in cuts[:MAX_CUTS]:
        if not isinstance(item, dict) or item.get("name") not in CUT_NAMES:
            raise ValueError("BAD_CUT")
        fill = float(item.get("fill", 0.86))
        if not 0.5 <= fill <= 1.0:
            raise ValueError("BAD_CUT")
        out.append((str(item["name"]), fill))
    return out


MIN_KEY_LENGTH = 32


def key_usable(expected: str | None) -> bool:
    """A configured key that is a real secret: 32+ characters and not an unexpanded template.

    5 Dec 2026: Railway expands ${{secret(...)}} only in templates; in a service variable the
    literal text stays, and that text is public in the PR. Such a key reads nothing."""
    key = str(expected or "")
    return len(key) >= MIN_KEY_LENGTH and "${{" not in key and "}}" not in key


def key_ok(given: str | None, expected: str | None) -> bool:
    """Constant-time key check; no usable configured key means no reads at all."""
    return key_usable(expected) and bool(given) and hmac.compare_digest(str(given), str(expected))


def handle_read(body: dict, given_key: str | None, expected_key: str | None) -> tuple[int, dict]:
    if not key_ok(given_key, expected_key):
        return 401, {"error": "UNAUTHORISED"}
    try:
        image = decode(str(body.get("image_b64") or ""))
        cuts = parse_cuts(body.get("cuts"))
    except (ValueError, TypeError) as exc:
        return 400, {"error": str(exc) if str(exc) in {"BAD_IMAGE", "IMAGE_SIZE", "BAD_CUT"} else "BAD_REQUEST"}
    began = time.perf_counter()
    reads = {}
    try:
        for name, fill in cuts:
            band = cut(image, name, fill)
            lines, scores, ms = read_image_scored(band)
            # 6 Dec 2026: "scores" is added beside "lines" (same order); older callers ignore it.
            # "px": the band's size in the photo before enlarging (recall step 3: strip height per scan).
            scale = (STRIP_BIG_UPSCALE if name == "strip_big"
                     else STRIP_UPSCALE if name in ("strip", "lower", "strip_eq", "strip_deglare") else 1.0)
            reads[f"{name}@{fill}" if name != "photo" else name] = {
                "lines": lines, "scores": scores, "ms": ms,
                "px": [round(band.width / scale), round(band.height / scale)]}
    except RuntimeError as exc:
        return 503, {"error": str(exc)}
    return 200, {"reads": reads, "ms": round((time.perf_counter() - began) * 1000, 1),
                 "engine": "RapidOCR 1.4.4 (PP-OCRv4, ONNX, CPU)", "detector": detector_options()}


def handle_pick(body: dict, given_key: str | None, expected_key: str | None, *, pick_fn=None) -> tuple[int, dict]:
    """Recall step 2 (6 Dec 2026): the photo's card against reference pictures of one card number."""
    if not key_ok(given_key, expected_key):
        return 401, {"error": "UNAUTHORISED"}
    urls = body.get("reference_urls")
    if not isinstance(urls, list) or not urls or not all(isinstance(u, str) for u in urls):
        return 400, {"error": "BAD_REFERENCES"}
    try:
        image = decode(str(body.get("image_b64") or ""))
        fill = float(body.get("fill", 0.86))
        if not 0.5 <= fill <= 1.0:
            raise ValueError("BAD_CUT")
    except (ValueError, TypeError) as exc:
        return 400, {"error": str(exc) if str(exc) in {"BAD_IMAGE", "IMAGE_SIZE", "BAD_CUT"} else "BAD_REQUEST"}
    if pick_fn is None:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import picture_pick  # noqa: PLC0415 - same folder
        if picture_pick.embedder() is None:
            return 503, {"error": "PICTURE_MODEL_UNAVAILABLE"}
        pick_fn = picture_pick.pick
    left, top, card_w, card_h = card_box(image.size, fill)
    card = image.crop((round(left), round(top), round(left + card_w), round(top + card_h)))
    return 200, pick_fn(card, urls)


def build_app():
    api = FastAPI(title="ocr-reader (internal)", docs_url=None, redoc_url=None, openapi_url=None)

    @api.on_event("startup")
    async def _load() -> None:
        engine()

    @api.exception_handler(RequestValidationError)
    async def _rejected(_request, exc: RequestValidationError):
        # Field locations only: never values, never image data.
        fields = ",".join(".".join(str(p) for p in (e.get("loc") or [])) for e in exc.errors()[:5])
        log.warning("OCR_READ_REJECTED fields=%s", fields or "-")
        return JSONResponse({"error": "BAD_REQUEST", "fields": fields}, status_code=422)

    @api.get("/healthz")
    async def health():
        # 200 whenever the engine is loaded, whatever the key; the key state is in the body.
        loaded = engine() is not None
        return JSONResponse({"ok": loaded, "key_configured": key_usable(os.environ.get("OCR_READER_SECRET"))},
                            status_code=200 if loaded else 503)

    @api.post("/v1/read")
    async def read(request: Request, x_ocr_reader_key: str | None = Header(default=None)):
        raw = await request.body()
        if len(raw) > MAX_IMAGE_BYTES * 2:
            return JSONResponse({"error": "IMAGE_SIZE"}, status_code=413)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        import asyncio  # noqa: PLC0415
        status, payload = await asyncio.to_thread(handle_read, body, x_ocr_reader_key,
                                                  os.environ.get("OCR_READER_SECRET"))
        return JSONResponse(payload, status_code=status)

    @api.post("/v1/pick")
    async def pick(request: Request, x_ocr_reader_key: str | None = Header(default=None)):
        raw = await request.body()
        if len(raw) > MAX_IMAGE_BYTES * 2:
            return JSONResponse({"error": "IMAGE_SIZE"}, status_code=413)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "BAD_REQUEST"}, status_code=400)
        import asyncio  # noqa: PLC0415
        status, payload = await asyncio.to_thread(handle_pick, body, x_ocr_reader_key,
                                                  os.environ.get("OCR_READER_SECRET"))
        return JSONResponse(payload, status_code=status)

    return api


def self_test() -> dict[str, Any]:
    """No network: a guide-shaped photo with a printed number is read through the strip cut."""
    from PIL import Image, ImageDraw, ImageFont  # noqa: PLC0415
    photo = Image.new("RGB", (500, 700), (255, 255, 255))
    ImageDraw.Draw(photo).text((260, 600), "OP05-119", fill=(0, 0, 0), font=ImageFont.load_default(size=36))
    buffer = io.BytesIO()
    photo.save(buffer, format="JPEG", quality=92)
    body = {"image_b64": base64.b64encode(buffer.getvalue()).decode(), "cuts": [{"name": "strip", "fill": 1.0}]}
    key = "self-test-" + "k" * 40
    status, payload = handle_read(body, key, key)
    refused, _ = handle_read(body, "wrong", key)
    unset, _ = handle_read(body, key, None)
    template, _ = handle_read(body, "${{secret(48)}}", "${{secret(48)}}")
    text = " ".join((payload.get("reads") or {}).get("strip@1.0", {}).get("lines", []))
    # The digits must be read; O/0 in the prefix is the API's game-pattern job.
    ok = status == 200 and "0P05-119" in text.upper().replace("O", "0")
    picked = pick_self_test(key)
    ok = ok and picked.get("ok", False)
    # Section D: every strip variant cuts and reads (the contrast one needs OpenCV in the image).
    variants = {name: bool(read_image_scored(cut(photo, name, 1.0))[0] is not None) for name in STRIP_VARIANTS}
    ok = ok and all(variants.values())
    return {"mode": "SELF_TEST", "ok": bool(ok and refused == 401 and unset == 401 and template == 401),
            "pick": picked, "variants": variants,
            "status": status, "refused_template_key": template,
            "text": text, "refused_wrong_key": refused, "refused_no_key": unset}


def pick_self_test(key: str) -> dict[str, Any]:
    """No network: the pinned model loads, and a card is closer to its own picture than to another."""
    from PIL import Image, ImageDraw  # noqa: PLC0415
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import picture_pick  # noqa: PLC0415
    if picture_pick.embedder() is None:
        return {"ok": False, "error": "PICTURE_MODEL_UNAVAILABLE"}
    rng = np.random.default_rng(11)
    def card(seed_colour):
        image = Image.new("RGB", (630, 880), seed_colour)
        draw = ImageDraw.Draw(image)
        for _ in range(30):
            x, y = (int(v) for v in rng.integers(0, 560, 2))
            draw.ellipse([x, y, x + 70, y + 70], fill=tuple(int(c) for c in rng.integers(0, 255, 3)))
        return image
    own, other = card((240, 200, 40)), card((30, 60, 200))
    blobs = {}
    for name, image in (("https://ref.test/own.png", own), ("https://ref.test/other.png", other)):
        buffer = io.BytesIO(); image.save(buffer, "PNG"); blobs[name] = buffer.getvalue()
    photo = Image.new("RGB", (700, 1000), (90, 90, 90)); photo.paste(own.resize((602, 841)), (49, 79))
    buffer = io.BytesIO(); photo.save(buffer, "JPEG", quality=90)
    body = {"image_b64": base64.b64encode(buffer.getvalue()).decode(), "fill": 0.86,
            "reference_urls": list(blobs)}
    status, payload = handle_pick(body, key, key, pick_fn=lambda image, urls: picture_pick.pick(
        image, urls, fetch_fn=blobs.get))
    scores = {s["index"]: s for s in payload.get("scores") or []}
    ok = status == 200 and scores.get(0, {}).get("whole", 0) > scores.get(1, {}).get("whole", 1)
    return {"ok": bool(ok), "status": status, "scores": payload.get("scores"), "ms": payload.get("ms")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Internal free OCR reader")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s")
    if args.self_test:
        report = self_test()
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["ok"] else 1
    import uvicorn  # noqa: PLC0415
    port = int(os.environ.get("PORT", "8080"))
    # 5 Dec 2026: bound to "::", asyncio sets IPV6_V6ONLY, so Railway's IPv4 health check was
    # refused while private networking (IPv6) would have worked. One dual-stack socket serves both.
    config = uvicorn.Config(build_app(), log_level="info", access_log=True)
    uvicorn.Server(config).run(sockets=[dual_stack_socket(port)])
    return 0


def dual_stack_socket(port: int):
    """A listening socket on every IPv6 and IPv4 address (IPV6_V6ONLY off); IPv4 only if IPv6 is absent."""
    import socket  # noqa: PLC0415
    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("::", port))
    except OSError:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", port))
    sock.listen(128)
    sock.set_inheritable(True)
    return sock


if __name__ == "__main__":
    sys.exit(main())
