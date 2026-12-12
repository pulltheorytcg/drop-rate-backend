"""Plan 30 (12 Dec 2026): readable product addresses with a redirect from the old
one, full headings, clean descriptions, Google condition, and the listing-scope
re-sync of live Shopify products."""
from __future__ import annotations

import asyncio
import copy
import json

import pytest

from app import shopify_pipeline as pipeline
from app.shopify_client import ShopifyApiError
from app.shopify_completeness import (
    HANDLE_MAX,
    build_shopify_product_plan,
    google_condition,
    handle_short_id,
    legacy_product_handle,
    product_description_html,
    product_handle,
    product_title,
)
from app.shopify_seo_resync import LISTING, group_products, resync_seo_text


def _card(**overrides):
    item = {
        "inventory_code": "INV-0570A396EBA1464D96D405A8FF4CED08",
        "catalogue_id": "4caceb87-5ace-4fc2-bb57-91da42386aa5",
        "product_type": "CARD",
        "game": "One Piece",
        "name": "Basil Hawkins",
        "set_name": "PRB02 - One Piece Card the Best Vol. 2",
        "card_number": "OP07-029",
        "variant": "Foil",
        "rarity": "R",
        "language": "Japanese",
        "catalogue_language": "Japanese",
        "condition": "Near Mint",
        "grading_company": None,
        "grade": None,
        "seal_status": None,
    }
    item.update(overrides)
    return item


# --- Addresses --------------------------------------------------------------

def test_readable_address_is_name_number_set_language_shortid() -> None:
    assert product_handle(_card()) == (
        "basil-hawkins-op07-029-prb02-one-piece-card-the-best-vol-2-japanese-0570a3"
    )


def test_address_is_deterministic_and_copies_of_one_card_never_clash() -> None:
    first = _card()
    second = _card(inventory_code="INV-9F00A396EBA1464D96D405A8FF4CED08")
    assert product_handle(first) == product_handle(dict(first))
    assert product_handle(first) != product_handle(second)
    assert product_handle(second).endswith("-9f00a3")


def test_graded_address_carries_the_grade() -> None:
    item = _card(game="Pokemon", name="Charizard ex", card_number="199/165", set_name="151",
                 language="English", grading_company="PSA", grade="10", condition=None)
    assert product_handle(item) == "charizard-ex-199-165-151-english-psa-10-0570a3"


def test_address_drops_accents_quotes_and_symbols() -> None:
    item = _card(game="Pokemon", name="Flabébé & Floette's Gift", card_number="SV-P 001",
                 set_name="Pokémon Promo", language="English")
    assert product_handle(item) == "flabebe-and-floettes-gift-sv-p-001-pokemon-promo-english-0570a3"


def test_long_names_are_cut_at_a_word_and_keep_the_short_id() -> None:
    item = _card(name="I'll Feed on This Rage and Use It to Bring the World to Ruin!!! " * 3)
    handle = product_handle(item)
    assert len(handle) <= HANDLE_MAX
    assert handle.endswith("-0570a3")
    assert "--" not in handle


def test_sealed_and_nameless_items_still_get_an_address() -> None:
    sealed = _card(product_type="COLLECTION", name="Premium Card Collection -6 assort vol.1-",
                   set_name="", card_number=None, seal_status="SEALED")
    assert product_handle(sealed) == "premium-card-collection-6-assort-vol-1-japanese-sealed-0570a3"
    nameless = _card(name="", card_number="", set_name="", language="", catalogue_language="")
    assert product_handle(nameless) == "card-0570a3"


def test_short_id_and_old_address_need_an_inventory_code() -> None:
    assert handle_short_id("INV-ABC_123") == "abc123"
    assert legacy_product_handle("INV-ABC_123") == "drop-rate-inv-abc-123"
    with pytest.raises(ValueError):
        product_handle(_card(inventory_code=""))
    with pytest.raises(ValueError):
        legacy_product_handle(" ")


# --- Heading, description, Google condition -----------------------------------

def test_heading_is_name_number_set_language_condition_in_words() -> None:
    assert product_title(_card()) == (
        "Basil Hawkins OP07-029 Foil – PRB02 - One Piece Card the Best Vol. 2 – Japanese – Near Mint"
    )
    assert product_title(_card(variant="Normal", name="Seel (EN)", language="English")) == (
        "Seel OP07-029 – PRB02 - One Piece Card the Best Vol. 2 – English – Near Mint"
    )
    graded = _card(grading_company="PSA", grade="10", condition=None)
    assert product_title(graded).endswith("– Japanese – PSA 10")


def test_heading_keeps_the_whole_title_for_the_themes_h1() -> None:
    # The live theme shows the text before the first " · " as the page H1,
    # which used to be the bare card name.
    assert " · " not in product_title(_card())


def test_description_has_facts_in_plain_words_and_no_internal_text() -> None:
    html = product_description_html(_card())
    assert html.startswith("<p>Basil Hawkins OP07-029 is a Rare (R) Foil card from the PRB02")
    assert "<strong>Rarity:</strong> Rare (R)" in html
    assert "<strong>Finish:</strong> Foil" in html
    assert "<strong>Language:</strong> Japanese" in html
    assert "posted from the UK" in html
    for internal in ("Inventory ID", "INV-0570", "media policy", "publication checks", "inventory system"):
        assert internal not in html


def test_graded_condition_is_described_plainly() -> None:
    html = product_description_html(_card(grading_company="PSA", grade="10", condition=None))
    assert "Graded PSA 10, sealed in the grader&#x27;s case." in html


def test_sets_named_the_x_do_not_read_the_the() -> None:
    html = product_description_html(_card(set_name="The World's Strongest Warriors Release Event Cards"))
    assert "from The World&#x27;s Strongest" in html
    assert "the The" not in html


@pytest.mark.parametrize(("item", "condition"), [
    (_card(), "used"),
    (_card(grading_company="PSA", grade="10"), "used"),
    (_card(product_type="SEALED", seal_status="SEALED"), "new"),
    (_card(product_type="COLLECTION", seal_status="UNSEALED"), "used"),
])
def test_google_condition_is_new_only_for_factory_sealed(item, condition) -> None:
    assert google_condition(item) == condition
    plan = build_shopify_product_plan(item)
    assert plan["googleMetafields"] == [{
        "namespace": "mm-google-shopping", "key": "condition",
        "type": "single_line_text_field", "value": condition,
    }]
    # Verified fields stay in the drop_rate namespace only.
    assert all(row["namespace"] == "drop_rate" for row in plan["metafields"])


# --- Finding a listing: readable address, old address, then the linked id -----

class LookupShopify:
    def __init__(self, by_handle=None, by_id=None):
        self.by_handle = by_handle or {}
        self.by_id = by_id or {}
        self.handle_lookups: list[str] = []
        self.id_lookups: list[str] = []

    async def find_product_by_handle(self, handle):
        self.handle_lookups.append(handle)
        return self.by_handle.get(handle)

    async def find_product_by_id(self, product_id):
        self.id_lookups.append(product_id)
        return self.by_id.get(product_id)


READABLE = "basil-hawkins-op07-029-prb02-one-piece-card-the-best-vol-2-japanese-0570a3"
OLD = "drop-rate-inv-0570a396eba1464d96d405a8ff4ced08"


def _find(shopify, existing=None):
    return asyncio.run(pipeline.find_remote_listing(shopify, item=_card(), existing_product_gid=existing))


def test_renamed_listing_is_found_by_its_readable_address() -> None:
    shopify = LookupShopify(by_handle={READABLE: {"id": "gid://shopify/Product/1", "handle": READABLE}})
    remote, handle = _find(shopify)
    assert remote["id"] == "gid://shopify/Product/1" and handle == READABLE
    assert shopify.handle_lookups == [READABLE]


def test_listing_not_yet_renamed_is_found_by_its_old_address() -> None:
    shopify = LookupShopify(by_handle={OLD: {"id": "gid://shopify/Product/1", "handle": OLD}})
    remote, handle = _find(shopify)
    assert remote["handle"] == OLD and handle == READABLE
    assert shopify.handle_lookups == [READABLE, OLD]
    assert shopify.id_lookups == []


def test_listing_whose_address_changed_again_is_found_by_its_linked_id() -> None:
    gid = "gid://shopify/Product/7"
    shopify = LookupShopify(by_id={gid: {"id": gid, "handle": "basil-hawkins-older-name-0570a3"}})
    remote, _ = _find(shopify, existing=gid)
    assert remote["id"] == gid
    assert shopify.id_lookups == [gid]


def test_no_listing_anywhere_means_create() -> None:
    shopify = LookupShopify()
    assert _find(shopify) == (None, READABLE)
    assert shopify.id_lookups == []  # no link row: nothing to look up by id


def test_publish_asks_shopify_for_a_redirect_when_the_address_changes() -> None:
    source = pipeline.__loader__.get_source(pipeline.__name__)  # type: ignore[union-attr]
    update = source[source.index("update_payload = dict(product_payload)"):]
    update = update[:update.index("product = await shopify.create_product(product_payload)")]
    assert 'if str(remote.get("handle") or "") != handle:' in update
    assert 'update_payload["redirectNewHandle"] = True' in update
    # Adoption still requires the product's own inventory id.
    assert "The deterministic Shopify handle belongs to a different inventory item" in source


# --- Listing-scope re-sync ---------------------------------------------------

def _snapshot(item, gid, *, handle, title="Basil Hawkins · JP · OP07-029", description="<p>old</p>",
              inventory_id=None, google=None):
    plan = build_shopify_product_plan(item)
    return {
        "id": gid,
        "handle": handle,
        "title": title,
        "descriptionHtml": description,
        "vendor": plan["vendor"],
        "productType": plan["productType"],
        "templateSuffix": None,
        "tags": list(plan["tags"]),
        "seo": {"title": "old", "description": "old"},
        "metafields": {"nodes": [{"key": "inventory_id", "value": inventory_id or item["inventory_code"]}]},
        "googleCondition": {"value": google} if google else None,
        "collections": {"nodes": [{"id": "gid://c/1"}]},
        "media": {"nodes": [{"id": "gid://shopify/MediaImage/1"}]},
        "status": "ACTIVE",
        "variants": {"nodes": [{
            "id": "gid://shopify/ProductVariant/1", "price": "4.99", "inventoryPolicy": "DENY",
            "inventoryQuantity": 1,
            "inventoryItem": {"id": "gid://shopify/InventoryItem/1", "sku": item["inventory_code"]},
        }]},
    }


class ListingShopify:
    def __init__(self, products, *, drop_handle=False, change_price=False):
        self.products = products
        self.updates: list[tuple[str, dict]] = []
        self.drop_handle = drop_handle
        self.change_price = change_price

    async def get_product_snapshot(self, product_id):
        return copy.deepcopy(self.products[product_id])

    async def update_product(self, *, product_id, product):
        self.updates.append((product_id, copy.deepcopy(product)))
        live = self.products[product_id]
        for key in ("title", "descriptionHtml", "seo"):
            if key in product:
                live[key] = copy.deepcopy(product[key])
        if "handle" in product and not self.drop_handle:
            live["handle"] = product["handle"]
        for row in product.get("metafields", []):
            if row["namespace"] == "mm-google-shopping":
                live["googleCondition"] = {"value": row["value"]}
        if self.change_price:
            live["variants"]["nodes"][0]["price"] = "9.99"
        return {"id": product_id}


def _row(gid, item, *, pooled=False, sku=None):
    return {
        "shopify_product_gid": gid,
        "link_id": f"link-{item['inventory_code']}",
        "link_owner_id": "owner-1",
        "link_sku": sku or item["inventory_code"],
        "listing_key": "shopify-pool:abc" if pooled else f"inventory:{item['inventory_code']}",
        "item": json.dumps(item),
    }


async def _no_sleep(_seconds):
    return None


def _resync(rows, client, **kwargs):
    return asyncio.run(resync_seo_text(group_products(rows, scope=LISTING), client=client,
                                       scope=LISTING, sleep=_no_sleep, **kwargs))


def test_listing_dry_run_shows_old_and_new_address_and_writes_nothing() -> None:
    item, gid = _card(), "gid://shopify/Product/1"
    client = ListingShopify({gid: _snapshot(item, gid, handle=OLD)})
    report = _resync([_row(gid, item)], client, apply=False)
    assert report["counts"] == {"WOULD_UPDATE": 1}
    result = report["results"][0]
    assert result["before"]["handle"] == OLD
    assert result["after"]["handle"] == READABLE
    assert result["after"]["title"] == product_title(item)
    assert result["after"]["googleCondition"] == "used"
    assert client.updates == []


def test_listing_apply_renames_with_redirect_reads_back_and_is_idempotent() -> None:
    item, gid = _card(), "gid://shopify/Product/1"
    client = ListingShopify({gid: _snapshot(item, gid, handle=OLD)})
    first = _resync([_row(gid, item)], client, apply=True)
    assert first["counts"] == {"UPDATED": 1} and first["stopped"] is None
    (_, payload), = client.updates
    assert payload["handle"] == READABLE
    assert payload["redirectNewHandle"] is True
    assert payload["title"] == product_title(item)
    assert "Inventory ID" not in payload["descriptionHtml"]
    assert payload["metafields"] == [{"namespace": "mm-google-shopping", "key": "condition",
                                      "type": "single_line_text_field", "value": "used"}]
    assert set(payload) == {"title", "descriptionHtml", "seo", "handle", "redirectNewHandle", "metafields"}
    second = _resync([_row(gid, item)], client, apply=True)
    assert second["counts"] == {"UNCHANGED": 1}
    assert len(client.updates) == 1


def test_no_redirect_is_requested_when_only_the_text_changes() -> None:
    item, gid = _card(), "gid://shopify/Product/1"
    client = ListingShopify({gid: _snapshot(item, gid, handle=READABLE)})
    _resync([_row(gid, item)], client, apply=True)
    (_, payload), = client.updates
    assert "redirectNewHandle" not in payload


def test_shopify_not_taking_the_new_address_stops_the_run() -> None:
    item, gid = _card(), "gid://shopify/Product/1"
    other = _card(inventory_code="INV-1111", name="Seel")
    gid2 = "gid://shopify/Product/2"
    client = ListingShopify({gid: _snapshot(item, gid, handle=OLD),
                             gid2: _snapshot(other, gid2, handle="drop-rate-inv-1111")}, drop_handle=True)
    report = _resync([_row(gid, item), _row(gid2, other)], client, apply=True)
    assert report["stopped"] == "READ_BACK_MISMATCH"
    assert report["results"][0]["fields"] == ["handle"]
    assert len(client.updates) == 1  # never repeated across the catalogue


def test_price_or_stock_changing_during_a_listing_write_is_a_mismatch() -> None:
    item, gid = _card(), "gid://shopify/Product/1"
    client = ListingShopify({gid: _snapshot(item, gid, handle=OLD)}, change_price=True)
    report = _resync([_row(gid, item)], client, apply=True)
    assert report["results"][0]["status"] == "MISMATCH"
    assert report["results"][0]["fields"] == ["price"]


def test_pooled_listing_takes_the_address_of_the_copy_it_carries() -> None:
    anchor = _card(inventory_code="INV-AAAA0001")
    member = _card(inventory_code="INV-BBBB0002")
    gid = "gid://shopify/Product/9"
    client = ListingShopify({gid: _snapshot(anchor, gid, handle="drop-rate-inv-aaaa0001",
                                            inventory_id="INV-AAAA0001")})
    report = _resync([_row(gid, anchor, pooled=True, sku="POOL-1"),
                      _row(gid, member, pooled=True, sku="POOL-1")], client, apply=False)
    # The pooled SKU differs from the snapshot's here, so identity fails closed first.
    assert report["results"][0]["reason"] == "REMOTE_SKU_DIFFERS"
    client.products[gid]["variants"]["nodes"][0]["inventoryItem"]["sku"] = "POOL-1"
    report = _resync([_row(gid, anchor, pooled=True, sku="POOL-1"),
                      _row(gid, member, pooled=True, sku="POOL-1")], client, apply=True)
    assert report["counts"] == {"UPDATED": 1}
    assert client.updates[0][1]["handle"].endswith("-aaaa00")


def test_product_carrying_an_unlinked_inventory_id_is_skipped() -> None:
    item, gid = _card(), "gid://shopify/Product/1"
    client = ListingShopify({gid: _snapshot(item, gid, handle=OLD, inventory_id="INV-SOMEONE-ELSE")})
    report = _resync([_row(gid, item)], client, apply=True)
    assert report["results"][0]["reason"] == "REMOTE_INVENTORY_ID_NOT_LINKED"
    assert client.updates == []


def test_listing_scope_groups_carry_addresses_and_catalogue_ids() -> None:
    item = _card()
    (product,) = group_products([_row("gid://shopify/Product/1", item)], scope=LISTING)
    assert product["handles"] == {item["inventory_code"]: READABLE}
    with_id = {**item, "id": "1CF5162D-65F0-4758-8505-5483443756F5"}
    (product,) = group_products([_row("gid://shopify/Product/1", with_id)], scope=LISTING)
    assert product["handles"]["1cf5162d-65f0-4758-8505-5483443756f5"] == READABLE
    assert product["catalogue_ids"] == [item["catalogue_id"]]
    with pytest.raises(ValueError):
        group_products([], scope="everything")


def test_seo_scope_is_unchanged_and_never_touches_the_address() -> None:
    item, gid = _card(), "gid://shopify/Product/1"
    client = ListingShopify({gid: _snapshot(item, gid, handle=OLD)})
    report = asyncio.run(resync_seo_text(group_products([_row(gid, item)]), client=client,
                                         apply=True, sleep=_no_sleep))
    assert report["counts"] == {"UPDATED": 1}
    (_, payload), = client.updates
    assert set(payload) == {"seo"}


def test_retryable_error_on_listing_write_is_reported() -> None:
    item, gid = _card(), "gid://shopify/Product/1"

    class Failing(ListingShopify):
        async def update_product(self, *, product_id, product):
            raise ShopifyApiError("Shopify is unavailable", retryable=False)

    client = Failing({gid: _snapshot(item, gid, handle=OLD)})
    report = _resync([_row(gid, item)], client, apply=True)
    assert report["results"][0]["status"] == "ERROR"
    assert report["results"][0]["write_sent"] is True


def test_pooled_listing_carrying_the_anchor_copys_uuid_takes_its_address() -> None:
    # 12 Dec 2026 live run: 19 pooled listings store the anchor copy's
    # inventory id (UUID), not its INV code, in drop_rate.inventory_id.
    anchor = _card(inventory_code="INV-1CF5162D65F0475885055483443756F5",
                   id="1cf5162d-65f0-4758-8505-5483443756f5")
    member = _card(inventory_code="INV-5328F594CA154E2D8539C6652A7BB5AD",
                   id="5328f594-ca15-4e2d-8539-c6652a7bb5ad")
    gid = "gid://shopify/Product/9"
    snapshot = _snapshot(anchor, gid, handle="drop-rate-inv-1cf5162d65f0475885055483443756f5",
                         inventory_id="1cf5162d-65f0-4758-8505-5483443756f5")
    snapshot["variants"]["nodes"][0]["inventoryItem"]["sku"] = "DRP-POOL"
    client = ListingShopify({gid: snapshot})
    report = _resync([_row(gid, anchor, pooled=True, sku="DRP-POOL"),
                      _row(gid, member, pooled=True, sku="DRP-POOL")], client, apply=True)
    assert report["counts"] == {"UPDATED": 1}
    assert client.updates[0][1]["handle"].endswith("-1cf516")
