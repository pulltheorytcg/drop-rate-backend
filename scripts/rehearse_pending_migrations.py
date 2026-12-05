#!/usr/bin/env python3
"""Rehearse every pending migration on production inside one transaction, then roll it back.

5 Dec 2026: 20261205190000 passed CI and then failed at the gate on a check constraint (the
data it inserted broke a rule set by an earlier migration). Only the real database shows that
kind of failure, so the gate now runs every pending staged migration, in order and statement by
statement, inside a single transaction on production and rolls it back. Nothing is kept.

Rules (lead, 5 Dec 2026):
- lock_timeout 5 s, statement_timeout 60 s, the whole rehearsal capped at 3 minutes;
- never while a catalogue job is RUNNING: skipped with a clear message;
- the log names files, statement numbers and errors only, never row data;
- both dry-run and apply rehearse; apply stops when the rehearsal fails or was skipped.

Each file's own begin/commit/rollback are left out (the rehearsal is one transaction). A
statement that cannot run inside a transaction (CREATE/DROP/REINDEX ... CONCURRENTLY, VACUUM,
ALTER SYSTEM, CREATE/DROP DATABASE) fails the rehearsal with a clear message. Sequences a
rehearsal touches still advance; nothing else is kept.

Usage:
    python scripts/rehearse_pending_migrations.py supabase/migrations --mode dry-run|apply
The database URL is read from SUPABASE_POOLER_URL.
Exit codes: 0 rehearsed (or skipped in dry-run), 1 failed, 2 skipped in apply mode, 3 usage.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from migration_statements import closes, opens, statements  # noqa: E402

LOCK_TIMEOUT = "5s"
STATEMENT_TIMEOUT = "60s"
TOTAL_LIMIT_S = 180
FILE_NAME = re.compile(r"^(?P<version>\d{12,14})_[a-z0-9_]+\.sql$")
NO_TRANSACTION = re.compile(
    r"^(?:(?:create|drop)\s+(?:unique\s+)?index\s+concurrently|reindex\b.*\bconcurrently|vacuum\b|"
    r"alter\s+system\b|(?:create|drop)\s+database\b|refresh\s+materialized\s+view\s+concurrently)",
    re.IGNORECASE)
RUNNING_JOBS_SQL = """
select job, started_at from tcg.catalogue_job_runs
where status = 'RUNNING' and finished_at is null and started_at > now() - interval '12 hours'
order by started_at
"""
APPLIED_SQL = "select version from supabase_migrations.schema_migrations"


def _code(statement: str) -> str:
    code = re.sub(r"--[^\n]*", "", statement)
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    return " ".join(code.split())


def pending_files(folder: Path, applied: set[str]) -> list[Path]:
    """Staged migration files whose version is not in production's history, oldest first."""
    files = []
    for path in sorted(folder.glob("*.sql")):
        found = FILE_NAME.match(path.name)
        if found and found.group("version") not in applied:
            files.append(path)
    return files


def rehearsal_plan(path: Path) -> list[tuple[int, str]]:
    """(statement number in the file, statement) to run; the file's own transaction control is left out."""
    plan = []
    for number, statement in enumerate(statements(path.read_text(encoding="utf-8")), start=1):
        if opens(statement) or closes(statement):
            continue
        plan.append((number, statement))
    return plan


def refuses_transaction(statement: str) -> bool:
    return bool(NO_TRANSACTION.match(_code(statement)))


def error_line(error: BaseException) -> str:
    """The error's class, SQLSTATE, constraint and message: never DETAIL, which can hold row data."""
    parts = [type(error).__name__]
    for name in ("sqlstate", "constraint_name", "table_name"):
        value = getattr(error, name, None)
        if value:
            parts.append(f"{name}={value}")
    message = " ".join(str(getattr(error, "message", None) or error).split())
    return " ".join(parts) + f" message={message[:300]}"


async def rehearse(url: str, folder: Path) -> tuple[str, str]:
    """('OK' | 'FAILED' | 'SKIPPED', one-line summary)."""
    import asyncpg  # noqa: PLC0415
    connection = await asyncpg.connect(url, timeout=30, statement_cache_size=0)
    try:
        running = await connection.fetch(RUNNING_JOBS_SQL)
        if running:
            jobs = ", ".join(f"{row['job']} (started {row['started_at']:%H:%M} UTC)" for row in running)
            return "SKIPPED", f"a catalogue job is RUNNING: {jobs}. Re-run the gate when it finishes."
        applied = {str(row["version"]) for row in await connection.fetch(APPLIED_SQL)}
        files = pending_files(folder, applied)
        if not files:
            return "OK", "no pending migrations"
        plans = [(path, rehearsal_plan(path)) for path in files]
        for path, plan in plans:
            for number, statement in plan:
                if refuses_transaction(statement):
                    return "FAILED", (f"{path.name} statement {number} cannot run inside a transaction "
                                      f"(CONCURRENTLY / VACUUM / SYSTEM / DATABASE); rehearse it by hand")
        total = 0
        transaction = connection.transaction()
        await transaction.start()
        try:
            await connection.execute(f"set local lock_timeout = '{LOCK_TIMEOUT}'")
            await connection.execute(f"set local statement_timeout = '{STATEMENT_TIMEOUT}'")
            for path, plan in plans:
                print(f"REHEARSE {path.name} statements={len(plan)}", flush=True)
                for number, statement in plan:
                    try:
                        await connection.execute(statement)
                    except Exception as error:  # noqa: BLE001 - reported, then rolled back
                        return "FAILED", f"{path.name} statement {number}: {error_line(error)}"
                    total += 1
        finally:
            await transaction.rollback()
        return "OK", f"{len(files)} pending file(s), {total} statement(s) ran and were rolled back"
    finally:
        await connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--mode", choices=("dry-run", "apply"), required=True)
    args = parser.parse_args(argv)
    url = os.environ.get("SUPABASE_POOLER_URL", "")
    if not url or not args.folder.is_dir():
        print("::error::SUPABASE_POOLER_URL and a staged migrations folder are required")
        return 3
    began = time.monotonic()
    try:
        outcome, summary = asyncio.run(asyncio.wait_for(rehearse(url, args.folder), TOTAL_LIMIT_S))
    except asyncio.TimeoutError:
        outcome, summary = "FAILED", f"the rehearsal passed its {TOTAL_LIMIT_S} s limit and was rolled back"
    except Exception as error:  # noqa: BLE001
        outcome, summary = "FAILED", f"could not rehearse: {error_line(error)}"
    seconds = round(time.monotonic() - began, 1)
    if outcome == "OK":
        print(f"REHEARSAL_OK {summary} ({seconds} s)")
        return 0
    if outcome == "SKIPPED":
        if args.mode == "apply":
            print(f"::error::REHEARSAL_SKIPPED {summary} Apply refused: nothing was applied.")
            return 2
        print(f"::notice::REHEARSAL_SKIPPED {summary}")
        return 0
    print(f"::error::REHEARSAL_FAILED {summary} ({seconds} s). Nothing was applied.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
