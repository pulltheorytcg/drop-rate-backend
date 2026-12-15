"""Load football (soccer) card checklists from Sports Card Checklist.

Default is a DRY RUN: pages are read politely (robots.txt re-read and obeyed, one request per
2.5 s at most, plain named user agent) and parsed, results are printed, nothing is written.

  # dry run of three named subset pages, print sample rows
  python backend/scripts/load_football_checklist.py --set-url https://www.sportscardchecklist.com/set-398191/... --sample 5

  # stage newest season first (resumable; staged lines are skipped on the next run).
  # In production the main.py background job does this daily; no shell is needed.
  TCG_FOOTBALL_CHECKLIST_LOAD_ENABLED=true python backend/scripts/load_football_checklist.py --write --from-settings

  # publish complete seasons (newest first, within the catalogue limits)
  TCG_FOOTBALL_CHECKLIST_LOAD_ENABLED=true python backend/scripts/load_football_checklist.py --publish --from-settings

Any 403/429/503, block or challenge page stops the run at once; it is never retried around.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
from uuid import UUID

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import football_checklist as fc  # noqa: E402


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--write", action="store_true", help="Stage parsed sets in the database (needs the env flag)")
    parser.add_argument("--publish", action="store_true", help="Publish staged sets as the R2-first partition")
    actor = parser.add_mutually_exclusive_group()
    actor.add_argument("--actor-user-id", type=UUID)
    actor.add_argument("--from-settings", action="store_true",
                       help="Use TCG_CATALOGUE_MAINTENANCE_ACTOR_USER_ID")
    parser.add_argument("--season", action="append", default=None, help="Limit to a season, e.g. 2025-26 (repeatable)")
    parser.add_argument("--set-url", action="append", default=[], help="Only these subset pages (repeatable)")
    parser.add_argument("--max-requests", type=int, default=None)
    parser.add_argument("--sample", type=int, default=0, help="Dry run: print this many rows per set")
    args = parser.parse_args(argv)
    if (args.write or args.publish) and not (args.actor_user_id or args.from_settings):
        parser.error("--write/--publish need --actor-user-id or --from-settings")
    return args


def _print_page(page, sample: int) -> None:
    pictured = sum(1 for card in page.cards if card.image_url)
    print(json.dumps({"set_id": page.set_id, "season": page.season, "manufacturer": page.manufacturer,
                      "product_line": page.product_line, "subset": page.subset, "parallel": page.parallel,
                      "league": page.league, "cards": len(page.cards), "with_picture": pictured,
                      "without_picture": len(page.cards) - pictured}, ensure_ascii=False))
    step = max(1, len(page.cards) // max(1, sample))
    for card in page.cards[::step][:sample]:
        print("   ", json.dumps(card.__dict__, ensure_ascii=False))


async def main(argv=None) -> int:
    args = arguments(argv)
    seasons = frozenset(fc.normalise_season(s)[0] for s in args.season) if args.season else None
    pool = None
    try:
        actor = None
        if args.write or args.publish:
            from app.db import create_pool
            from app.settings import get_settings
            settings = get_settings()
            actor = args.actor_user_id or UUID(settings.catalogue_maintenance_actor_user_id or "")
            pool = await create_pool(settings, min_size=1, max_size=2, application_name="football-checklist")
        if args.publish:
            store = fc.PgStageStore(pool, actor)
            rechecked = await fc.recheck_staging_seasons(store)
            result = await fc.publish_staged(pool, actor, store=store)
            print(json.dumps({**result, "seasons_rechecked": rechecked}, default=str))
            return 0
        async with httpx.AsyncClient() as client:
            fetcher = fc.PoliteFetcher(client, max_requests=args.max_requests)
            if args.set_url:
                pages = await fc.sample_sets(fetcher, args.set_url)
                for page in pages:
                    _print_page(page, args.sample)
                own, parallels = fc.classify_line(pages)
                print(json.dumps({"own_subsets": [p.set_id for p in own], "parallels": parallels,
                                  "requests": fetcher.requests}, ensure_ascii=False))
                return 0
            store = fc.PgStageStore(pool, actor) if args.write else fc.MemoryStageStore()
            report = await fc.crawl(fetcher, store, dry_run=not args.write, seasons=seasons)
        print(json.dumps(report.as_dict(), sort_keys=True))
        return 0 if report.status in {"COMPLETE", "INCOMPLETE"} else 2
    finally:
        if pool is not None:
            await pool.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
