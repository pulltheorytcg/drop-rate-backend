"""eBay fee recording: reading eBay's figure, safe defaults, and what the seller ends up with.

The database behaviour (once-only rows, races, release) is proved on real
PostgreSQL in tests/ebay_fee_recording_postgres.py.
"""
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import ebay_fees
from app.ebay_fees import fee_source_key, read_order_fee
from app.ebay_sales import _ebay_listing_price
from app.ebay_sell_client import REQUIRED_SELLER_SCOPES
from app.finance import allocate_minor
from app.settings import Settings

ROOT = Path(__file__).parents[1]
APP = ROOT / "backend" / "app"
MIGRATION = ROOT / "database" / "migrations" / "20261202120000_ebay_restore_fee_cover_price.sql"


def order(**changes):
    base = {"orderId": "12-34567-89012", "orderPaymentStatus": "PAID",
            "totalMarketplaceFee": {"value": "1.40", "currency": "GBP"}}
    base.update(changes)
    return base


def test_reads_the_order_total_fee_in_pence():
    fee = read_order_fee(order())
    assert (fee.status, fee.amount_minor) == ("KNOWN", 140)
    assert read_order_fee(order(totalMarketplaceFee={"value": "0.925", "currency": "GBP"})).amount_minor == 93
    assert read_order_fee(order(cancelStatus={"cancelState": "NONE_REQUESTED"})).status == "KNOWN"


@pytest.mark.parametrize("changes", [
    {"totalMarketplaceFee": None},
    {"totalMarketplaceFee": {"currency": "GBP"}},
    {"totalMarketplaceFee": {"value": "0.00", "currency": "GBP"}},
    {"orderPaymentStatus": "PENDING"},
    {"orderPaymentStatus": None},
])
def test_a_fee_ebay_has_not_worked_out_yet_waits(changes):
    fee = read_order_fee(order(**changes))
    assert (fee.status, fee.amount_minor) == ("WAITING", None)


@pytest.mark.parametrize("changes", [
    {"orderPaymentStatus": "FULLY_REFUNDED"},
    {"orderPaymentStatus": "FAILED"},
    {"cancelStatus": {"cancelState": "CANCELED"}},
    {"cancelStatus": {"cancelState": "IN_PROGRESS"}},
    {"totalMarketplaceFee": {"value": "1.40", "currency": "USD"}},
    {"totalMarketplaceFee": {"value": "1.40"}},
    {"totalMarketplaceFee": {"value": "-0.10", "currency": "GBP"}},
    {"totalMarketplaceFee": {"value": "NaN", "currency": "GBP"}},
    {"totalMarketplaceFee": {"value": "one pound", "currency": "GBP"}},
])
def test_anything_unusual_is_left_for_a_person(changes):
    fee = read_order_fee(order(**changes))
    assert (fee.status, fee.amount_minor) == ("REVIEW", None)


def test_a_part_refunded_order_still_gets_the_fee_ebay_reports():
    # PR #1216 review: a part refund before the fee was recorded must not leave
    # the fee unrecorded forever (the line could then never be released).
    fee = read_order_fee(order(orderPaymentStatus="PARTIALLY_REFUNDED"))
    assert fee.status == "KNOWN" and fee.amount_minor


def test_non_object_responses_fail_closed():
    for bad in (None, [], "order", 5):
        assert read_order_fee(bad).status == "REVIEW"


def test_source_key_is_one_per_ebay_line():
    assert fee_source_key("12-3", "999") == "ebay-fee:12-3:999"
    assert fee_source_key("12-3", "999") != fee_source_key("12-3", "998")


def test_no_new_ebay_consent_is_requested():
    # The fee comes from getOrder, which the granted fulfillment scope covers.
    assert not any("finances" in scope for scope in REQUIRED_SELLER_SCOPES)
    assert "https://api.ebay.com/oauth/api_scope/sell.fulfillment" in REQUIRED_SELLER_SCOPES
    source = (APP / "ebay_fees.py").read_text(encoding="utf-8")
    assert "/sell/finances" not in source and "apiz.ebay.com" not in source


def test_recording_is_off_until_the_owner_switches_it_on(monkeypatch):
    for name, value in (("TCG_DATABASE_URL", "postgresql://example"),
                        ("TCG_AUTH_ISSUER", "https://example.test/auth/v1"),
                        ("TCG_AUTH_AUDIENCE", "authenticated"),
                        ("TCG_SUPABASE_PUBLISHABLE_KEY", "sb_publishable_test")):
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("TCG_EBAY_FEE_RECORDING_ENABLED", raising=False)
    assert Settings.from_env().ebay_fee_recording_enabled is False
    monkeypatch.setenv("TCG_EBAY_FEE_RECORDING_ENABLED", "true")
    assert Settings.from_env().ebay_fee_recording_enabled is True
    off = SimpleNamespace(ebay_fee_recording_enabled=False, catalogue_maintenance_actor_user_id="x")
    assert ebay_fees._system_actor(off) is None
    no_actor = SimpleNamespace(ebay_fee_recording_enabled=True, catalogue_maintenance_actor_user_id=None)
    assert ebay_fees._system_actor(no_actor) is None


def test_wiring_and_write_boundaries():
    fees = (APP / "ebay_fees.py").read_text(encoding="utf-8")
    sales = (APP / "ebay_sales.py").read_text(encoding="utf-8")
    loop = (APP / "funds_release.py").read_text(encoding="utf-8")
    # Only ever inserts: ledger rows are never updated or deleted, and the fee type is the existing one.
    assert "update tcg.financial_ledger_entries" not in fees and "delete from" not in fees.lower()
    assert "'PLATFORM_FEE'" in fees and "on conflict(source_key) do nothing" in fees
    assert "require_platform_admin(connection)" in fees
    assert 'confirm: Literal["RECORD_EBAY_FEES"]' in fees
    # The sale-time hook runs after the notification is settled and cannot fail it.
    handler = sales[sales.index("async def ebay_order_notification("):]
    assert handler.index("set status='PROCESSED'") < handler.index("record_fee_after_notification(")
    hook = fees[fees.index("async def record_fee_after_notification("):fees.index("class EbayFeeBackfillApply")]
    assert "except Exception" in hook
    assert '("EBAY_FEES", run_ebay_fee_pass)' in loop
    assert loop.index('"EBAY_FEES"') < loop.index('"FUNDS_RELEASE"')


def test_restore_migration_only_replaces_one_function():
    sql = MIGRATION.read_text(encoding="utf-8").lower()
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    assert body.count("create or replace function tcg.ebay_restore_ready(") == 1
    for forbidden in ("drop ", "alter table", "delete ", "truncate", "update tcg.", "insert into",
                      "disable row level security"):
        assert forbidden not in body, forbidden
    assert "listed_price_minor" not in body
    assert "revoke all on function tcg.ebay_restore_ready(uuid) from public,anon,authenticated" in body
    assert "rollback:" in sql


# --- What the card's owner ends up with -------------------------------------------------
#
# Fee rule used to set eBay prices (settings defaults; buyer pays 2.90 postage):
# 11.25% of item + postage, 30p per order (40p above a 10.00 order), 30p listing.

RULE = SimpleNamespace(
    ebay_price_markup_bps=0, ebay_fee_cover_enabled=True, ebay_fee_variable_bps=1125,
    ebay_per_order_fee_minor=30, ebay_per_order_fee_large_minor=40,
    ebay_per_order_fee_threshold_minor=1000, ebay_listing_fee_minor=30,
    ebay_standard_shipping_minor=290,
)


def pence(value) -> int:
    return int(Decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def commission(net_sale: int, bps: int) -> int:
    """tcg.calculate_commission_minor: round(net sale x rate)."""
    return pence(Decimal(net_sale) * bps / 10_000)


def expected_order_fee(price: int) -> int:
    """The fee eBay is expected to take from the order under the pricing rule (not the listing fee)."""
    total = price + RULE.ebay_standard_shipping_minor
    per_order = (RULE.ebay_per_order_fee_minor if total <= RULE.ebay_per_order_fee_threshold_minor
                 else RULE.ebay_per_order_fee_large_minor)
    return pence(Decimal(total) * RULE.ebay_fee_variable_bps / 10_000) + per_order


@pytest.mark.parametrize("store,ebay_price,fee,seller_ebay,seller_shop,founder_ebay", [
    # store, eBay price, eBay fee, 10% seller on eBay, 10% seller on Shopify*, founder on eBay
    (137, 259, 92, 141, 123, 167),
    (521, 692, 140, 483, 469, 552),
    (6000, 6877, 846, 5343, 5400, 6031),
])
def test_worked_examples_net_to_the_owner(store, ebay_price, fee, seller_ebay, seller_shop, founder_ebay):
    """Sale - commission - eBay fee, before postage. *Shopify column is before Shopify's payment fee.

    Two things differ from a Shopify sale at the store price, and neither is changed here:
    * commission is 10% of the eBay price (higher than the store price), so a seller keeps a
      little more than on Shopify on cheap cards and less on dear ones (60.00 card: 57p less);
    * the 30p listing allowance in the eBay price is not part of the order fee (eBay bills
      listing fees monthly), so a founder's line shows store price + 30p (31p with rounding).
    The buyer's 2.90 postage is credited to the card's owner on eBay sales on top of this
    (on Shopify postage stays with Drop Rate); that is an owner decision listed in the PR.
    """

    assert _ebay_listing_price(store, RULE) == ebay_price
    assert expected_order_fee(ebay_price) == fee
    assert ebay_price - commission(ebay_price, 1000) - fee == seller_ebay
    assert store - commission(store, 1000) == seller_shop
    assert ebay_price - commission(ebay_price, 0) - fee == founder_ebay
    assert 30 <= founder_ebay - store <= 31


def test_one_order_fee_is_split_without_losing_a_penny():
    for total, weights in ((171, [692, 259]), (1, [100, 100, 100]), (846, [6877]), (100, [1, 0, 999])):
        shares = allocate_minor(total, weights)
        assert sum(shares) == total and all(share >= 0 for share in shares)


def test_sale_rows_say_where_it_sold_and_what_came_off():
    static = APP / "static"
    owner = (static / "owner-portal.js").read_text(encoding="utf-8")
    founder = (static / "founder-finance.js").read_text(encoding="utf-8")
    for text in ("Sold on ${saleChannelName(channel)}", "postage paid by buyer", '"eBay fee"',
                 "eBay fee not confirmed yet", "Payment fee ${formatMoney(paymentFee)}"):
        assert text in owner, text
    for text in ("Sold on ${channel}", '"eBay fee"', "Payment fee ${formatFinanceMoney(",
                 "Commission ${formatFinanceMoney(", "shipping paid by buyer"):
        assert text in founder, text
    # The APIs behind both screens already return the channel and each amount.
    for name in ("owner_portal_finance.py", "finance.py"):
        api = (APP / name).read_text(encoding="utf-8")
        for field in ("o.source", "platform_fee_minor", "payment_fee_minor", "shipping_revenue_minor",
                      "commission_minor"):
            assert field in api, (name, field)


# --- Review of PR #1204: findings B to E --------------------------------------------------
# The database behaviour is proved in tests/ebay_fee_followups_postgres.py.

FEE_CHECKS_MIGRATION = ROOT / "database" / "migrations" / "20261202170000_ebay_fee_checks.sql"


def test_back_off_grows_then_caps_at_a_day_and_tries_are_bounded():
    assert [ebay_fees.backoff_hours(n) for n in range(1, 9)] == [1, 2, 4, 8, 16, 24, 24, 24]
    assert set(ebay_fees.MAX_TRIES) == {"WAITING", "REVIEW", "FETCH_FAILED"}
    assert all(1 < tries <= 20 for tries in ebay_fees.MAX_TRIES.values())


def test_the_pass_reaches_new_sales_first_with_or_without_the_checks_table():
    assert "order by chk.last_checked_at nulls first" in ebay_fees.UNCONFIRMED_SQL
    assert "chk.given_up_at is null" in ebay_fees.UNCONFIRMED_SQL
    assert "order by o.placed_at desc" in ebay_fees.UNCONFIRMED_NEWEST_FIRST_SQL
    assert "ebay_fee_checks" not in ebay_fees.UNCONFIRMED_NEWEST_FIRST_SQL


@pytest.mark.parametrize("changes,state", [
    ({}, "NONE"),
    ({"orderPaymentStatus": "FULLY_REFUNDED"}, "FULL"),
    ({"cancelStatus": {"cancelState": "CANCELED"}}, "FULL"),
    ({"orderPaymentStatus": "PARTIALLY_REFUNDED"}, "PARTIAL"),
    ({"cancelStatus": {"cancelState": "IN_PROGRESS"}}, "NONE"),
])
def test_refund_state_from_ebay(changes, state):
    assert ebay_fees.ebay_refund_state(order(**changes)) == state


def test_fee_value_on_any_order_state():
    assert ebay_fees.fee_value_minor(order(orderPaymentStatus="FULLY_REFUNDED")) == 140
    assert ebay_fees.fee_value_minor(order(totalMarketplaceFee={"value": "0.00", "currency": "GBP"})) == 0
    for bad in ({"value": "1", "currency": "USD"}, {"value": "x", "currency": "GBP"}, None):
        assert ebay_fees.fee_value_minor(order(totalMarketplaceFee=bad)) is None


def test_adjustment_and_reversal_keys_never_clash_with_the_original():
    keys = {fee_source_key("1", "2"), ebay_fees.fee_adjust_key("1", "2", 1), ebay_fees.fee_adjust_key("1", "2", 2),
            ebay_fees.fee_reversal_key("3")}
    assert len(keys) == 4


def test_refunds_give_the_ebay_fee_back_inside_the_refund_transaction():
    source = (APP / "refunds.py").read_text(encoding="utf-8")
    body = source[source.index("async def create_refund("):]
    assert body.index("reverse_fee_after_refund(") < body.index("response = jsonable_encoder(")
    assert "funds_status=funds_status" in body
    assert body.index("alert_after_reversal(") > body.index("response = jsonable_encoder(")


def test_ebay_postage_follows_the_shopify_owner_rule_without_touching_shopify():
    from app import sale_reconciliation as rec

    sql = " ".join(rec.UNCONFIRMED_SQL.split())
    assert "o.source in ('SHOPIFY','EBAY','WHATNOT')" in sql and "w.owner_type='CONSIGNOR'" in sql
    assert ("(o.source='SHOPIFY' and (select to_jsonb(sc)->>'sales_channel' from tcg.orders sc where sc.id=o.id) is null and rec.fees_reconciled_at is null)") in sql
    source = (APP / "sale_reconciliation.py").read_text(encoding="utf-8")
    assert 'if item["fees_done"] or item["source"] != "SHOPIFY" or item["sales_channel"] is not None:' in source
    release = (APP / "funds_release.py").read_text(encoding="utf-8")
    assert "rec.fees_reconciled_at is not null and rec.shipping_cost_reconciled_at is not null" in release
    assert "o.status in ('PAID','PARTIALLY_REFUNDED')" in release


def test_fee_checks_migration_is_additive_and_admin_only():
    sql = FEE_CHECKS_MIGRATION.read_text(encoding="utf-8").lower()
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    assert body.count("create table") == 1 and "create table tcg.ebay_fee_checks" in body
    for forbidden in ("drop ", "delete from", "truncate", "update tcg.", "insert into", "disable row level security",
                      "alter table tcg.orders", "alter table tcg.financial"):
        assert forbidden not in body, forbidden
    assert "enable row level security" in body and "tcg.is_platform_admin()" in body
    assert "revoke all on tcg.ebay_fee_checks from anon, authenticated" in body
    assert "revoke delete on tcg.ebay_fee_checks from tcg_api" in body
    assert "rollback" in sql
