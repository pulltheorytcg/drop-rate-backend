"""Read-only database reads for the price accuracy report.

Safety rules, each enforced here and tested on a real PostgreSQL fixture:
- every statement runs inside its own short ``READ ONLY`` transaction, and the
  read stops unless PostgreSQL confirms the transaction is read-only;
- every transaction sets a local statement timeout;
- rows are read in small primary-key batches (no full-table statement, no
  temporary table, no sort of a whole table), with a pause between batches;
- the only statements are the three SELECTs below.

The production database is small: the daily coverage query is not run again.
Coverage comes from the stored daily receipt and is recounted with
``coverage_summary`` so the tiers are exactly those of ``coverage_by_line``.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from .catalogue_coverage import coverage_summary
from .price_accuracy import Accumulator
from .reference_applicability import DIGITAL_REFERENCE_SQL
from .reference_asking_display import MATCHING_EVIDENCE_SQL

STATEMENT_TIMEOUT_MS = 20000
CARD_BATCH = 2000
STORAGE_BATCH = 5000
MAX_BATCH = 5000
PAUSE_SECONDS = 0.05


def _quotes(alias):
    """Only the quote fields the checks read, so a batch stays small."""
    fields = ("source", "product_id", "source_field", "price_gbp_minor", "match_basis",
              "reference_rarity", "reference_identity")
    pairs = ",".join(f"'{field}',q.value->'{field}'" for field in fields)
    return (f"(select coalesce(jsonb_agg(jsonb_build_object({pairs}) order by q.ordinality),'[]'::jsonb)"
            f" from jsonb_array_elements({alias}.quotes) with ordinality q)")


CARDS_SQL = f"""select r.provider,r.system_code,r.language,r.provider_id,r.set_id,s.name as set_name,
 r.name,r.card_number,r.finish,r.rarity,coalesce({DIGITAL_REFERENCE_SQL},false) as digital,
 p.market_value_minor as p_minor,p.pricing_updated_at as p_updated,p.checked_at as p_checked,
 p.expires_at as p_expires,case when p.provider_id is not null then {_quotes('p')} end as p_quotes,
 b.market_value_minor as b_minor,b.pricing_updated_at as b_updated,b.checked_at as b_checked,
 b.expires_at as b_expires,case when b.provider_id is not null then {_quotes('b')} end as b_quotes,
 a.estimate_minor as a_minor,a.estimate_high_minor as a_high,a.listing_count as a_listings,
 a.seller_count as a_sellers,a.observed_at as a_observed,a.checked_at as a_checked,
 a.expires_at as a_expires,a.method_version as a_method,a.currency as a_currency,
 a.reference_identity as a_identity,
 case when a.provider_id is not null then jsonb_build_object(
   'source',a.evidence->'source','shipping_basis',a.evidence->'shipping_basis',
   'shipping_context',a.evidence->'shipping_context','condition',a.evidence->'condition',
   'finish',a.evidence->'finish','matching_reference_evidence',a.evidence->'matching_reference_evidence',
   'reference_group_count',a.evidence->'reference_group_count') end as a_evidence,
 case when a.provider_id is not null then {MATCHING_EVIDENCE_SQL} end as current_matching_evidence
from tcg.reference_cards r
left join tcg.reference_sets s using(provider,system_code,language,set_id)
left join tcg.reference_market_prices p
 on (p.provider,p.system_code,p.language,p.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
left join tcg.reference_catalogue_prices b
 on (b.provider,b.system_code,b.language,b.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
left join tcg.reference_asking_prices a
 on (a.provider,a.system_code,a.language,a.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
where (r.provider,r.system_code,r.language,r.provider_id)>($1,$2,$3,$4)
order by r.provider,r.system_code,r.language,r.provider_id limit $5"""

STORAGE_SQL = """select reference_key,system_code,cardmarket_product_id,market_value_minor,
 quotes->0->>'source_field' as source_field,quotes->0->>'finish' as finish,observed_at,checked_at,expires_at
from tcg.r2_first_cardmarket_guides where reference_key>$1 order by reference_key limit $2"""

RECEIPT_SQL = """select started_at,report->'items' as items,report->'catalogue' as catalogue
from tcg.catalogue_job_runs where job='CATALOGUE_COVERAGE' and status='COMPLETE'
order by started_at desc limit 1"""

STATEMENTS = (CARDS_SQL, STORAGE_SQL, RECEIPT_SQL)


class NotReadOnly(RuntimeError):
    """PostgreSQL did not confirm a read-only transaction; nothing was read."""


class NothingVisible(RuntimeError):
    """No reference card could be read: wrong database, or row security hid them."""


@asynccontextmanager
async def read_only(connection, *, actor=None, timeout_ms=STATEMENT_TIMEOUT_MS):
    """One short READ ONLY transaction with its own statement timeout."""
    async with connection.transaction(readonly=True):
        if await connection.fetchval("show transaction_read_only") != "on":
            raise NotReadOnly("READ ONLY transaction not enforced")
        await connection.execute("select set_config('statement_timeout',$1,true)", str(int(timeout_ms)))
        if actor:
            # Transaction-local setting the row-security policies read; it stores nothing.
            await connection.execute("select set_config('tcg.user_id',$1,true)", str(actor))
        yield connection


def _batch(size, default):
    size = default if size is None else int(size)
    if not 1 <= size <= MAX_BATCH:
        raise ValueError(f"Batch size must be between 1 and {MAX_BATCH}")
    return size


async def read_cards(connection, *, actor=None, batch=None, pause=PAUSE_SECONDS):
    """Reference cards with their stored prices, one primary-key batch at a time."""
    size, after = _batch(batch, CARD_BATCH), ("", "", "", "")
    while True:
        async with read_only(connection, actor=actor):
            rows = await connection.fetch(CARDS_SQL, *after, size)
        if rows:
            yield rows
        if len(rows) < size:
            return
        after = tuple(rows[-1][key] for key in ("provider", "system_code", "language", "provider_id"))
        await asyncio.sleep(pause)


async def read_storage_guides(connection, *, actor=None, batch=None, pause=PAUSE_SECONDS):
    """Cardmarket guides of the storage-file games, one primary-key batch at a time."""
    size, after = _batch(batch, STORAGE_BATCH), ""
    while True:
        async with read_only(connection, actor=actor):
            rows = await connection.fetch(STORAGE_SQL, after, size)
        if rows:
            yield rows
        if len(rows) < size:
            return
        after = rows[-1]["reference_key"]
        await asyncio.sleep(pause)


async def read_coverage(connection, *, actor=None):
    """The latest daily coverage receipt, recounted by ``coverage_summary``."""
    async with read_only(connection, actor=actor):
        row = await connection.fetchrow(RECEIPT_SQL)
    if row is None or not isinstance(row["items"], list):
        return {"status": "NOT_MEASURED",
                "reason": "No completed CATALOGUE_COVERAGE receipt is visible to this database role."}
    catalogue = row["catalogue"] if isinstance(row["catalogue"], dict) else None
    return {"status": "MEASURED", "source": "CATALOGUE_COVERAGE_RECEIPT",
            "receipt_started_at": row["started_at"].isoformat(),
            "by_line": coverage_summary(row["items"], catalogue)["by_line"]}


async def collect(connection, *, now, actor=None, batch=None, pause=PAUSE_SECONDS, seed=None):
    """Read everything and return the finished report (a plain dict)."""
    accumulator = Accumulator(now)
    async for rows in read_cards(connection, actor=actor, batch=batch, pause=pause):
        accumulator.add_cards(rows)
    if not accumulator.cards:
        raise NothingVisible(
            "No reference cards were visible. Check the database, and that the role may read "
            "tcg.reference_cards (set PRICE_ACCURACY_ACTOR_USER_ID for a row-security role).")
    async for rows in read_storage_guides(connection, actor=actor, batch=batch, pause=pause):
        accumulator.add_storage(rows)
    if not accumulator.storage and not any(
            card["checks"] or card["asking"] for card in accumulator.cards):
        # Cards without a single stored price: row security hid the price tables.
        raise NothingVisible(
            "Reference cards were visible but no stored price was. The role cannot read the price "
            "tables (set PRICE_ACCURACY_ACTOR_USER_ID for a row-security role).")
    coverage = await read_coverage(connection, actor=actor)
    options = {} if seed is None else {"seed": seed}
    return accumulator.report(coverage, **options)
