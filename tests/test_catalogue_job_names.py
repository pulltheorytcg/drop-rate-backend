"""Every job name the code writes to tcg.catalogue_job_runs is accepted by catalogue_job_runs_job_check.

Found live on 15 Dec 2026: LIBRARY_COVERAGE (since 12 Dec) and PSA_CACHE_PURGE (since 11 Dec) failed
every run with CheckViolationError because their names were never added to the constraint. The failure
was in the receipt itself, so the scheduled-job watch (job_health.py), which reads these receipts, never
saw it. The constraint is read from the latest migration that defines it; the names from the code.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
MIGRATIONS = ROOT / "database" / "migrations"

RECEIPT_CALL = re.compile(r"\breceipt\(\s*pool\s*,\s*actor\s*,\s*(?:(['\"])([A-Za-z0-9_]+)\1|([A-Za-z_][A-Za-z0-9_]*))")


def constraint_names() -> set[str]:
    defining = [p for p in sorted(MIGRATIONS.glob("*.sql"))
                if re.search(r"add\s+constraint\s+catalogue_job_runs_job_check", p.read_text(encoding="utf-8"), re.I)]
    sql = defining[-1].read_text(encoding="utf-8")
    body = sql[re.search(r"add\s+constraint\s+catalogue_job_runs_job_check", sql, re.I).end():]
    body = body[:body.index(";")]
    return set(re.findall(r"'([A-Z0-9_]+)'", body))


def _constant(module: str, name: str) -> str | None:
    """A module-level NAME = 'X', or NAME imported as `JOB as NAME` from another module."""
    source = (APP / module).read_text(encoding="utf-8")
    literal = re.search(rf"^{name}\s*=\s*(['\"])([A-Za-z0-9_]+)\1", source, re.M)
    if literal:
        return literal.group(2)
    imported = re.search(rf"from\s+\.(\w+)\s+import\s*\(?(?:(?!\bfrom\b)[^)])*?\b(\w+)\s+as\s+{name}\b", source, re.S)
    if imported:
        return _constant(imported.group(1) + ".py", imported.group(2))
    return None


def written_names() -> dict[str, str]:
    """job name -> where. Calls of catalogue_maintenance.receipt(pool, actor, job, ...), and modules that
    insert into tcg.catalogue_job_runs with their own JOB constant."""
    names: dict[str, str] = {}
    for path in sorted(APP.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        for match in RECEIPT_CALL.finditer(source):
            if source[max(0, match.start() - 4):match.start()] == "def ":
                continue  # the definition of receipt itself
            name = match.group(2) or _constant(path.name, match.group(3))
            assert name, f"{path.name}: cannot resolve the job name {match.group(3)!r}"
            names.setdefault(name, path.name)
        if re.search(r"insert\s+into\s+tcg\.catalogue_job_runs", source, re.I) and path.name != "catalogue_maintenance.py":
            job = _constant(path.name, "JOB")
            assert job, f"{path.name} writes tcg.catalogue_job_runs without a JOB constant"
            names.setdefault(job, path.name)
    return names


def test_every_job_name_written_is_accepted_by_the_constraint():
    missing = {name: where for name, where in written_names().items() if name not in constraint_names()}
    assert not missing, f"add these job names to catalogue_job_runs_job_check: {missing}"


def test_the_scan_finds_the_writers():
    names = written_names()
    for expected in ("SHOPIFY_SYNC", "REFERENCE_PRICES", "CARDMARKET_VALUES", "CARDTRADER_EXPANSION_GUIDES",
                     "DROP_RATE_DAILY_MODEL", "ONE_PIECE_OFFICIAL_BASE_GUIDES", "CARDTRADER_SOURCE_PREFLIGHT",
                     "LIBRARY_COVERAGE", "PSA_CACHE_PURGE"):
        assert expected in names, expected


def test_the_new_constraint_keeps_every_earlier_name():
    earlier = (MIGRATIONS / "20261114100000_cardtrader_source_preflight_job.sql").read_text(encoding="utf-8")
    before = set(re.findall(r"'([A-Z0-9_]+)'", earlier[earlier.index("add constraint"):]))
    after = constraint_names()
    # Later migrations may only add names (19 Dec 2026: PRICE_HISTORY_BACKFILL).
    assert before <= after and after - before == {"LIBRARY_COVERAGE", "PSA_CACHE_PURGE", "PRICE_HISTORY_BACKFILL"}
    for name in ("20261215170000_catalogue_job_run_names.sql", "20261219210000_price_history_points.sql"):
        sql = (MIGRATIONS / name).read_text(encoding="utf-8").lower()
        assert sql.index("\nbegin;") < sql.index("drop constraint") < sql.index("add constraint") < sql.rindex("commit;")


def test_the_price_history_job_name_is_found_and_accepted():
    assert written_names().get("PRICE_HISTORY_BACKFILL") == "price_history_reader.py"
    assert "PRICE_HISTORY_BACKFILL" in constraint_names()


def test_the_job_watch_names_the_two_jobs():
    from app.job_health import plain_name
    assert plain_name("LIBRARY_COVERAGE") != "LIBRARY_COVERAGE"
    assert plain_name("PSA_CACHE_PURGE") != "PSA_CACHE_PURGE"
