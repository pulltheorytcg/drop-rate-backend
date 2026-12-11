"""The daily purge of the PSA look-up cache (11 Dec 2026).

PSA allows caching its certificate data for up to 60 days, with no permanent storage. Every row of
tcg.grader_cert_cache carries an expiry no more than 60 days after it was fetched (the table refuses anything
longer), the look-up never reads an expired row, and this job deletes expired rows once a day.

Each run is recorded in tcg.catalogue_job_runs as job PSA_CACHE_PURGE, so the scheduled-job alert
(job_health.py, SCHEDULED_JOB_FAILING) opens a founder item if the purge fails two days running.
This module is deliberately separate from the look-up itself: no scanner, bench, training or picture code
reaches the grader's data.
"""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

from .access_control import require_platform_admin
from .db import user_connection

JOB = "PSA_CACHE_PURGE"
INTERVAL_SECONDS = 24 * 3600
PURGE_SQL = "select tcg.purge_grader_cert_cache()"


async def purge_pass(pool, actor: UUID) -> dict:
    """Delete expired cache rows and record the run. Raises nothing the loop must handle: failures are recorded."""
    from .catalogue_maintenance import receipt  # noqa: PLC0415 - avoids an import cycle
    status, report = "FAILED", {"at": datetime.now(timezone.utc).isoformat()}
    try:
        async with user_connection(pool, actor, f"psa-cache-purge:{uuid4()}") as connection:
            await require_platform_admin(connection)
            report["deleted"] = int(await connection.fetchval(PURGE_SQL) or 0)
        status = "COMPLETE"
    except Exception as exc:  # noqa: BLE001 - the failure is the receipt
        report["reason"] = type(exc).__name__
    await receipt(pool, actor, JOB, status, report)
    return {"status": status, **report}
