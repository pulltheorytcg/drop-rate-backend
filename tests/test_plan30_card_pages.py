"""Plan 30 part 2: card and set pages (Shopify metaobject pages) built from our own data."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app import card_pages as cp

NOW = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)


def _card(provider_id="OP09-119", number="OP09-119", name="Monkey.D.Luffy", language="English",
          price=None, stock=(), set_name="BOOSTER PACK -EMPERORS IN THE NEW WORLD- [OP-09]", rarity="SecretRare"):
    card = {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": language,
            "provider_id": provider_id, "set_id": "569109", "name": name, "card_number": number, "number": number,
            "name_en": name, "rarity": rarity, "set_name": set_name, "set_name_en": set_name, "release_date": None,
            "stock": list(stock)}
    card["key"] = "|".join((card["provider"], card["system_code"], language, provider_id))
    card["price"] = price
    return card


EBAY = {"market_value_minor": 4250, "source": "EBAY_ASKING", "label": "eBay asking · 5 sellers",
        "seller_count": 5, "checked_at": NOW - timedelta(days=1)}
NONE = {"market_value_minor": None, "source": None, "label": "No value yet", "seller_count": None, "checked_at": None}


# --- Names, codes and addresses ----------------------------------------------

@pytest.mark.parametrize(("name", "title", "code"), [
    ("BOOSTER PACK -EMPERORS IN THE NEW WORLD- [OP-09]", "Emperors in the New World (OP-09)", "OP-09"),
    ("ブースターパック 新たなる皇帝【OP-09】", "ブースターパック 新たなる皇帝 (OP-09)", "OP-09"),
    ("EXTRA BOOSTER -ONE PIECE HEROINES EDITION- [EB-03]", "One Piece Heroines Edition (EB-03)", "EB-03"),
    ("Premium Booster", "Premium Booster", ""),
])
def test_set_titles_and_codes(name, title, code) -> None:
    assert cp.set_title(name) == title
    assert cp.set_code(name) == code


def test_card_and_set_addresses_are_readable_and_tell_printings_apart() -> None:
    base = _card()
    parallel = _card(provider_id="OP09-119_p2")
    japanese = _card(language="Japanese")
    assert cp.card_handle(base) == "monkey-d-luffy-op09-119-english"
    assert cp.card_handle(parallel) == "monkey-d-luffy-op09-119-parallel-2-english"
    assert cp.card_handle(japanese) == "monkey-d-luffy-op09-119-japanese"
    assert cp.set_handle({"name_en": base["set_name"], "language": "English"}) == \
        "emperors-in-the-new-world-op-09-english"


def test_one_page_per_printing_prefers_punk_records_and_keeps_bandai_only_sets() -> None:
    rows = [
        {"provider": "Bandai Official", "system_code": "S", "language": "English", "provider_id": "OP09-119"},
        {"provider": "Punk Records", "system_code": "S", "language": "English", "provider_id": "OP09-119"},
        {"provider": "Bandai Official", "system_code": "S", "language": "English", "provider_id": "OP18-098"},
    ]
    chosen = {(r["provider_id"], r["provider"]) for r in cp.choose_printings(rows)}
    assert chosen == {("OP09-119", "Punk Records"), ("OP18-098", "Bandai Official")}


# --- Page fields ---------------------------------------------------------------

def test_priced_card_shows_price_with_its_evidence_and_is_searchable() -> None:
    fields = cp.card_fields(_card(price=EBAY, stock=["gid://shopify/Product/1"]), set_gid="gid://shopify/Metaobject/9",
                            related=["gid://shopify/Metaobject/2"], now=NOW)
    assert fields["price_gbp"] == "42.50"
    # Owner decisions 19 Dec 2026: the page text carries the price only, never the source or a date;
    # the structured price_checked field keeps the date.
    assert fields["price_basis"] == "" and fields["price_sellers"] == ""
    assert "eBay" not in json.dumps(fields) and "Cardmarket" not in json.dumps(fields)
    assert "UK price: £42.50." in fields["intro"]
    assert "checked" not in fields["intro"] and "2026-12-12" not in fields["intro"]
    assert fields["price_checked"] == "2026-12-12"
    assert fields["noindex"] == "false"
    assert json.loads(fields["in_stock"]) == ["gid://shopify/Product/1"]
    assert "£42.50" in fields["intro"] and "1 copy in stock" in fields["intro"]
    assert len(fields["seo_title"]) <= 70 and len(fields["seo_description"]) <= 320
    assert fields["rarity"] == "Secret Rare"


def test_card_without_price_or_stock_shows_no_price_and_is_hidden_from_search() -> None:
    fields = cp.card_fields(_card(price=NONE), set_gid=None, related=[], now=NOW)
    assert fields["price_gbp"] == "" and fields["price_basis"] == ""
    assert fields["noindex"] == "true"
    assert "Sell yours" in fields["intro"]


def test_digest_changes_only_when_the_data_changes() -> None:
    a = cp.card_fields(_card(price=EBAY), set_gid=None, related=[], now=NOW)
    b = cp.card_fields(_card(price=EBAY), set_gid=None, related=[], now=NOW + timedelta(hours=5))
    c = cp.card_fields(_card(price={**EBAY, "market_value_minor": 4300}), set_gid=None, related=[], now=NOW)
    assert a["data_digest"] == b["data_digest"] != c["data_digest"]


def test_set_page_lists_cards_and_top_ten_by_value() -> None:
    cards = [_card(provider_id=f"OP09-{n:03d}", number=f"OP09-{n:03d}",
                   price={**EBAY, "market_value_minor": n * 100}) for n in range(1, 13)]
    cards.append(_card(provider_id="OP09-200", number="OP09-200", price=NONE))
    gids = {c["key"]: f"gid://shopify/Metaobject/{i}" for i, c in enumerate(cards)}
    fields = cp.set_fields({"name_en": cards[0]["set_name"], "language": "English",
                            "system_code": "ONE_PIECE_CARD_GAME"}, cards, gids, now=NOW)
    assert fields["card_count"] == "13" and fields["priced_count"] == "12"
    top = json.loads(fields["top_cards"])
    assert len(top) == 10 and top[0] == gids[cards[11]["key"]]
    assert "OP09-012 at £12.00" in fields["intro"]
    assert fields["code"] == "OP-09"


def test_related_cards_are_priced_neighbours_in_the_same_set() -> None:
    cards = [_card(provider_id=f"OP09-{n:03d}", number=f"OP09-{n:03d}",
                   price=EBAY if n % 2 else NONE) for n in range(1, 20)]
    related = cp.related_cards(cards, 9)
    assert len(related) == 6
    assert all((c["price"] or {}).get("market_value_minor") for c in related)


# --- Writing to Shopify ------------------------------------------------------------

class Shopify:
    def __init__(self, *, ready=True, errors=None, corrupt=False):
        self.ready, self.errors, self.corrupt = ready, errors, corrupt
        self.pages: dict[tuple, dict] = {}
        self.writes: list[tuple] = []
        self.list_calls = 0
        self.lookups = 0
        self.product_links: dict[str, str] = {}
        self.link_writes: list[tuple] = []
        self.link_errors = None

    @asynccontextmanager
    async def session(self):
        yield self

    async def graphql(self, *, query, variables=None):
        if "metaobjectDefinitions" in query:
            types = [{"type": "card"}, {"type": "card_set"}] if self.ready else []
            return {"metaobjectDefinitions": {"nodes": types}}
        if "metaobjects(type:" in query:
            self.list_calls += 1
            nodes = [{"id": page["id"], "handle": h, "field": {"value": page["digest"]}}
                     for (t, h), page in self.pages.items() if t == variables["type"]]
            return {"metaobjects": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}
        if "nodes(ids:" in query:
            return {"nodes": [{"id": gid, "metafield": ({"value": self.product_links[gid]}
                                                        if gid in self.product_links else None)}
                              for gid in variables["ids"]]}
        if "metafieldsSet" in query:
            if self.link_errors:
                return {"metafieldsSet": {"metafields": [], "userErrors": self.link_errors}}
            for m in variables["metafields"]:
                assert (m["namespace"], m["key"], m["type"]) == ("drop_rate", "card_page", "single_line_text_field")
                self.product_links[m["ownerId"]] = m["value"]
                self.link_writes.append((m["ownerId"], m["value"]))
            return {"metafieldsSet": {"metafields": [{"key": "card_page", "value": m["value"]}
                                                     for m in variables["metafields"]], "userErrors": []}}
        handle = variables["handle"]
        key = (handle["type"], handle["handle"])
        if "metaobjectByHandle" in query:
            self.lookups += 1
            page = self.pages.get(key)
            return {"metaobjectByHandle": page and {"id": page["id"], "field": {"value": page["digest"]}}}
        if self.errors:
            return {"metaobjectUpsert": {"userErrors": self.errors}}
        fields = {f["key"]: f["value"] for f in variables["metaobject"]["fields"]}
        assert variables["metaobject"]["capabilities"] == {"publishable": {"status": "ACTIVE"}}
        page = self.pages.setdefault(key, {"id": f"gid://shopify/Metaobject/{len(self.pages) + 1}"})
        page["digest"] = fields["data_digest"]
        page["fields"] = fields
        self.writes.append(key)
        echoed = dict(fields, data_digest="other") if self.corrupt else fields
        return {"metaobjectUpsert": {"metaobject": {"id": page["id"], "handle": key[1],
                                                    "fields": [{"key": k, "value": v} for k, v in echoed.items()]},
                                     "userErrors": []}}


def _fields(**overrides):
    return cp.card_fields(_card(price=EBAY, **overrides), set_gid=None, related=[], now=NOW)


def test_upsert_writes_once_and_skips_unchanged_pages() -> None:
    shop = Shopify()
    gid, wrote = asyncio.run(cp.upsert(shop, "card", "h", _fields()))
    assert wrote and gid
    again = asyncio.run(cp.upsert(shop, "card", "h", _fields()))
    assert again == (gid, False)
    assert shop.writes == [("card", "h")]


def test_new_page_without_price_or_stock_is_not_created_but_an_existing_one_is_updated() -> None:
    shop = Shopify()
    assert asyncio.run(cp.upsert(shop, "card", "h", _fields(), create=False)) == (None, False)
    assert shop.writes == []
    asyncio.run(cp.upsert(shop, "card", "h", _fields()))
    hidden = cp.card_fields(_card(price=NONE), set_gid=None, related=[], now=NOW)
    gid, wrote = asyncio.run(cp.upsert(shop, "card", "h", hidden, create=False))
    assert wrote and shop.pages[("card", "h")]["fields"]["noindex"] == "true"


def test_shopify_refusal_or_bad_read_back_fails_closed() -> None:
    with pytest.raises(RuntimeError, match="refused"):
        asyncio.run(cp.upsert(Shopify(errors=[{"message": "bad"}]), "card", "h", _fields()))
    with pytest.raises(RuntimeError, match="read-back"):
        asyncio.run(cp.upsert(Shopify(corrupt=True), "card", "h", _fields()))


class Db:
    def __init__(self, cards):
        self.cards = cards

    async def fetch(self, sql, *args):
        if sql == cp.STOCKED_SETS_SQL:
            return [{"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
                     "set_id": "569109"}]
        if sql == cp.CARDS_SQL:
            return [dict(c) for c in self.cards]
        if sql == cp.STOCK_SQL:
            return [{"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
                     "provider_id": "OP09-002", "product": "gid://shopify/Product/77",
                     "catalogue_set": "Emperors in the New World"},
                    {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
                     "provider_id": "OP09-003", "product": "gid://shopify/Product/78",
                     "catalogue_set": "PRB02 - One Piece Card the Best Vol. 2"}]
        return []  # names, asking and quotes: none


@pytest.fixture
def world(monkeypatch):
    rows = [{"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
             "provider_id": f"OP09-{n:03d}", "set_id": "569109", "name": f"Card {n}", "card_number": f"OP09-{n:03d}",
             "rarity": "Rare", "set_name": "BOOSTER PACK -EMPERORS IN THE NEW WORLD- [OP-09]", "release_date": None,
             "name_en": f"Card {n}"} for n in range(1, 4)]
    db = Db(rows)

    @asynccontextmanager
    async def fake_user_connection(pool, user_id, request_id, *, readonly_snapshot=False):
        assert readonly_snapshot
        yield db

    async def fake_prices(connection, cards, *, now):
        return {c["key"]: (EBAY if c["provider_id"] == "OP09-001" else NONE) for c in cards}

    monkeypatch.setattr(cp, "user_connection", fake_user_connection)
    monkeypatch.setattr(cp, "price_printings", fake_prices)
    fake_progress(monkeypatch)
    return db


def fake_progress(monkeypatch, store=None):
    """Today's pass progress kept in memory (the real one is a database row)."""
    from app import card_pages_progress as progress
    store = {} if store is None else store

    async def get(_pool, _actor, on):
        row = store.get(on) or {}
        return {"done": set(row.get("done", ())), "coverage": dict(row.get("coverage", {})),
                "finished_at": row.get("finished_at"), "started_at": None}

    async def mark(_pool, _actor, on, handles, coverage):
        row = store.setdefault(on, {"done": set(), "coverage": {}})
        row["done"] = set(row.get("done", ())) | set(handles)
        row.setdefault("coverage", {}).update(coverage)
        return len(row["done"])

    async def finish(_pool, _actor, on, report):
        store.setdefault(on, {"done": set(), "coverage": {}})["finished_at"] = "now"
        store[on]["report"] = report

    monkeypatch.setattr(progress, "get", get)
    monkeypatch.setattr(progress, "mark", mark)
    monkeypatch.setattr(progress, "finish", finish)
    return store


async def _no_sleep(_seconds):
    return None


def test_dry_run_counts_the_batch_and_writes_nothing(world) -> None:
    report = asyncio.run(cp.run_pass(object(), None, uuid4(), apply=False, now=NOW))
    assert report["mode"] == "DRY_RUN"
    assert report["counts"]["cards"] == 3 and report["counts"]["cards_priced"] == 1
    assert report["counts"]["cards_in_stock"] == 1 and report["counts"]["cards_indexable"] == 2


def test_apply_refuses_until_the_shopify_page_types_exist(world) -> None:
    with pytest.raises(cp.CardPagesNotReady):
        asyncio.run(cp.run_pass(object(), Shopify(ready=False), uuid4(), apply=True, now=NOW, sleep=_no_sleep))


def test_apply_creates_only_pages_with_a_price_or_stock_and_is_idempotent(world) -> None:
    shop = Shopify()
    first = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    cards = {h for t, h in shop.pages if t == "card"}
    assert cards == {"card-1-op09-001-english", "card-2-op09-002-english"}  # 003: no price, no stock
    assert ("card_set", "emperors-in-the-new-world-op-09-english") in shop.pages
    assert first["counts"]["errors"] == 0
    second = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    # The night after, new cards' neighbours fill in; the night after that nothing changes.
    third_writes = len(shop.writes)
    asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    assert len(shop.writes) == third_writes
    assert second["counts"]["errors"] == 0


def test_a_failed_page_is_counted_and_never_stops_the_pass(world) -> None:
    shop = Shopify(errors=[{"message": "bad"}])
    report = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    assert report["counts"]["errors"] > 0 and report["counts"]["written"] == 0


def test_switch_is_off_by_default(monkeypatch) -> None:
    monkeypatch.delenv(cp.SETTING, raising=False)
    assert cp.enabled() is False
    monkeypatch.setenv(cp.SETTING, "true")
    assert cp.enabled() is True


# --- Founder routes ---------------------------------------------------------------

from test_shopify_one_off_jobs import env  # noqa: E402,F401 - fixture


def test_routes_are_platform_admin_only_and_run_needs_the_confirmation_word(env, world) -> None:
    env.shop = Shopify()
    report = env.client.get("/api/v1/shopify/card-pages/report").json()
    assert report["mode"] == "DRY_RUN" and report["counts"]["cards"] == 3
    assert env.client.post("/api/v1/shopify/card-pages/run", json={"confirm": "yes"}).status_code == 422
    env.role = "OWNER"
    assert env.client.get("/api/v1/shopify/card-pages/report").status_code in {401, 403}
    assert env.shop.writes == []


def test_a_pass_lists_existing_pages_in_bulk_instead_of_one_lookup_per_card(world) -> None:
    shop = Shopify()
    asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    assert shop.lookups == 0
    assert shop.list_calls == 4  # card and card_set, once per pass


@pytest.mark.parametrize(("catalogue", "reference", "shown"), [
    ("Egghead Crisis", "エクストラブースター EGGHEAD CRISIS【EB-04】", True),
    ("PRB02 - One Piece Card the Best Vol. 2", "プレミアムブースター ONE PIECE CARD THE BEST vol.2【PRB-02】", True),
    ("PRB02 - One Piece Card the Best Vol. 2", "スタートデッキ 緑 ウタ【ST-16】", False),
    ("PRB01 - One Piece Card the Best", "ブースターパック 新時代の主役【OP-05】", False),
    ("BOOSTER PACK -ROYAL BLOOD- [OP-10]", "BOOSTER PACK -ROYAL BLOOD- [OP-10]", True),
    ("Starter Deck 14: 3D2Y", "STARTER DECK -3D2Y- [ST-14]", True),
    ("The Azure Sea's Seven", "BOOSTER PACK -THE AZURE SEA’S SEVEN- [OP14-EB04]", True),
    ("OP-14 something", "BOOSTER PACK -THE AZURE SEA’S SEVEN- [OP14-EB04]", True),
])
def test_a_reprint_copy_is_never_shown_as_stock_for_the_original_printing(catalogue, reference, shown) -> None:
    assert cp.stock_matches_set(catalogue, reference) is shown


def test_reprint_copy_is_left_off_the_card_page(world) -> None:
    report = asyncio.run(cp.run_pass(object(), None, uuid4(), apply=False, now=NOW))
    assert report["counts"]["cards_in_stock"] == 1  # OP09-003's PRB02 copy is not counted


def test_long_titles_keep_the_whole_drop_rate_suffix() -> None:
    long = cp.seo_title_text("Donquixote Rosinante OP04-119 Parallel 2 English UK Price £65.84")
    assert long.endswith(" | Drop Rate") and len(long) <= 70 and "| Drop |" not in long
    assert cp.seo_title_text("Seel UK Price") == "Seel UK Price | Drop Rate"


def test_set_page_card_table_lists_every_card_not_just_fifty() -> None:
    cards = [_card(provider_id=f"OP09-{n:03d}", number=f"OP09-{n:03d}",
                   price={**EBAY, "market_value_minor": n * 10} if n % 2 else NONE) for n in range(1, 160)]
    handles = {c["key"]: cp.card_handle(c) for c in cards if (c["price"] or {}).get("market_value_minor")}
    fields = cp.set_fields({"name_en": cards[0]["set_name"], "language": "English",
                            "system_code": "ONE_PIECE_CARD_GAME"}, cards, {}, now=NOW, card_handles=handles)
    table = json.loads(fields["card_table"])
    assert len(table) == 159
    assert table[0] == {"t": "Monkey.D.Luffy", "n": "OP09-001", "r": "Secret Rare", "p": 0.1,
                        "h": "monkey-d-luffy-op09-001-english"}
    assert table[1]["p"] is None and table[1]["h"] is None


def test_stocked_products_link_to_their_card_page_once_and_never_to_a_reprint(world) -> None:
    shop = Shopify()
    first = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    # Product 77 is OP09-002's own copy; product 78 is a PRB02 reprint, never shown as OP09-003 stock.
    assert shop.product_links == {"gid://shopify/Product/77": "card-2-op09-002-english"}
    assert first["counts"]["products_linked"] == 1 and first["counts"]["product_link_errors"] == 0
    asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    assert shop.link_writes == [("gid://shopify/Product/77", "card-2-op09-002-english")]


def test_a_refused_product_link_is_counted_and_pages_still_written(world) -> None:
    shop = Shopify()
    shop.link_errors = [{"field": ["metafields"], "message": "bad"}]
    report = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    assert report["counts"]["product_link_errors"] == 1 and report["counts"]["errors"] == 0
    assert shop.product_links == {}
    assert ("card", "card-2-op09-002-english") in shop.pages


def test_product_links_skip_cards_without_a_page() -> None:
    cards = [dict(_card(provider_id="OP09-001", number="OP09-001"), key="a", stock=["gid://shopify/Product/1"]),
             dict(_card(provider_id="OP09-002", number="OP09-002"), key="b", stock=["gid://shopify/Product/2"])]
    links = cp.product_links(cards, {"a": "gid://shopify/Metaobject/1"})
    assert list(links) == ["gid://shopify/Product/1"]


def test_japanese_names_map_to_english_only_when_the_library_agrees() -> None:
    pairs = [{"jp_name": "ゼフ", "en_name": "Zeff", "pairs": 3},
             {"jp_name": "ルフィ", "en_name": "Monkey.D.Luffy", "pairs": 5},
             {"jp_name": "ルフィ", "en_name": "Luffy", "pairs": 1},      # two English names: not used
             {"jp_name": "ナミ", "en_name": "ナミ", "pairs": 2}]          # no English letters: not used
    assert cp.english_name_map(pairs) == {"ゼフ": "Zeff"}


def test_japanese_set_names_get_their_english_product_words() -> None:
    assert cp.english_set_name("ブースターパック 神の島の冒険【OP-15】") == "Booster Pack [OP-15]"
    assert cp.set_title(cp.english_set_name("ブースターパック 神の島の冒険【OP-15】")) == "Booster Pack (OP-15)"
    assert cp.english_set_name("プロモーションカード") == "Promotion Cards"
    assert cp.english_set_name("限定商品収録カード") == "Limited Product Cards"
    assert cp.english_set_name("BOOSTER PACK -EMPERORS IN THE NEW WORLD- [OP-09]") == \
        "BOOSTER PACK -EMPERORS IN THE NEW WORLD- [OP-09]"
    assert cp.english_set_name("知らないセット") == "知らないセット"


def test_existing_pages_keep_their_address_and_a_shared_one_goes_to_one_set_only() -> None:
    sets = [{"handle": "promotion-cards-japanese", "handle_legacy": "japanese", "set_id": "1"},
            {"handle": "limited-product-cards-japanese", "handle_legacy": "japanese", "set_id": "2"},
            {"handle": "booster-pack-op-15-japanese", "handle_legacy": "op-15-japanese", "set_id": "3"}]
    card = dict(_card(provider_id="EB04-004", number="EB04-004", language="Japanese"), name_en="Zeff",
                handle_legacy="eb04-004-japanese")
    fresh = dict(_card(provider_id="EB04-005", number="EB04-005", language="Japanese"), name_en="Law",
                 handle_legacy="eb04-005-japanese")
    cp.keep_existing_addresses(sets, [card, fresh], {"japanese": 1, "op-15-japanese": 1},
                               {"eb04-004-japanese": 1})
    assert [s["handle"] for s in sets] == ["japanese", "limited-product-cards-japanese", "op-15-japanese"]
    assert cp.card_handle(card) == "eb04-004-japanese"     # existing page: same address, English title
    assert cp.card_handle(fresh) == "law-eb04-005-japanese"  # new page: English address
    assert cp.card_title(card) == "Zeff EB04-004 Japanese"


def test_mixed_japanese_set_names_lose_the_japanese_words() -> None:
    assert cp.english_set_name("エクストラブースター EGGHEAD CRISIS【EB-04】") == "Extra Booster Egghead Crisis [EB-04]"
    assert cp.set_title(cp.english_set_name("エクストラブースター EGGHEAD CRISIS【EB-04】")) == \
        "Extra Booster Egghead Crisis (EB-04)"
    assert cp.english_set_name("プレミアムブースター ONE PIECE CARD THE BEST vol.2【PRB-02】") == \
        "Premium Booster One Piece Card The Best vol.2 [PRB-02]"


def test_combined_english_codes_match_the_japanese_set() -> None:
    assert cp.code_key("OP-14") == cp.code_key("OP14-EB04") == "OP14"
    assert cp.code_key("ST-01") == "ST01" and cp.code_key("") == ""


def test_shortened_titles_never_end_on_a_dangling_word() -> None:
    title = cp.seo_title_text("Emperors in the New World (OP-09) English Card List & UK Prices")
    assert title == "Emperors in the New World (OP-09) English Card List | Drop Rate"
    assert len(title) <= 70
