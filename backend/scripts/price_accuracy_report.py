"""Read-only price accuracy report: one Markdown file and one JSON file.

    PYTHONPATH=backend python backend/scripts/price_accuracy_report.py

Needs TCG_DATABASE_URL. Reads only; writes two files and nothing in the
database. Score a filled-in hand-check sample (no database needed) with:

    PYTHONPATH=backend python backend/scripts/price_accuracy_report.py --score FILE.md

See docs/PRICE_ACCURACY_REPORT.md.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import asyncpg

from app.db import _init_connection
from app.price_accuracy import DEFAULT_SEED, headline_json, score_sample
from app.price_accuracy_markdown import parse_sample, render_markdown
from app.price_accuracy_reader import (
    PAUSE_SECONDS, STATEMENT_TIMEOUT_MS, NothingVisible, NotReadOnly, collect)

APPLICATION_NAME = "drop-rate-price-accuracy-readonly"


async def connect(dsn):
    connection = await asyncpg.connect(
        dsn=dsn, timeout=15, command_timeout=STATEMENT_TIMEOUT_MS / 1000 + 5,
        # No prepared-statement cache: safe through a connection pooler.
        statement_cache_size=0,
        server_settings={
            "application_name": APPLICATION_NAME,
            "default_transaction_read_only": "on",
            "statement_timeout": str(STATEMENT_TIMEOUT_MS),
            "idle_in_transaction_session_timeout": "30000",
        },
    )
    await _init_connection(connection)
    return connection


async def build(dsn, *, now, actor=None, batch=None, seed=DEFAULT_SEED, pause=PAUSE_SECONDS):
    connection = await connect(dsn)
    try:
        return await collect(connection, now=now, actor=actor, batch=batch, seed=seed, pause=pause)
    finally:
        await connection.close()


def write_report(report, out_dir, name=None):
    """Write ``PRICE_ACCURACY_<date>.md`` and ``.json``; returns both paths."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = out_dir / (name or "PRICE_ACCURACY_" + report["generated_at"][:10].replace("-", ""))
    markdown, summary = stem.with_suffix(".md"), stem.with_suffix(".json")
    markdown.write_text(render_markdown(report), encoding="utf-8")
    summary.write_text(json.dumps(headline_json(report), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return markdown, summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out-dir", type=Path, default=Path("docs"),
                        help="Where the two files are written (default: docs)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="Hand-check sample seed")
    parser.add_argument("--batch-size", type=int, default=None, help="Rows per read (at most 5000)")
    parser.add_argument("--score", type=Path, default=None,
                        help="Score the filled-in hand-check table of this Markdown report and exit")
    args = parser.parse_args(argv)
    if args.score:
        print(json.dumps(score_sample(parse_sample(args.score.read_text(encoding="utf-8"))), indent=2))
        return 0
    dsn = os.getenv("TCG_DATABASE_URL", "").strip()
    if not dsn:
        print("TCG_DATABASE_URL is required", file=sys.stderr)
        return 2
    actor = os.getenv("PRICE_ACCURACY_ACTOR_USER_ID", "").strip() or None
    if actor:
        actor = str(UUID(actor))
    try:
        report = asyncio.run(build(dsn, now=datetime.now(timezone.utc), actor=actor,
                                   batch=args.batch_size, seed=args.seed))
    except Exception as exc:
        # Never echo the exception text of a connection failure: it can hold the DSN.
        print(json.dumps({"event": "PRICE_ACCURACY_REPORT_FAILED", "error_code": type(exc).__name__,
                          "sqlstate": getattr(exc, "sqlstate", None),
                          "detail": str(exc) if isinstance(exc, (NotReadOnly, NothingVisible)) else None}),
              file=sys.stderr)
        return 1
    markdown, summary = write_report(report, args.out_dir)
    print(json.dumps({"event": "PRICE_ACCURACY_REPORT_WRITTEN", "markdown": str(markdown),
                      "json": str(summary), "headline": report["headline"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
