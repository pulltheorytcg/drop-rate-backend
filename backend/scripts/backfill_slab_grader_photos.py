"""Make each existing PSA/ACE slab's grader photo its listing picture (owner decision, 5 Dec 2026).

The same backfill as the founder route POST /api/v1/founder/slab-grader-photos/backfill
(app/slab_grader_backfill.py), for an environment that holds the settings. On Railway use the route.

Dry run (default, changes nothing anywhere):
    PYTHONPATH=backend python backend/scripts/backfill_slab_grader_photos.py --actor-user-id <founder uuid>
Apply (only after the lead has read the dry run):
    PYTHONPATH=backend python backend/scripts/backfill_slab_grader_photos.py --actor-user-id <founder uuid> --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
from uuid import UUID


async def _run(actor: UUID, apply: bool) -> dict:
    from app.db import create_pool  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    from app.slab_grader_backfill import run_backfill  # noqa: PLC0415
    settings = get_settings()
    pool = await create_pool(settings, min_size=1, max_size=2, application_name="backfill_slab_grader_photos",
                             context="script")
    try:
        return await run_backfill(pool, actor, apply=apply, settings=settings)
    finally:
        await pool.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--actor-user-id", required=True, help="Founder user id (a platform admin)")
    parser.add_argument("--apply", action="store_true", help="Save the photos (default: dry run)")
    args = parser.parse_args(argv)
    try:
        actor = UUID(args.actor_user_id)
    except ValueError:
        raise SystemExit("--actor-user-id must be a UUID") from None
    print(json.dumps(asyncio.run(_run(actor, args.apply)), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
