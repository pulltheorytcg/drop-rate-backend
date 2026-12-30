"""Description-only re-sync of live listings (30 Dec 2026): listing-resync with scope=description.

Fakes only: no real Shopify, no real database.
"""
from __future__ import annotations

import ast
import inspect
import textwrap
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

from app import shopify_one_off_jobs as jobs
from app import shopify_seo_resync as resync
from app.shopify_client import ShopifyApiError
from app.shopify_completeness import RAW_COPY_NOTE, RAW_PICTURE_NOTE, SINGLE_COPY_NOTE, product_description_html

from test_listing_image_backfill import OWNER, USER, world  # noqa: F401 - world is a fixture env's module needs
from test_plan30_readable_listings import ListingShopify, _card, _row, _snapshot
from test_shopify_one_off_jobs import Db, env  # noqa: F401 - env is a fixture

ROUTE = "/api/v1/shopify/listing-resync"
CONFIRM = "RESYNC_LISTING_DESCRIPTION"
LEGACY_POOLED = ("<p><strong>Basil Hawkins</strong> is offered from a pool of interchangeable physical copies held "
                 "by Drop Rate. Each physical copy is tracked individually in our inventory system.</p>")


class Shop(ListingShopify):
    def __init__(self, products, *, after_write=None, error=None):
        super().__init__(products)
        self.after_write, self.error, self.reads = after_write, error, []

    @asynccontextmanager
    async def session(self):
        yield self

    async def get_product_snapshot(self, product_id):
        self.reads.append(product_id)
        return await super().get_product_snapshot(product_id)

    async def update_product(self, *, product_id, product):
        if self.error:
            raise self.error
        result = await super().update_product(product_id=product_id, product=product)
        if self.after_write:
            self.after_write(self.products[product_id])
        return result


def _gid(n):
    return f"gid://shopify/Product/{n}"


def _old(item):
    """The text the 12 Dec re-sync left on the live product."""
    new = f"<p>{RAW_PICTURE_NOTE}</p><p>{RAW_COPY_NOTE}</p>"
    html = product_description_html(item)
    assert new in html
    return html.replace(new, f"<p>{SINGLE_COPY_NOTE}</p>")


def _world(env, n=3, description=_old, **shop):  # noqa: F811
    rows, live = [], {}
    for index in range(1, n + 1):
        item = _card(inventory_code=f"INV-{index:08d}", id=str(uuid4()), owner_id=str(OWNER))
        rows.append({**_row(_gid(index), item), "link_id": uuid4(), "link_owner_id": OWNER})
        live[_gid(index)] = _snapshot(item, _gid(index), handle="kept-address", title="Kept title",
                                      description=description(item), google="used")
    env.db, env.shop = Db(seo_rows=rows), Shop(live, **shop)
    return rows, live


def _report(env, **params):  # noqa: F811
    response = env.client.get(f"{ROUTE}/report", params={"scope": "description", **params})
    assert response.status_code == 200, response.text
    return response.json()


def _apply(env, ids, **body):  # noqa: F811
    return env.client.post(f"{ROUTE}/apply",
                           json={"scope": "description", "confirm": CONFIRM, "product_ids": ids, **body})


def test_report_shows_the_closing_text_pages_on_and_writes_nothing(env):  # noqa: F811
    _world(env)
    body = _report(env, limit=2)
    assert body["mode"] == "DRY_RUN" and body["scope"] == "description"
    assert body["counts"] == {"WOULD_UPDATE": 2, "NOT_REACHED": 1}
    first = body["would_change"][0]
    assert first["before"]["closing_text"].endswith(SINGLE_COPY_NOTE)
    assert first["after"]["closing_text"].endswith(RAW_COPY_NOTE)
    assert set(first["before"]) == set(first["after"]) == {"closing_text"}
    for side in ("before", "after"):
        assert len(first[side]["closing_text"]) <= 200 and "<" not in first[side]["closing_text"]
    assert first["facts_change"] is False
    assert body["resume_after"] == _gid(2)
    assert _report(env, after=body["resume_after"])["product_ids_to_apply"] == [_gid(3)]
    assert env.shop.updates == [] and env.db.audits == []


def test_report_flags_a_change_beyond_the_closing_text(env):  # noqa: F811
    _world(env, n=1, description=lambda item: _old(item).replace("Basil Hawkins", "Old Name"))
    assert _report(env)["would_change"][0]["facts_change"] is True


def test_apply_writes_only_the_description_and_audits_each_copy(env):  # noqa: F811
    rows, live = _world(env)
    before = {key: value for key, value in live[_gid(2)].items() if key != "descriptionHtml"}
    response = _apply(env, [_gid(2)])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["counts"] == {"UPDATED": 1} and body["remaining_product_ids"] == []
    assert body["products"][0]["audit_recorded"] is True and "copy_group_catalogue_ids" not in body
    ((gid, payload),) = env.shop.updates
    assert gid == _gid(2) and set(payload) == {"descriptionHtml"}
    assert payload["descriptionHtml"].endswith(f"<p>{RAW_COPY_NOTE}</p>")
    assert {key: value for key, value in live[_gid(2)].items() if key != "descriptionHtml"} == before
    [audit] = env.db.audits
    assert audit["action"] == "SHOPIFY_LISTING_DESCRIPTION_RESYNCED"
    assert audit["entity_id"] == rows[1]["link_id"] and audit["actor"] == USER
    assert "closing_text" in audit["old"] and "closing_text" in audit["new"]


def test_matching_description_is_left_alone_and_not_audited_again(env):  # noqa: F811
    _world(env)
    assert _apply(env, [_gid(1)]).json()["counts"] == {"UPDATED": 1}
    assert _apply(env, [_gid(1)]).json()["counts"] == {"UNCHANGED": 1}
    assert len(env.shop.updates) == 1 and len(env.db.audits) == 1


def _set(path, value):
    def change(product):
        for key in path[:-1]:
            product = product[key]
        product[path[-1]] = value
    return change


VARIANT = ("variants", "nodes", 0)


@pytest.mark.parametrize("change,field", [
    (_set(("descriptionHtml",), "<p>other</p>"), "description"),
    (_set(("title",), "x"), "title"),
    (_set(("handle",), "x"), "handle"),
    (_set(("seo", "title"), "x"), "seo"),
    (_set(("seo", "description"), "x"), "seo"),
    (_set(("googleCondition",), {"value": "new"}), "googleCondition"),
    (_set(("status",), "DRAFT"), "status"),
    (_set(("tags",), []), "tags"),
    (_set((*VARIANT, "price"), "9.99"), "price"),
    (_set((*VARIANT, "inventoryQuantity"), 0), "inventoryQuantity"),
    (_set((*VARIANT, "inventoryItem", "sku"), "x"), "sku"),
])
def test_any_read_back_difference_stops_the_run(env, change, field):  # noqa: F811
    _world(env, after_write=change)
    body = _apply(env, [_gid(1), _gid(2), _gid(3)]).json()
    assert body["stopped"] == "READ_BACK_MISMATCH" and body["counts"] == {"MISMATCH": 1}
    assert body["products"][0]["fields"] == [field]
    assert body["remaining_product_ids"] == [_gid(2), _gid(3)] and len(env.shop.updates) == 1
    assert env.db.audits[0]["action"] == "SHOPIFY_LISTING_DESCRIPTION_RESYNC_UNVERIFIED"


def test_shopify_errors_are_reported_and_three_in_a_row_stop(env):  # noqa: F811
    _world(env, n=4, error=ShopifyApiError("Shopify is unavailable", retryable=False))
    body = _apply(env, [_gid(n) for n in range(1, 5)]).json()
    assert body["counts"] == {"ERROR": 3} and body["stopped"] == "SHOPIFY_ERRORS_IN_A_ROW"
    assert body["remaining_product_ids"] == [_gid(4)] and env.shop.updates == []
    assert {audit["action"] for audit in env.db.audits} == {"SHOPIFY_LISTING_DESCRIPTION_RESYNC_UNVERIFIED"}


@pytest.mark.parametrize("body", [
    {"confirm": "RESYNC_LISTING_TEXT"},
    {"confirm": "resync_listing_description"},
    {"confirm": None},
    {"scope": "listing"},
    {"scope": "seo"},
    {"product_ids": []},
    {"product_ids": [_gid(n) for n in range(1, jobs.LISTING_MAX_PER_CALL + 2)]},
])
def test_wrong_confirmation_scope_or_too_many_products_is_refused(env, body):  # noqa: F811
    _world(env)
    assert _apply(env, [_gid(1)], **body).status_code == 422
    assert env.clients == 0 and env.shop.updates == [] and env.db.audits == []


def test_description_confirmation_never_starts_the_full_rewrite(env):  # noqa: F811
    _world(env)
    response = env.client.post(f"{ROUTE}/apply", json={"confirm": CONFIRM, "product_ids": [_gid(1)]})
    assert response.status_code == 422 and env.shop.updates == []


def test_non_admin_is_refused(env):  # noqa: F811
    _world(env)
    env.role = "OWNER"
    assert env.client.get(f"{ROUTE}/report", params={"scope": "description"}).status_code == 403
    assert _apply(env, [_gid(1)]).status_code == 403
    assert env.clients == 0 and env.shop.reads == [] and env.db.audits == []


def test_without_a_scope_the_full_listing_re_sync_is_unchanged(env):  # noqa: F811
    _world(env, n=1)
    body = env.client.get(f"{ROUTE}/report").json()
    assert body["scope"] == "listing"
    assert set(body["would_change"][0]["after"]) == {"title", "handle", "seo", "googleCondition"}
    assert "facts_change" not in body["would_change"][0]
    response = env.client.post(f"{ROUTE}/apply", json={"confirm": "RESYNC_LISTING_TEXT", "product_ids": [_gid(1)]})
    assert response.json()["counts"] == {"UPDATED": 1}
    assert "copy_group_catalogue_ids" in response.json()
    assert set(env.shop.updates[0][1]) == {"title", "descriptionHtml", "seo", "handle", "redirectNewHandle",
                                           "metafields"}
    assert env.db.audits[0]["action"] == "SHOPIFY_LISTING_TEXT_RESYNCED"


# --- Pooled listings ----------------------------------------------------------

def _pool(env, description, *, second=None):  # noqa: F811
    copies = [_card(inventory_code=f"INV-{letter * 8}", id=str(uuid4()), owner_id=str(OWNER)) for letter in "AB"]
    copies[1].update(second or {})
    rows = [{**_row(_gid(9), item, pooled=True, sku="DRP-POOL"), "link_id": uuid4(), "link_owner_id": OWNER}
            for item in copies]
    snapshot = _snapshot(copies[0], _gid(9), handle="kept-address", description=description(copies[0]),
                         inventory_id=copies[0]["id"], google="used")
    snapshot["variants"]["nodes"][0]["inventoryItem"]["sku"] = "DRP-POOL"
    env.db, env.shop = Db(seo_rows=rows), Shop({_gid(9): snapshot})
    return copies


def test_pooled_listing_gets_the_same_text_as_a_single_and_one_audit_row_per_copy(env):  # noqa: F811
    copies = _pool(env, _old)
    assert _apply(env, [_gid(9)]).json()["counts"] == {"UPDATED": 1}
    assert env.shop.updates == [(_gid(9), {"descriptionHtml": product_description_html(copies[0])})]
    assert len(env.db.audits) == 2


def test_a_description_pooling_still_recognises_is_never_replaced(env):  # noqa: F811
    _pool(env, lambda item: LEGACY_POOLED)
    body = _apply(env, [_gid(9)]).json()
    assert body["products"][0]["status"] == "SKIPPED"
    assert body["products"][0]["reason"] == "POOLING_NEEDS_CURRENT_DESCRIPTION"
    assert _report(env)["problems"][0]["reason"] == "POOLING_NEEDS_CURRENT_DESCRIPTION"
    assert env.shop.updates == [] and env.db.audits == []


def test_pooled_copies_that_disagree_on_the_description_are_skipped(env):  # noqa: F811
    _pool(env, _old, second={"condition": "Played"})
    assert _report(env)["problems"][0]["reason"] == "COPIES_DISAGREE_ON_TEXT"
    assert env.shop.reads == []


# --- Source check -------------------------------------------------------------

def test_the_description_scope_payload_is_descriptionhtml_and_nothing_else():
    tree = ast.parse(textwrap.dedent(inspect.getsource(resync.resync_seo_text)))
    branches = [node for node in ast.walk(tree) if isinstance(node, ast.If)
                and ast.unparse(node.test) == "scope == DESCRIPTION"]
    payloads = [assign.value for branch in branches for statement in branch.body
                for assign in ast.walk(statement) if isinstance(assign, ast.Assign)
                and ast.unparse(assign.targets[0]).startswith("payload")]
    assert [ast.unparse(value) for value in payloads] == ["{'descriptionHtml': new_html}"]
