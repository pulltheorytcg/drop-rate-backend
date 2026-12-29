"""The football jobs run inside the web server, so their sums must never run on its event loop.

On 24 and 29 Dec 2026 the dry-run report did: no request was answered for up to four minutes and
the app was restarted. Each heavy step here records the thread it ran on.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

from app import football_checklist as fc
from app import football_line_hides as hides
from app import football_parallel_links as links
from app import football_prices as fp
from test_football_parallel_links import ACTOR, ReadOnly, Store, publishing, ucc_line  # noqa: F401


@pytest.fixture
def threads(monkeypatch):
    """Wrap heavy functions; ``watch`` returns {name: [ran on the event loop's thread, ...]}."""
    seen: dict[str, list[bool]] = {}

    def watch(module, *names):
        for name in names:
            real = getattr(module, name)
            seen[name] = []

            def wrapped(*args, _real=real, _name=name, **kwargs):
                seen[_name].append(threading.current_thread() is threading.main_thread())
                return _real(*args, **kwargs)
            monkeypatch.setattr(module, name, wrapped)
        return seen
    return watch


def off_loop(seen):
    assert all(seen.values()), f"never called: {[n for n, c in seen.items() if not c]}"
    assert not any(any(calls) for calls in seen.values()), f"ran on the event loop: {seen}"


def test_the_dry_run_log_runs_off_the_event_loop(monkeypatch, threads):
    monkeypatch.setenv(fc.DRY_RUN_LOG_FLAG, "true")
    seen = threads(fc, "reclassify_staged_line", "_publication_inputs", "plan_publication", "_dry_run_digest",
                   "linked_pages_sample")
    threads(links, "line_report")
    threads(hides, "dry_run")
    store = ReadOnly({"2024-25": [ucc_line()]})
    assert asyncio.run(fc.log_dry_run_job(None, ACTOR, store, force=True))["status"] == "LOGGED"
    off_loop(seen)


def test_publishing_runs_off_the_event_loop(monkeypatch, threads, publishing):  # noqa: F811
    monkeypatch.setenv(fc.PARALLEL_LINKING_FLAG, "true")
    seen = threads(fc, "reclassify_staged_line", "_publication_inputs", "plan_publication", "_lines_digest")
    threads(links, "stored_line")
    result = asyncio.run(fc.publish_staged(None, ACTOR, store=Store({"2024-25": [ucc_line()]}),
                                           object_store=object()))
    assert result["status"] == "PUBLISHED" and publishing["published"] == 1
    off_loop(seen)


def test_the_price_job_reads_its_links_off_the_event_loop(monkeypatch, threads):
    monkeypatch.setenv(fc.PARALLEL_LINKING_FLAG, "true")
    monkeypatch.delenv(hides.FLAG, raising=False)
    monkeypatch.setattr(fc, "PgStageStore", lambda *_a: Store({"2024-25": [ucc_line()]}, status={"2024-25": "PUBLISHED"}))
    seen = threads(links, "absorbed_cards")
    absorbed, hidden = asyncio.run(fp._read_time_rules(None, ACTOR))
    assert absorbed and hidden == set()
    off_loop(seen)
