"""One reservation path for eBay Browse callers outside the asking collector.

The asking collector and the graded job charge ``tcg.reference_asking_runs``
through their own run rows. Every other caller (book listings, the market
adapter, the provider probes) reserves here: one call is one finished run
row of the caller's own kind (``report.job``), committed before the HTTP
request is made. A caller that cannot reserve makes no request.

Nothing here changes the daily ceiling: the application check below uses the
collector's ``MAX_DAILY`` and the database trigger enforces the same number.
"""
import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

from . import ebay_shares
from .access_control import require_platform_admin
from .database_capacity import check_database_capacity
from .db import acquire_connection
from .ebay_budget import held_back
from .reference_asking_backfill import MAX_DAILY

BOOK_JOB = "BOOK_LISTING_CONTEXT_V1"
MARKET_ADAPTER_JOB = "MARKET_ADAPTER_ACTIVE_V1"
PROVIDER_PROBE_JOB = "PROVIDER_PROBE_V1"
UK_EU_PROBE_JOB = "UK_EU_MARKET_PROBE_V1"
BOOK_ASKING_JOB = "BOOK_ASKING_PRICE_V1"
JOBS = frozenset({BOOK_JOB, MARKET_ADAPTER_JOB, PROVIDER_PROBE_JOB, UK_EU_PROBE_JOB, BOOK_ASKING_JOB})
# Lead decision (6 Dec 2026): the new price lines (comics and manga, then Naruto, sports, figures)
# share at most 500 Browse calls a day, so the Pokemon / One Piece / Dragon Ball refresh keeps the rest.
NEW_LINE_JOBS = frozenset({BOOK_ASKING_JOB})
NEW_LINE_DAILY_CAP = 500
NEW_LINES_USED_TODAY_SQL = """select coalesce(sum(requests),0)::integer from tcg.reference_asking_runs
 where budget_day=(clock_timestamp() at time zone 'UTC')::date and report->>'job' = any($1::text[])"""

USED_TODAY_SQL = """select coalesce(sum(requests),0)::integer from tcg.reference_asking_runs
 where budget_day=(clock_timestamp() at time zone 'UTC')::date"""
OPEN_SQL = "insert into tcg.reference_asking_runs(id,actor_user_id,report) values($1,$2,$3::jsonb)"
RESERVE_SQL = "select tcg.reserve_reference_asking_request($1)"
CLOSE_SQL = """update tcg.reference_asking_runs set status='COMPLETE',finished_at=clock_timestamp()
 where id=$1 and status='RUNNING'"""

_registered = {"pool": None}


class LedgerRefused(RuntimeError):
    """The call was not reserved, so it must not be made."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def use_pool(pool):
    """The application's database pool, set once at startup (None at shutdown)."""
    _registered["pool"] = pool


async def reserve_on(connection, actor, job, *, now=None):
    """Charge one Browse call to today's ledger. Returns the run row's id.

    The row is opened, charged and closed in one transaction that commits
    before this returns, so a refused or failed reservation leaves nothing
    behind and a made call is always on the ledger, even if it then fails.
    """
    if job not in JOBS:
        raise LedgerRefused("UNKNOWN_LEDGER_JOB")
    try:
        actor = UUID(str(actor))
    except (TypeError, ValueError):
        raise LedgerRefused("LEDGER_NOT_CONFIGURED") from None
    now = now or datetime.now(timezone.utc)
    run_id = uuid4()
    try:
        async with connection.transaction():
            await connection.execute("select set_config('tcg.user_id',$1,true)", str(actor))
            await connection.execute("select set_config('tcg.request_id',$1,true)", "ebay-ledger-" + str(run_id))
            await require_platform_admin(connection)
            remaining = MAX_DAILY - int(await connection.fetchval(USED_TODAY_SQL))
            if remaining < 1:
                raise LedgerRefused("DAILY_BROWSE_BUDGET_EXHAUSTED")
            if job in NEW_LINE_JOBS and int(await connection.fetchval(
                    NEW_LINES_USED_TODAY_SQL, sorted(NEW_LINE_JOBS))) >= NEW_LINE_DAILY_CAP:
                raise LedgerRefused("NEW_LINES_DAILY_CAP")
            # Fair shares on (ebay_shares): the jobs counted as OTHER keep to their minimum in eBay's
            # window (the last 08:00 UTC); a counter that cannot be read refuses the call.
            if ebay_shares.enabled() and ebay_shares.consumer_of(job) == ebay_shares.OTHER:
                try:
                    usage = await ebay_shares.read_usage(connection, ebay_shares.other_window_start(now))
                except ebay_shares.ShareRefused:
                    raise LedgerRefused("SHARE_COUNTER_UNREADABLE") from None
                if ebay_shares.other_left(usage) < 1:
                    raise LedgerRefused("SHARE_USED")
            # Calls held for the asked-for claim are not for these callers.
            if remaining - held_back(remaining, now) < 1:
                raise LedgerRefused("HELD_FOR_ASKED_FOR")
            state = await check_database_capacity(connection)
            if not state.refresh_allowed:
                raise LedgerRefused(state.reason)
            await connection.execute(OPEN_SQL, run_id, actor,
                                     json.dumps({"version": 1, "job": job, "requests": 1}))
            if await connection.fetchval(RESERVE_SQL, run_id) != 1:
                raise LedgerRefused("LEDGER_RESERVATION_FAILED")
            await connection.execute(CLOSE_SQL, run_id)
    except LedgerRefused:
        raise
    except Exception as exc:  # the trigger, permissions or the database: all fail closed
        raise LedgerRefused("LEDGER_UNAVAILABLE") from exc
    return run_id


def ledger_hook(job, actor, *, pool=None, connection=None, clock=None):
    """An awaitable for ``EbayOfficialClient(before_browse_request=...)``.

    It reserves on ``connection`` when one is given, else on a connection from
    ``pool`` or the pool registered with ``use_pool``. With no actor or no
    database it refuses, so the client makes no request.
    """
    async def reserve():
        now = clock() if clock else None
        if not actor:
            raise LedgerRefused("LEDGER_NOT_CONFIGURED")
        if connection is not None:
            return await reserve_on(connection, actor, job, now=now)
        source = pool if pool is not None else _registered["pool"]
        if source is None:
            raise LedgerRefused("LEDGER_NOT_CONFIGURED")
        try:
            async with acquire_connection(source) as acquired:
                return await reserve_on(acquired, actor, job, now=now)
        except LedgerRefused:
            raise
        except Exception as exc:
            raise LedgerRefused("LEDGER_UNAVAILABLE") from exc
    return reserve
