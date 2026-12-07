"""A confirmed scan fills a held card's blank language (7 Dec 2026): blanks only, through the audited
function, never on a disagreement; dry run unless switched on; hourly; capped."""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import scan_language_fill as fill

ROOT = Path(__file__).resolve().parents[1]
SQL = (ROOT / "database/migrations/20261207170000_scan_language_fill.sql").read_text(encoding="utf-8")
BODY = "\n".join(line for line in SQL.splitlines() if not line.lstrip().startswith("--"))
NOW = datetime(2026, 12, 7, 15, tzinfo=timezone.utc)


def test_function_is_admin_only_and_writes_only_through_the_blank_language_function():
    assert "if not tcg.is_platform_admin() then" in BODY
    assert "security definer" in BODY and "set search_path to ''" in BODY
    assert not re.search(r"\b(insert|update|delete|truncate)\b", BODY, re.I), "no direct writes"
    assert BODY.count("tcg.set_legacy_card_language(") == 1
    assert "if v_card.decision = 'FILL' and p_apply and v_filled < p_limit then" in BODY
    assert "'rule', 'SCAN_CONFIRMED_PRINTING_20261207'" in BODY
    assert "revoke all on function tcg.scan_language_fill(boolean, integer) from public" in BODY
    assert "p_limit < 1 or p_limit > 200" in BODY


def test_only_confirmed_held_blank_cards_and_disagreements_are_never_filled():
    assert "p.language is null" in BODY and "p.product_type = 'CARD'" in BODY
    assert "f.outcome in ('CONFIRMED_TOP', 'CORRECTED_TO_CANDIDATE', 'CORRECTED_BY_SEARCH')" in BODY
    assert "g.supersedes_feedback_id = f.id" in BODY, "a superseded answer never counts"
    assert "i.owner_id = run.owner_id and i.status not in ('WITHDRAWN', 'SOLD')" in BODY, "the scanning seller holds a copy"
    # Exactly one library language for every scanned printing, and nothing we hold disagrees.
    order = ["'NOT_IN_LIBRARY'", "'PRINTING_IN_SEVERAL_LANGUAGES'", "'SCANS_DISAGREE'",
             "'DISAGREES_WITH_SCAN_READING'", "'DISAGREES_WITH_ITEM_LANGUAGE'", "else 'FILL'"]
    positions = [BODY.index(word) for word in order]
    assert positions == sorted(positions), "FILL only after every refusal"


class Connection:
    def __init__(self, report):
        self.report, self.calls = report, []

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        return json.dumps(self.report)


def factory(connection):
    @asynccontextmanager
    async def open_(pool, actor, request_id):
        assert request_id.startswith("scan-language-")
        yield connection
    return open_


REPORT = {"apply": False, "filled": 0, "counts": {"FILL": 1, "DISAGREES_WITH_SCAN_READING": 3},
          "cards": [{"catalogue_id": "a", "decision": "FILL", "language": "Japanese"},
                    {"catalogue_id": "b", "decision": "DISAGREES_WITH_SCAN_READING", "language": "Japanese",
                     "scan_reads": ["korean"], "item_languages": None, "printings": ["TCGdex:M4-064"]}]}


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(fill, "_last_run", None)
    monkeypatch.delenv(fill.SETTING, raising=False)


def test_dry_run_by_default_and_disagreements_are_logged(caplog):
    connection = Connection(REPORT)
    with caplog.at_level("WARNING"):
        summary = run(fill.scan_language_pass(None, "actor", now=NOW, connection_factory=factory(connection)))
    assert connection.calls == [(fill.FILL_SQL, (False, fill.CAP))], "dry run unless switched on"
    assert summary["disagreements"] == [{"catalogue_id": "b", "decision": "DISAGREES_WITH_SCAN_READING",
                                         "language": "Japanese", "scan_reads": ["korean"],
                                         "item_languages": None, "printings": ["TCGdex:M4-064"]}]
    assert "SCAN_LANGUAGE_FILL" in caplog.text


def test_switched_on_applies_capped_and_runs_at_most_hourly(monkeypatch):
    monkeypatch.setenv(fill.SETTING, "true")
    connection = Connection({**REPORT, "apply": True, "filled": 1})
    first = run(fill.scan_language_pass(None, "actor", now=NOW, connection_factory=factory(connection)))
    assert connection.calls == [(fill.FILL_SQL, (True, 50))] and first["filled"] == 1
    assert run(fill.scan_language_pass(None, "actor", now=NOW + timedelta(minutes=30),
                                       connection_factory=factory(connection))) is None
    run(fill.scan_language_pass(None, "actor", now=NOW + timedelta(hours=1), connection_factory=factory(connection)))
    assert len(connection.calls) == 2


def test_maintenance_loop_calls_it_without_stopping_the_feeds():
    source = (ROOT / "backend/app/catalogue_maintenance.py").read_text(encoding="utf-8")
    assert "await scan_language_pass(pool,actor,now=now)" in source
    assert "log.error('SCAN_LANGUAGE_FILL_FAILED %s',type(exc).__name__)" in source
