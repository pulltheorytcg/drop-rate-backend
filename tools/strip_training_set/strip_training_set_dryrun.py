"""Strip training set for our own number recogniser: DRY RUN ONLY (Plan 25 step d, 5 Dec 2026).

Counts what a training set cut from the official reference pictures would hold,
per game and per picture size. It writes nothing, stores nothing and trains
nothing. Building the set (and fine-tuning PP-OCR recognition on it) waits for
three owner decisions: whether we may train on publisher card pictures, where
the set and the model are stored, and which compute trains it.

What it reports, per game:
  * reference printings with a printed collector number in the game's pattern,
    and how many distinct numbers they cover (the labels come from the
    reference data itself: never CardSight, never a seller's or the paid
    reader's answer);
  * from a seeded sample of pictures (fetched read-only from their public
    links, kept in memory only): picture width and height, and the height in
    pixels of the number band (the bottom 80-100% of the card), p10/p50/p90;
  * how many training strips the planned augmentation would make (blur, glare,
    tilt, downscale to 20-45 px text height, JPEG), as a count only.

Usage:
    python tools/strip_training_set/strip_training_set_dryrun.py --sample 40
Environment: the API's database settings and TCG_BENCHMARK_ACTOR_USER_ID (a platform admin), as the
picture benchmark job uses. Database reads run in a read-only snapshot.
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
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

log = logging.getLogger("strip_training_set_dryrun")

SEED = 20261205
NUMBER_BAND = (0.80, 1.00)
AUGMENTATIONS_PER_STRIP = 12      # planned: blur x2, glare x2, tilt x2, downscale x4, JPEG x2
FETCH_TIMEOUT = 15.0
FETCH_CONCURRENCY = 4
USER_AGENT = "DropRate-strip-dryrun/1 (read-only)"

COUNT_SQL = """
select system_code,
       count(*) as printings,
       count(distinct upper(card_number)) as numbers,
       count(*) filter (where image_url like 'https://%') as with_picture
from tcg.reference_cards
where card_number ~ '^([A-Za-z]{1,5}[0-9]{0,3}[A-Za-z]?-[0-9]{2,4}[A-Za-z]?|[0-9]{1,3}/[0-9]{2,3})$'
group by system_code
order by 2 desc
"""
SAMPLE_SQL = """
select system_code, image_url from tcg.reference_cards
where image_url like 'https://%'
  and card_number ~ '^([A-Za-z]{1,5}[0-9]{0,3}[A-Za-z]?-[0-9]{2,4}[A-Za-z]?|[0-9]{1,3}/[0-9]{2,3})$'
"""
_WRITE_WORDS = ("insert", "update", "delete", "create", "alter", "drop", "truncate", "grant", "copy")


def statements_are_reads(statements: Sequence[str]) -> bool:
    return all(not any(f" {w} " in f" {s.lower()} " for w in _WRITE_WORDS) for s in statements)


def quantiles(values: Sequence[float]) -> dict[str, float] | None:
    values = sorted(values)
    if not values:
        return None
    pick = lambda q: values[min(len(values) - 1, max(0, math.ceil(q * len(values)) - 1))]  # noqa: E731
    return {"p10": pick(0.1), "p50": statistics.median(values), "p90": pick(0.9)}


def band_height(size: tuple[int, int]) -> float:
    """Pixel height of the number band of an upright official picture."""
    return size[1] * (NUMBER_BAND[1] - NUMBER_BAND[0])


def summarise(counts: Sequence[Mapping[str, Any]], sizes: Mapping[str, list[tuple[int, int]]],
              failures: Mapping[str, int]) -> dict[str, Any]:
    games = {}
    for row in counts:
        system = str(row["system_code"])
        seen = sizes.get(system, [])
        games[system] = {
            "printings_with_number": int(row["printings"]), "distinct_numbers": int(row["numbers"]),
            "with_picture": int(row["with_picture"]),
            "planned_training_strips": int(row["with_picture"]) * (1 + AUGMENTATIONS_PER_STRIP),
            "sampled_pictures": len(seen),
            "picture_width": quantiles([w for w, _ in seen]), "picture_height": quantiles([h for _, h in seen]),
            "number_band_px": quantiles([band_height(s) for s in seen]),
        }
    total = sum(g["with_picture"] for g in games.values())
    return {"mode": "STRIP_TRAINING_SET_DRY_RUN", "games": games, "pictures_total": total,
            "planned_training_strips_total": total * (1 + AUGMENTATIONS_PER_STRIP),
            "sample_fetch_failures": dict(failures),
            "note": "Dry run: nothing written, stored or trained. Labels would come from reference data only."}


async def _fetch_sizes(urls: Sequence[str]) -> tuple[dict[str, tuple[int, int]], dict[str, int]]:
    import httpx  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415
    sizes: dict[str, tuple[int, int]] = {}
    failures: dict[str, int] = defaultdict(int)
    gate = asyncio.Semaphore(FETCH_CONCURRENCY)
    async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, headers={"User-Agent": USER_AGENT},
                                 follow_redirects=True) as client:
        async def one(url: str) -> None:
            async with gate:
                host = url.split("://", 1)[-1].split("/", 1)[0]
                try:
                    response = await client.get(url)
                    if response.status_code != 200:
                        failures[f"{host}:HTTP_{response.status_code}"] += 1
                        return
                    with Image.open(io.BytesIO(response.content)) as image:
                        sizes[url] = image.size
                except Exception as exc:  # noqa: BLE001
                    failures[f"{host}:{type(exc).__name__}"] += 1
        await asyncio.gather(*(one(url) for url in urls))
    return sizes, failures


async def run(sample: int) -> dict[str, Any]:
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415

    assert statements_are_reads([COUNT_SQL, SAMPLE_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to a platform admin's user id.")
    settings = get_settings()
    pool = await create_pool(settings, min_size=1, max_size=1, context="strip_training_set_dryrun",
                             application_name="strip-training-set-dryrun")
    request_id = f"strip-dryrun:{uuid4()}"
    try:
        async with user_connection(pool, UUID(actor_text), request_id, readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            counts = [dict(r) for r in await connection.fetch(COUNT_SQL)]
            pictures = [dict(r) for r in await connection.fetch(SAMPLE_SQL)]
    finally:
        await pool.close()
    rng = random.Random(SEED)
    by_system: dict[str, list[str]] = defaultdict(list)
    for row in pictures:
        by_system[str(row["system_code"])].append(str(row["image_url"]))
    chosen = {system: rng.sample(urls, min(sample, len(urls))) for system, urls in by_system.items()}
    sizes, failures = await _fetch_sizes([u for urls in chosen.values() for u in urls])
    per_system = {system: [sizes[u] for u in urls if u in sizes] for system, urls in chosen.items()}
    return summarise(counts, per_system, failures)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Strip training set: dry run only (writes nothing).")
    parser.add_argument("--sample", type=int, default=40, help="pictures fetched per game for sizes")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s")
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    began = time.perf_counter()
    report = asyncio.run(run(max(1, min(args.sample, 200))))
    report["wall_clock_s"] = round(time.perf_counter() - began, 1)
    print(json.dumps(report, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
