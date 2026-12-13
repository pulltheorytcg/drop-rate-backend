"""Plan 31 P3: drop_rate.own_stock marks (store_own_stock.py)."""

from __future__ import annotations

import asyncio

from app import store_own_stock as so


async def _no_sleep(_s):
    return None


class Shop:
    def __init__(self, current=None, refuse=False, wrong_echo=False):
        self.current = dict(current or {})
        self.refuse, self.wrong_echo = refuse, wrong_echo
        self.writes = []

    async def graphql(self, *, query, variables=None):
        if "nodes(ids:" in query:
            return {"nodes": [{"id": gid, "metafield": ({"value": self.current[gid]} if gid in self.current else None)}
                              for gid in variables["ids"] if not gid.endswith("/404")]}
        if self.refuse:
            return {"metafieldsSet": {"metafields": [], "userErrors": [{"message": "no"}]}}
        out = []
        for m in variables["metafields"]:
            assert (m["namespace"], m["key"], m["type"]) == ("drop_rate", "own_stock", "boolean")
            self.writes.append((m["ownerId"], m["value"]))
            self.current[m["ownerId"]] = m["value"]
            out.append({"key": "own_stock", "value": "false" if self.wrong_echo else m["value"],
                        "owner": {"id": m["ownerId"]}})
        return {"metafieldsSet": {"metafields": out, "userErrors": []}}


def test_only_products_whose_every_copy_is_founder_stock_are_own_stock():
    rows = [{"product": "gid://shopify/Product/1", "own": True},
            {"product": "gid://shopify/Product/2", "own": False},   # has a consigned copy
            {"product": "gid://shopify/Product/3", "own": None},    # unknown owner type: fail closed
            {"product": None, "own": True}]
    assert so.wanted_values(rows) == {"gid://shopify/Product/1": "true", "gid://shopify/Product/2": "false",
                                      "gid://shopify/Product/3": "false"}


def test_marks_write_only_changes_and_are_idempotent():
    shop = Shop(current={"gid://shopify/Product/2": "false"})
    wanted = {"gid://shopify/Product/1": "true", "gid://shopify/Product/2": "false"}
    first = asyncio.run(so.apply_marks(shop, wanted, apply=True, sleep=_no_sleep))
    assert first["written"] == 1 and first["unchanged"] == 1 and first["errors"] == 0
    second = asyncio.run(so.apply_marks(shop, wanted, apply=True, sleep=_no_sleep))
    assert second["written"] == 0 and second["unchanged"] == 2
    assert shop.writes == [("gid://shopify/Product/1", "true")]


def test_a_consigned_copy_turns_an_old_true_mark_off():
    shop = Shop(current={"gid://shopify/Product/2": "true"})
    asyncio.run(so.apply_marks(shop, {"gid://shopify/Product/2": "false"}, apply=True, sleep=_no_sleep))
    assert shop.current["gid://shopify/Product/2"] == "false"


def test_dry_run_writes_nothing_and_missing_products_are_skipped():
    shop = Shop()
    counts = asyncio.run(so.apply_marks(shop, {"gid://shopify/Product/1": "true", "gid://shopify/Product/404": "true"},
                                        apply=False, sleep=_no_sleep))
    assert counts["to_change"] == 1 and shop.writes == []


def test_refused_or_wrong_read_back_is_counted_not_hidden():
    for shop in (Shop(refuse=True), Shop(wrong_echo=True)):
        counts = asyncio.run(so.apply_marks(shop, {"gid://shopify/Product/1": "true"}, apply=True, sleep=_no_sleep))
        assert counts["errors"] == 1 and counts["written"] == 0


def test_switch_is_off_by_default(monkeypatch):
    monkeypatch.delenv(so.SWITCH, raising=False)
    assert so.enabled() is False
    monkeypatch.setenv(so.SWITCH, "true")
    assert so.enabled() is True


def test_ownership_sql_reads_live_links_only_and_needs_every_copy_founder():
    sql = so.OWNERSHIP_SQL
    assert "bool_and(o.owner_type = 'FOUNDER')" in sql
    assert "l.sold_at is null" in sql and "not l.test_mode" in sql and "sync_state = 'PUBLISHED'" in sql
