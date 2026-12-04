"""One-off, resumable copy of Yu-Gi-Oh! card pictures into our private storage.

YGOPRODeck asks that its card pictures are downloaded once and hosted by the
user, never linked from its site (https://ygoprodeck.com/api-guide/). This job
does exactly that for the published Yu-Gi-Oh! catalogue and nothing else:

* Default is a dry run. It reads YGOPRODeck's card list once and reports how
  many pictures would be copied and an estimated size. No picture requests and
  no storage writes.
* ``--apply`` also needs ``--confirm COPY-YUGIOH-PICTURES`` (the founder's
  confirm word). Without both, nothing is written.
* A size guard (``--max-gb``, default 2.0) stops the run before the copied
  bytes would pass the limit. The whole set is expected near 1.5 GB of the
  100 GB storage.
* Resumable: progress is kept in ``--state`` (a JSON file written every 25
  pictures). A rerun with the same file skips what is already copied.
* Polite: at most ``--rate`` picture requests a second (default 8, under the
  documented 20 a second), one at a time, with a fixed user agent.
* Each picture is checked (JPEG from the one allowed host, at most 2 MB, a real
  card-sized image), converted to a bounded WebP and stored content-addressed
  in the private media area. Storage never makes it public.
* At the end, a manifest (YGOPRODeck card ID -> stored object) is stored too
  and its digest printed, for the catalogue to show the pictures later.

Catalogue display only: these are reference pictures, never listing photos,
Shopify images or proof of a seller's copy. Nothing is deleted, and no
database row is written.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

CONFIRM_WORD = "COPY-YUGIOH-PICTURES"
CARDINFO_URL = "https://db.ygoprodeck.com/api/v7/cardinfo.php"
PICTURE_URL = re.compile(r"https://images\.ygoprodeck\.com/images/cards/([1-9][0-9]{0,11})\.jpg\Z")
MAX_PICTURE_BYTES = 2_000_000
ESTIMATED_STORED_BYTES = 110_000
USER_AGENT = "DropRateCatalogue/1.0 (one-off reference picture copy)"
STATE_EVERY = 25


class CopyStopped(RuntimeError):
    pass


def pictures_from_cardinfo(payload) -> dict[str, str]:
    """{card ID: picture URL} for every card's first (main) picture.

    Only URLs on YGOPRODeck's own picture host with the card's own ID are
    accepted; alternate artworks keep their own IDs and are left out here.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) or not payload["data"]:
        raise CopyStopped("YGOPRODeck card list is empty or malformed")
    pictures = {}
    for card in payload["data"]:
        if not isinstance(card, dict):
            continue
        card_id = str(card.get("id") or "")
        images = card.get("card_images")
        if not card_id.isdigit() or not isinstance(images, list):
            continue
        for image in images:
            if not isinstance(image, dict) or str(image.get("id")) != card_id:
                continue
            url = str(image.get("image_url") or "")
            match = PICTURE_URL.fullmatch(url)
            if match and match.group(1) == card_id:
                pictures[card_id] = url
            break
    if not pictures:
        raise CopyStopped("No YGOPRODeck card pictures were found")
    return pictures


def load_state(path: Path | None) -> dict:
    if path is None or not path.exists():
        return {"copied": {}, "failed": {}, "stored_bytes": 0}
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state.get("copied"), dict) or not isinstance(state.get("stored_bytes"), int):
        raise CopyStopped("The state file is not one this job wrote")
    state.setdefault("failed", {})
    return state


def save_state(path: Path | None, state: dict) -> None:
    if path is None:
        return
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def check_picture(url: str, status: int, content_type: str, data: bytes) -> None:
    if not PICTURE_URL.fullmatch(url):
        raise CopyStopped("Picture URL is not on YGOPRODeck's picture host")
    if status != 200:
        raise ValueError(f"HTTP {status}")
    if content_type.split(";")[0].strip().lower() != "image/jpeg":
        raise ValueError("not a JPEG")
    if not 0 < len(data) <= MAX_PICTURE_BYTES or not data.startswith(b"\xff\xd8"):
        raise ValueError("picture size or format is wrong")


async def run(args, *, client=None, storage=None, sleep=asyncio.sleep, clock=time.monotonic) -> dict:
    import httpx

    apply = bool(args.apply)
    if apply and args.confirm != CONFIRM_WORD:
        raise CopyStopped(f"--apply needs --confirm {CONFIRM_WORD}")
    max_bytes = int(float(args.max_gb) * 1_000_000_000)
    if not 0 < max_bytes <= 5_000_000_000:
        raise CopyStopped("--max-gb must be above 0 and at most 5")
    state_path = Path(args.state) if args.state else None
    if apply and state_path is None:
        raise CopyStopped("--apply needs --state, so a stopped run can resume")
    owned_client = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False,
                                         headers={"User-Agent": USER_AGENT})
    try:
        response = await client.get(CARDINFO_URL)
        if response.status_code != 200:
            raise CopyStopped(f"YGOPRODeck card list returned HTTP {response.status_code}")
        pictures = pictures_from_cardinfo(response.json())
        state = load_state(state_path)
        todo = sorted(card_id for card_id in pictures if card_id not in state["copied"])
        if args.limit:
            todo = todo[:int(args.limit)]
        report = {"mode": "APPLY" if apply else "DRY_RUN", "pictures_total": len(pictures),
                  "already_copied": len(state["copied"]), "to_copy": len(todo),
                  "estimated_gb": round(len(pictures) * ESTIMATED_STORED_BYTES / 1e9, 2),
                  "max_gb": float(args.max_gb), "picture_requests": 0, "copied": 0, "failed": 0}
        if not apply:
            return report
        if storage is None:
            from app.object_storage import configured_object_storage
            storage = configured_object_storage()
            if storage is None:
                raise CopyStopped("Private storage is not configured")
        from app.r2_media import optimized_media_bytes
        from app.recognition_images import ReferenceImagePayload
        interval = 1.0 / max(0.5, min(float(args.rate), 15.0))
        last = 0.0
        for index, card_id in enumerate(todo, 1):
            if state["stored_bytes"] >= max_bytes:
                report["stopped"] = "SIZE_GUARD"
                break
            wait = last + interval - clock()
            if wait > 0:
                await sleep(wait)
            last = clock()
            url = pictures[card_id]
            report["picture_requests"] += 1
            try:
                picture = await client.get(url)
                check_picture(url, picture.status_code, picture.headers.get("content-type", ""), picture.content)
                webp = optimized_media_bytes(ReferenceImagePayload("image/jpeg", picture.content), min_dimension=200)
                if state["stored_bytes"] + len(webp) > max_bytes:
                    report["stopped"] = "SIZE_GUARD"
                    break
                stored = await asyncio.to_thread(storage.put_verified_media, webp)
                state["copied"][card_id] = {"key": stored["key"], "sha256": stored["sha256"],
                                            "size_bytes": stored["size_bytes"]}
                state["stored_bytes"] += int(stored["size_bytes"])
                state["failed"].pop(card_id, None)
                report["copied"] += 1
            except CopyStopped:
                raise
            except Exception as exc:  # one bad picture must not stop the copy
                state["failed"][card_id] = type(exc).__name__ + ": " + str(exc)[:120]
                report["failed"] += 1
            if index % STATE_EVERY == 0:
                save_state(state_path, state)
        save_state(state_path, state)
        report["stored_gb"] = round(state["stored_bytes"] / 1e9, 3)
        report["copied_total"] = len(state["copied"])
        if len(state["copied"]) == len(pictures):
            manifest = json.dumps({"source": "ygoprodeck", "pictures": state["copied"]},
                                  sort_keys=True, separators=(",", ":")).encode("utf-8")
            report["manifest"] = await asyncio.to_thread(storage.put_verified_reference_snapshot, manifest)
        return report
    finally:
        if owned_client:
            await client.aclose()


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="One-off copy of Yu-Gi-Oh! card pictures to private storage")
    result.add_argument("--apply", action="store_true", help="copy pictures (default: dry run)")
    result.add_argument("--confirm", default="", help=f"founder confirm word, {CONFIRM_WORD}")
    result.add_argument("--state", default="", help="progress file, so a stopped run resumes")
    result.add_argument("--max-gb", default="2.0", help="stop before the copied pictures pass this size")
    result.add_argument("--rate", default="8", help="picture requests a second (at most 15)")
    result.add_argument("--limit", default="", help="copy at most this many pictures this run")
    return result


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        report = asyncio.run(run(args))
    except CopyStopped as exc:
        print(json.dumps({"event": "YUGIOH_PICTURE_COPY", "status": "STOPPED", "reason": str(exc)}))
        return 2
    print(json.dumps({"event": "YUGIOH_PICTURE_COPY", **report}, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
