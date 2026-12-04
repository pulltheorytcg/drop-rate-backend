"""Fill the stored picture index for the scanner (plan 24-C step 3). Founder-run.

PYTHONPATH=backend python backend/scripts/reference_fingerprint_index.py \
    --actor-user-id UUID --confirm INDEX_REFERENCE_PICTURES [--fresh] \
    [--max-rows 5000] [--time-budget-seconds 1800] [--system-code POKEMON_TCG] [--language English]
    PYTHONPATH=backend python backend/scripts/reference_fingerprint_index.py --actor-user-id UUID --status

Resumes from the last founder run's cursor unless --fresh. No scheduler is installed.
"""
import argparse
import asyncio
import json
from uuid import UUID, uuid4

from app.db import create_pool, user_connection
from app.reference_fingerprint_index import (
    CONFIRMATION, DEFAULT_MAX_ROWS, DEFAULT_TIME_BUDGET_SECONDS, MAX_ROWS_LIMIT,
    MAX_TIME_BUDGET_SECONDS, index_status, run_index,
)
from app.settings import get_settings


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--actor-user-id", type=UUID, required=True)
    parser.add_argument("--confirm")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--max-rows", type=int, default=DEFAULT_MAX_ROWS)
    parser.add_argument("--time-budget-seconds", type=float, default=DEFAULT_TIME_BUDGET_SECONDS)
    parser.add_argument("--system-code")
    parser.add_argument("--language")
    args = parser.parse_args()
    if not args.status and args.confirm != CONFIRMATION:
        parser.error(f"--confirm {CONFIRMATION} is required to run the index")
    if not 1 <= args.max_rows <= MAX_ROWS_LIMIT:
        parser.error(f"--max-rows must be between 1 and {MAX_ROWS_LIMIT}")
    if not 10 <= args.time_budget_seconds <= MAX_TIME_BUDGET_SECONDS:
        parser.error(f"--time-budget-seconds must be between 10 and {int(MAX_TIME_BUDGET_SECONDS)}")
    pool = await create_pool(get_settings())
    try:
        if args.status:
            async with user_connection(pool, args.actor_user_id, str(uuid4())) as connection:
                print(json.dumps(await index_status(connection), default=str, indent=1))
            return 0
        report = await run_index(pool, args.actor_user_id, resume=not args.fresh, max_rows=args.max_rows,
                                 time_budget_seconds=args.time_budget_seconds,
                                 system_code=args.system_code, language=args.language)
        print(json.dumps(report, default=str))
        return 0 if report.get("executed") and report.get("status") != "FAILED" else 1
    finally:
        await pool.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
