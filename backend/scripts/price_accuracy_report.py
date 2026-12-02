"""Read-only price accuracy report: one Markdown file and one JSON file.

    PYTHONPATH=backend python backend/scripts/price_accuracy_report.py --out-dir DIR

Needs TCG_DATABASE_URL, and --out-dir (or PRICE_ACCURACY_OUT_DIR): a folder
outside this public repository. A folder inside the git work tree is refused
unless git ignores the report files there. Reads only; writes two files and
nothing in the database. Score a filled-in hand-check sample (no database needed) with:

    PYTHONPATH=backend python backend/scripts/price_accuracy_report.py --score FILE.md

See docs/PRICE_ACCURACY_REPORT.md.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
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


class UnsafeOutputDir(RuntimeError):
    """The report would land in the git work tree where git would commit it."""


def _work_tree(path):
    """The git work tree holding ``path`` (``.git`` is a folder or, in a worktree, a file), else None."""
    for folder in (path, *path.parents):
        if (folder / ".git").exists():
            return folder
    return None


def check_out_path(path):
    """Refuse a report file inside a git work tree unless git ignores it.

    The repository is public and a report built from the live database holds
    production prices. Fails closed: if git cannot answer, nothing is written.
    """
    path = Path(path).resolve()
    root = _work_tree(path.parent)
    if root is None:
        return
    try:
        answer = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", "--no-index", "--",
                                 str(path.relative_to(root))], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise UnsafeOutputDir(f"{path} is inside a git work tree and git could not confirm it is ignored") from exc
    if answer.returncode != 0:
        raise UnsafeOutputDir(f"{path} is inside the git work tree {root} and is not git-ignored. "
                              "Write the report to a folder outside the repository.")


def report_paths(report, out_dir, name=None):
    stem = Path(out_dir) / (name or "PRICE_ACCURACY_" + report["generated_at"][:10].replace("-", ""))
    return stem.with_suffix(".md"), stem.with_suffix(".json")


def write_report(report, out_dir, name=None):
    """Write ``PRICE_ACCURACY_<date>.md`` and ``.json``; returns both paths.

    Only the made-up fixture report (the committed format example) may be
    written to a tracked path; any other report is checked by ``check_out_path``.
    """
    markdown, summary = report_paths(report, out_dir, name)
    if report.get("data_source") != "FIXTURE":
        for path in (markdown, summary):
            check_out_path(path)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    markdown.write_text(render_markdown(report), encoding="utf-8")
    summary.write_text(json.dumps(headline_json(report), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return markdown, summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out-dir", type=Path, default=None,
                        help="Folder for the two files, outside the repository "
                             "(or set PRICE_ACCURACY_OUT_DIR; there is no default)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="Hand-check sample seed")
    parser.add_argument("--batch-size", type=int, default=None, help="Rows per read (at most 5000)")
    parser.add_argument("--score", type=Path, default=None,
                        help="Score the filled-in hand-check table of this Markdown report and exit")
    args = parser.parse_args(argv)
    if args.score:
        print(json.dumps(score_sample(parse_sample(args.score.read_text(encoding="utf-8"))), indent=2))
        return 0
    out_dir = args.out_dir or (Path(os.environ["PRICE_ACCURACY_OUT_DIR"].strip())
                               if os.getenv("PRICE_ACCURACY_OUT_DIR", "").strip() else None)
    if out_dir is None:
        print("--out-dir or PRICE_ACCURACY_OUT_DIR is required: a folder outside the repository", file=sys.stderr)
        return 2
    try:
        # Checked before any database read, with the name the report will get.
        for path in report_paths({"generated_at": datetime.now(timezone.utc).isoformat()}, out_dir):
            check_out_path(path)
    except UnsafeOutputDir as exc:
        print(str(exc), file=sys.stderr)
        return 2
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
    try:
        markdown, summary = write_report(report, out_dir)
    except UnsafeOutputDir as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps({"event": "PRICE_ACCURACY_REPORT_WRITTEN", "markdown": str(markdown),
                      "json": str(summary), "headline": report["headline"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
