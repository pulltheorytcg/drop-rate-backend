"""READ-ONLY dry run: which event printing each One Piece "Promotion card" _pN picture shows (Plan 25, 5 Dec 2026).

The library provider names EB01-003_p2 / _p3 / _p4 all "Promotion card"; the
official pictures carry the event text (plain REGIONALS, FINALIST, CHAMPION,
TOP n, JUDGE, WINNER). This job reads each such picture with RapidOCR and
counts the labels it would give. It writes nothing; the fill of
tcg.reference_card_event_labels is a separate guarded step after the counts.

Runs inside the picture benchmark job when TCG_BENCHMARK_MODE=EVENT_LABELS.
Output: one JSON line with counts per label and language, the fetch failures by
host, and the proposed label per printing id (public card ids only).
"""
from __future__ import annotations

import io
import os
import re
import time
from collections import Counter, defaultdict
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

PROMO_SQL = """
select r.provider, r.system_code, r.language, r.provider_id, r.image_url
from tcg.reference_cards r join tcg.reference_sets s using (provider, system_code, language, set_id)
where r.provider = 'Punk Records' and r.system_code = 'ONE_PIECE_CARD_GAME'
  and r.provider_id ~ '_p[0-9]+$' and s.name in ('Promotion card', 'プロモーションカード')
  and r.image_url like 'https://%'
"""
_EVENT = re.compile(r"regionals?|championship|treasure\s*cup|store\s*(?:tournament|championship)|flagship"
                    r"|premier\s*tournament|nationals?|world\s*finals?|celebration|offline", re.IGNORECASE)
_RULES = (("FINALIST", re.compile(r"finalist", re.IGNORECASE)),
          ("CHAMPION", re.compile(r"\bchampion\b(?!ship)", re.IGNORECASE)),
          ("TOP", re.compile(r"\btop\s*\d+", re.IGNORECASE)),
          ("JUDGE", re.compile(r"\bjudge\b", re.IGNORECASE)),
          ("WINNER", re.compile(r"\bwinner\b", re.IGNORECASE)))
# Pass 2 (5 Dec 2026): the whole-picture read found 56 labels in 516 and missed EB01-003_p2 and _p3, whose
# event logos sit small on the artwork. The logo areas are cut out and read again at 2.5x: both top
# corners, and the band above the name (where the REGIONALS / FINALIST / CHAMPION logos are printed).
LOGO_AREAS = {"top_left": (0.0, 0.0, 0.40, 0.22), "top_right": (0.60, 0.0, 1.0, 0.22),
              "above_name": (0.0, 0.45, 1.0, 0.82)}
LOGO_UPSCALE = 2.5
CHECK_IDS = ("EB01-003_p2", "EB01-003_p3", "EB01-003_p4")
LABELS = ("PARTICIPATION", "FINALIST", "CHAMPION", "TOP", "JUDGE", "WINNER", "NO_EVENT_TEXT", "UNREADABLE",
          "NOT_FETCHED")


def classify(lines: Sequence[str]) -> tuple[str, str | None]:
    """(label, event word) from the text read on an official picture.

    A winner-type word wins (FINALIST, CHAMPION, TOP n, JUDGE, WINNER); an event stamp with none of
    them is the plain event card (PARTICIPATION); no event text at all is NO_EVENT_TEXT."""
    text = " ".join(str(line) for line in lines)
    if not text.strip():
        return "UNREADABLE", None
    event = _EVENT.search(text)
    for label, pattern in _RULES:
        if pattern.search(text):
            return label, event.group(0).title() if event else None
    if event:
        return "PARTICIPATION", event.group(0).title()
    return "NO_EVENT_TEXT", None


def logo_crops(image):
    """The logo areas of an official picture, each enlarged LOGO_UPSCALE times."""
    from PIL import Image  # noqa: PLC0415
    width, height = image.size
    crops = []
    for left, top, right, bottom in LOGO_AREAS.values():
        crop = image.crop((round(left * width), round(top * height), round(right * width), round(bottom * height)))
        crops.append(crop.resize((round(crop.width * LOGO_UPSCALE), round(crop.height * LOGO_UPSCALE)), Image.LANCZOS))
    return crops


def proposed_label(label: str, event: str | None) -> str | None:
    """The display label a fill would write ("Regionals Finalist"), or None."""
    if label in {"UNREADABLE", "NO_EVENT_TEXT", "NOT_FETCHED"}:
        return None
    words = {"PARTICIPATION": "", "FINALIST": "Finalist", "CHAMPION": "Champion", "TOP": "Top",
             "JUDGE": "Judge", "WINNER": "Winner"}
    return " ".join(part for part in ((event or "Event"), words[label]) if part)


def summarise(rows: Sequence[Mapping[str, Any]], failures: Mapping[str, Any]) -> dict[str, Any]:
    by_language: dict[str, Counter] = defaultdict(Counter)
    for row in rows:
        by_language[str(row["language"])][row["label"]] += 1
    total = Counter(row["label"] for row in rows)
    return {"mode": "EVENT_LABELS_DRY_RUN", "pictures": len(rows),
            "labels": {label: total.get(label, 0) for label in LABELS},
            "labels_by_language": {lang: dict(counts) for lang, counts in by_language.items()},
            "proposed": [{"provider_id": row["provider_id"], "language": row["language"], "label": row["label"],
                          "display": row["display"]} for row in rows if row["display"]],
            "fetch_failures_by_host": failures,
            "note": "Read-only. No AI call. Nothing written; the fill is a separate guarded step."}


async def run() -> dict[str, Any]:
    from PIL import Image  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415

    assert bench.statements_are_reads([PROMO_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    started = time.perf_counter()
    pool = await create_pool(get_settings(), min_size=1, max_size=1, context="event_labels_dryrun",
                             application_name="event-labels-dryrun")
    try:
        async with user_connection(pool, UUID(actor_text), f"event-labels:{uuid4()}",
                                   readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            pictures = [dict(r) for r in await connection.fetch(PROMO_SQL)]
    finally:
        await pool.close()
    fetched = await bench._fetch_pictures([str(p["image_url"]) for p in pictures])
    readers = bench.Readers()
    rows = []
    for picture in pictures:
        url = str(picture["image_url"])
        if url not in fetched:
            label, event = "NOT_FETCHED", None
        else:
            try:
                with Image.open(io.BytesIO(fetched[url])) as image:
                    image.load()
                    read = readers.read("rapidocr", image, strip=False)
                    readers_lines = [text for _, text in readers.last_boxes] if read else []
                    # Pass 2: the logo areas, enlarged (event logos are small on the artwork).
                    for crop in logo_crops(image.convert("RGB")):
                        if readers.read("rapidocr", crop, strip=False):
                            readers_lines += [text for _, text in readers.last_boxes]
            except Exception:  # noqa: BLE001 - one bad picture must not stop the run
                readers_lines = []
            label, event = classify(readers_lines)
        rows.append({"provider_id": picture["provider_id"], "language": picture["language"], "label": label,
                     "display": proposed_label(label, event)})
    missing = [str(p["image_url"]) for p in pictures if str(p["image_url"]) not in fetched]
    report = summarise(rows, bench.fetch_failures_by_host(missing, bench._FETCH_OUTCOMES))
    # The known answers (checked by eye on 5 Dec): _p2 plain REGIONALS, _p3 FINALIST, _p4 CHAMPION.
    report["check"] = {row["provider_id"]: row["label"] for row in rows
                       if row["provider_id"] in CHECK_IDS and row["language"] == "English"}
    report["pass"] = "WHOLE_PICTURE_PLUS_LOGO_CROPS_2_5X"
    report["wall_clock_s"] = round(time.perf_counter() - started, 1)
    return report
