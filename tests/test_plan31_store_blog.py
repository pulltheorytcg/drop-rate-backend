"""Plan 31: the store blog written from our own data (made-up numbers only)."""
from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app import store_blog as sb

NOW = datetime(2026, 12, 21, 3, 0, tzinfo=timezone.utc)   # a Monday
TODAY = NOW.date()


EXACT = "CARDTRADER_ONE_PIECE_BLUEPRINT_ENGLISH_CARDMARKET_ID"
NAME_ONLY = "UNIQUE_RELEASE_NAME_NUMBER_IN_BOTH_CHECKLISTS"


def _card(number, price, *, system="ONE_PIECE_CARD_GAME", rarity="Common", stock=(), source="CARDMARKET",
          set_name="BOOSTER PACK -TEST SET- [OP-99]", name=None, basis=EXACT, sellers=None):
    card = {"provider": "P", "system_code": system, "language": "English", "provider_id": number,
            "name_en": name or f"Card {number}", "number": number, "rarity": rarity, "set_name_en": set_name,
            "stock": list(stock)}
    card["key"] = f"P|{system}|English|{number}"
    card["price"] = ({"market_value_minor": price, "source": source, "match_basis": basis,
                      "seller_count": sellers} if price else None)
    return card


def _set(cards, *, released=date(2026, 11, 20), handle="test-set-op-99-english", system="ONE_PIECE_CARD_GAME"):
    return {"system_code": system, "language": "English", "name_en": "BOOSTER PACK -TEST SET- [OP-99]",
            "release_date": released, "handle": handle, "cards": cards}


def _rich_set(**kw):
    cards = [_card(f"OP99-{i:03d}", 40 + i * 30, stock=["gid://shopify/Product/1"] if i == 29 else ())
             for i in range(30)]
    cards.append(_card("OP99-100", 125000, rarity="SecretRare", name="Hero <b>"))
    return _set(cards, **kw)


def _handles(cards):
    return {c["key"]: c["number"].lower() for c in cards}


PRODUCTS = {"gid://shopify/Product/1": {"handle": "card-op99-029", "title": "Card OP99-029"}}


# --- New set ---------------------------------------------------------------------

def test_new_set_post_has_real_figures_links_and_stock():
    entry = _rich_set()
    post = sb.new_set_article(entry, handles=_handles(entry["cards"]), products=PRODUCTS,
                              set_pages={entry["handle"]}, today=TODAY)
    assert post and post["kind"] == "new_set"
    body = post["body"]
    assert "£1,250.00" in body                                    # the top card's real price
    assert "/pages/card/op99-100" in body and "/pages/set/test-set-op-99-english" in body
    assert "/products/card-op99-029" in body                      # in stock, linked
    assert "Hero &lt;b&gt;" in body and "Hero <b>" not in body     # names escaped
    assert "display:none" not in body and "hidden" not in body     # nothing hidden
    assert len(post["seo_title"]) <= 70
    assert "1 of 1" in body and "31 of the 31" in body              # averages and counts say what they rest on


@pytest.mark.parametrize("change", ["thin", "old", "no_page", "future"])
def test_new_set_post_refused_when_thin_old_or_without_a_page(change):
    entry = _rich_set()
    pages = {entry["handle"]}
    if change == "thin":
        entry["cards"] = entry["cards"][:10]
    elif change == "old":
        entry["release_date"] = TODAY - timedelta(days=sb.NEW_SET_DAYS + 1)
    elif change == "no_page":
        pages = set()
    else:
        entry["release_date"] = TODAY + timedelta(days=3)
    assert sb.new_set_article(entry, handles=_handles(entry["cards"]), products={}, set_pages=pages,
                              today=TODAY) is None


def test_first_run_seeds_only_the_newest_new_set_per_game():
    old = _set([], released=date(2025, 1, 1), handle="old")
    newer = _set([], released=date(2026, 12, 1), handle="newer")
    newish = _set([], released=date(2026, 10, 1), handle="newish")
    poke = _set([], released=date(2026, 11, 1), handle="poke", system="POKEMON_TCG")
    post, known = sb.plan_new_sets([old, newer, newish, poke], None, TODAY)
    assert {s["handle"] for s in post} == {"newer", "poke"}
    assert set(known) == {"old", "newish"}


def test_later_runs_post_unknown_new_sets_and_settle_old_ones():
    sets = [_set([], released=date(2026, 12, 10), handle="fresh"), _set([], released=date(2020, 1, 1), handle="back"),
            _set([], released=date(2026, 12, 1), handle="seen")]
    post, known = sb.plan_new_sets(sets, ["seen"], TODAY)
    assert [s["handle"] for s in post] == ["fresh"]
    assert known == ["back"]                # an old set newly added is never posted as new


# --- Movers ----------------------------------------------------------------------

def _movers_cards(n=120, moved=8):
    cards = [_card(f"OP99-{i:03d}", 500) for i in range(n)]
    before = {c["key"]: 500 for c in cards}
    for i in range(moved):
        before[cards[i]["key"]] = 400 if i % 2 else 600   # +25% / -16.7%
    return cards, before


def test_movers_post_needs_seven_days_enough_cards_and_moves():
    cards, before = _movers_cards()
    args = dict(handles=_handles(cards), products={}, today=TODAY, index_handle="one-piece-uk-price-index-december-2026")
    assert sb.movers_article("ONE_PIECE_CARD_GAME", cards, before, history_days=6, **args) is None
    post = sb.movers_article("ONE_PIECE_CARD_GAME", cards, before, history_days=8, **args)
    assert post and "Biggest risers" in post["body"] and "Biggest fallers" in post["body"]
    assert "+25.0%" in post["body"] and "/pages/price-index/one-piece-uk-price-index-december-2026" in post["body"]
    assert post["handle"] == "one-piece-uk-price-movers-2026-week-52"
    few, before_few = _movers_cards(moved=3)
    assert sb.movers_article("ONE_PIECE_CARD_GAME", few, before_few, history_days=8, **args) is None
    small, before_small = _movers_cards(n=50)
    assert sb.movers_article("ONE_PIECE_CARD_GAME", small, before_small, history_days=8, **args) is None


def test_movers_ignore_pennies_and_cards_without_pages():
    cheap = _card("A", 60)
    no_page = _card("B", 900)
    moves = sb.movers([cheap, no_page], {cheap["key"]: 30, no_page["key"]: 300}, {cheap["key"]: "a"})
    assert moves == []


# --- Wanted ----------------------------------------------------------------------

def _wanted(n=10, single=False):
    signals = {"views": 1} if single else {"searches": 0.1, "sold_out": 1}
    return {"cards": [{"handle": f"c{i}", "name": f"Card {i}", "number": str(i), "set_name": "S", "language": "English",
                       "price_minor": 250, **signals} for i in range(n)]}


def test_wanted_post_only_with_enough_linked_cards_and_signals():
    pages = {f"c{i}" for i in range(10)}
    post = sb.wanted_article(_wanted(), pages=pages, today=TODAY)
    assert post and post["body"].count("/pages/card/") == 10
    assert sb.wanted_article(_wanted(single=True), pages=pages, today=TODAY) is None
    assert sb.wanted_article(_wanted(), pages={"c1", "c2"}, today=TODAY) is None
    assert sb.wanted_article({}, pages=pages, today=TODAY) is None


# --- The pass against a fake Shopify ---------------------------------------------------

class FakeShopify:
    def __init__(self, *, blog=False, known=None, articles=(), refuse=False):
        self.blog = {"id": "gid://shopify/Blog/1", "handle": sb.BLOG_HANDLE} if blog else None
        self.known = known
        self.articles = list(articles)
        self.refuse = refuse
        self.calls: list[str] = []

    async def graphql(self, *, query, variables=None):
        name = query.split("(")[0].split()[-1]
        self.calls.append(name)
        if name == "DropRateBlog":
            if not self.blog:
                return {"blogs": {"nodes": []}}
            mf = {"value": json.dumps(self.known)} if self.known is not None else None
            return {"blogs": {"nodes": [{**self.blog, "metafield": mf}]}}
        if name == "DropRateBlogCreate":
            self.blog = {"id": "gid://shopify/Blog/1", "handle": variables["blog"]["handle"]}
            return {"blogCreate": {"blog": self.blog, "userErrors": []}}
        if name == "DropRateBlogArticles":
            return {"blog": {"articles": {"pageInfo": {"hasNextPage": False},
                                          "nodes": [{"handle": h} for h in self.articles]}}}
        if name == "DropRateArticleCreate":
            if self.refuse:
                return {"articleCreate": {"article": None, "userErrors": [{"message": "no"}]}}
            article = variables["article"]
            assert article["isPublished"] is True and article["author"]["name"] == "Drop Rate"
            self.articles.append(article["handle"])
            return {"articleCreate": {"article": {"id": "gid://shopify/Article/9", "handle": article["handle"],
                                                  "isPublished": True}, "userErrors": []}}
        if name == "DropRateBlogKnown":
            self.known = json.loads(variables["metafields"][0]["value"])
            return {"metafieldsSet": {"metafields": [{"id": "m"}], "userErrors": []}}
        if name == "DropRateBlogProducts":
            return {"nodes": [{"id": "gid://shopify/Product/1", "handle": "card-op99-029", "title": "Card OP99-029",
                               "status": "ACTIVE", "onlineStoreUrl": "https://x"}]}
        raise AssertionError(name)


@pytest.fixture
def no_db(monkeypatch):
    async def before(*_a, **_k):
        return {}, {"ONE_PIECE_CARD_GAME": 1}

    async def wanted(*_a, **_k):
        return {}
    monkeypatch.setattr(sb, "week_before", before)
    monkeypatch.setattr(sb, "wanted_data", wanted)


def _run(client, entry, *, apply=True, extra_sets=()):
    sets = [entry, *extra_sets]
    return asyncio.run(sb.run_pass(None, client, uuid4(), sets=sets, cards=entry["cards"],
                                   handles=_handles(entry["cards"]), set_pages={s["handle"] for s in sets},
                                   now=NOW, apply=apply))


def test_first_pass_makes_the_blog_publishes_once_and_remembers_sets(no_db):
    entry = _rich_set()
    old = _set([], released=date(2024, 1, 1), handle="old-set")
    client = FakeShopify()
    result = _run(client, entry, extra_sets=[old])
    assert [p["kind"] for p in result["published"]] == ["new_set"]
    assert result["skipped"]["movers_thin"] == ["ONE_PIECE_CARD_GAME"] and result["skipped"]["wanted_thin"]
    assert set(client.known) == {"old-set", entry["handle"]}
    again = _run(client, entry, extra_sets=[old])        # retry / next night: nothing new
    assert again["published"] == [] and client.calls.count("DropRateArticleCreate") == 1


def test_dry_run_writes_nothing(no_db):
    client = FakeShopify()
    result = _run(client, _rich_set(), apply=False)
    assert result["published"] and result["mode"] == "DRY_RUN"
    assert not {"DropRateBlogCreate", "DropRateArticleCreate", "DropRateBlogKnown"} & set(client.calls)


def test_refused_post_is_reported_and_the_set_tried_again(no_db):
    entry = _rich_set()
    client = FakeShopify(blog=True, known=[], refuse=True)
    result = _run(client, entry)
    assert result["published"] == [] and result["errors"]
    assert entry["handle"] not in (client.known or [])


def test_post_already_on_the_blog_is_not_written_again(no_db):
    entry = _rich_set()
    post = sb.new_set_article(entry, handles=_handles(entry["cards"]), products={}, set_pages={entry["handle"]},
                              today=TODAY)
    client = FakeShopify(blog=True, known=[], articles=[post["handle"]])
    result = _run(client, entry)
    assert result["already"] == [post["handle"]] and "DropRateArticleCreate" not in client.calls
    assert entry["handle"] in client.known


def test_switch_is_off_by_default(monkeypatch):
    monkeypatch.delenv(sb.SETTING, raising=False)
    assert sb.enabled() is False
    monkeypatch.setenv(sb.SETTING, "true")
    assert sb.enabled() is True


def test_founder_routes_are_registered():
    from pathlib import Path
    paths = {route.path for route in sb.founder_router.routes}
    assert paths == {"/api/v1/founder/blog/run", "/api/v1/founder/blog/status"}
    main = (Path(__file__).parents[1] / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    assert "app.include_router(blog_founder_router)" in main


def test_blog_has_its_own_loop_not_the_card_pages_pass():
    from pathlib import Path
    root = Path(__file__).parents[1] / "backend" / "app"
    assert "store_blog.run_loop(" in (root / "main.py").read_text(encoding="utf-8")
    assert "store_blog" not in (root / "card_pages.py").read_text(encoding="utf-8")


def test_loop_skips_while_a_founder_pass_runs(monkeypatch):
    calls = []

    async def fake_run(*_a, **_k):
        calls.append(1)
        return {}

    async def stop_after_first(_seconds):
        if stop_after_first.n:
            raise asyncio.CancelledError
        stop_after_first.n += 1
    stop_after_first.n = 0
    monkeypatch.setenv(sb.SETTING, "true")
    monkeypatch.setattr(sb, "run_from_shopify", fake_run)
    monkeypatch.setattr(sb.asyncio, "sleep", stop_after_first)
    sb.state["running"] = True
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(sb.run_loop(None, None, str(uuid4())))
    finally:
        sb.state["running"] = False
    assert calls == []


@pytest.mark.parametrize("granted,ok", [({"write_content"}, True), ({"write_online_store_pages"}, True),
                                        ({"read_products", "write_metaobjects"}, False)])
def test_scope_check_names_the_missing_permission(granted, ok):
    class Client:
        async def access_scopes(self):
            return granted
    if ok:
        asyncio.run(sb.check_scopes(Client()))
    else:
        with pytest.raises(sb.BlogScopeMissing, match="write_content"):
            asyncio.run(sb.check_scopes(Client()))


@pytest.mark.parametrize("url,ok", [
    ("https://assets.tcgdex.net/ja/SV/SV3/020/high.webp", True),
    ("https://en.onepiece-cardgame.com/images/cardlist/card/OP17-001.png", False),   # SAMPLE mark
    ("https://www.pokemon-card.com/assets/images/card_images/large/SV3/044.jpg", False),  # personal use only
    ("http://assets.tcgdex.net/ja/x/high.webp", False), ("", False), (None, False)])
def test_picture_only_from_unmarked_official_sources(url, ok):
    pic = sb.picture({"image_url": url, "name_en": "Charizard ex", "number": "201/165"})
    assert (pic is not None) == ok
    if ok:
        assert pic["url"] == url and "official card picture" in pic["altText"]   # the stored URL, unaltered


def test_post_carries_the_top_cards_picture_only_when_allowed():
    entry = _rich_set()
    top = max(entry["cards"], key=sb.minor_of)
    args = dict(handles=_handles(entry["cards"]), products={}, set_pages={entry["handle"]}, today=TODAY)
    assert sb.new_set_article(entry, **args)["picture"] is None
    top["image_url"] = "https://assets.tcgdex.net/ja/SV/SV3/020/high.webp"
    post = sb.new_set_article(entry, **args)
    assert post["picture"]["url"] == top["image_url"]
    assert sb.article_input("gid://shopify/Blog/1", post, now=NOW)["image"]["url"] == top["image_url"]
    top["image_url"] = "https://en.onepiece-cardgame.com/images/cardlist/card/OP99-100.png"
    post = sb.new_set_article(entry, **args)
    assert post["picture"] is None and "image" not in sb.article_input("gid://shopify/Blog/1", post, now=NOW)


def test_a_name_and_number_parallel_is_never_named_with_its_price():
    entry = _rich_set()
    entry["cards"].append(_card("EB04-061", 351539, rarity="SecretRare", name="Monkey.D.Luffy (Parallel 2)",
                                basis=NAME_ONLY))
    post = sb.new_set_article(entry, handles=_handles(entry["cards"]), products={}, set_pages={entry["handle"]},
                              today=TODAY)
    assert "3,515.39" not in post["body"] and "Monkey.D.Luffy" not in post["body"]
    assert post["body"].index("Hero &lt;b&gt;") < post["body"].index("Average UK price")  # the firm top card leads
    assert "32 have a UK price" in post["body"] and "31 of the 32" in post["body"]


@pytest.mark.parametrize("price,ok", [
    ({"market_value_minor": 500, "source": "EBAY_ASKING", "seller_count": 3}, True),
    ({"market_value_minor": 500, "source": "EBAY_ASKING", "seller_count": 2}, False),
    ({"market_value_minor": 500, "source": "CARDMARKET", "match_basis": EXACT}, True),
    ({"market_value_minor": 500, "source": "CARDMARKET", "match_basis": "TCGDEX_CARD_CARDMARKET_ID"}, True),
    ({"market_value_minor": 500, "source": "CARDMARKET",
      "match_basis": "OFFICIAL_JP_EN_BASE_ID_AND_UNIQUE_NONENGLISH_MARKET_PRODUCT"}, True),
    ({"market_value_minor": 500, "source": "CARDMARKET", "match_basis": NAME_ONLY}, False),
    ({"market_value_minor": 500, "source": "CARDMARKET", "match_basis": EXACT + "," + NAME_ONLY}, False),
    ({"market_value_minor": 500, "source": "CARDMARKET", "match_basis": "EXACT_PREMIUM_RELEASE_UNIQUE_PRINTING"}, False),
    ({"market_value_minor": 500, "source": "CARDMARKET"}, False),
    ({"market_value_minor": None, "source": "EBAY_ASKING", "seller_count": 9}, False), (None, False)])
def test_which_prices_may_be_quoted(price, ok):
    from app import card_pages as cp
    assert cp.price_quotable(price) is ok


def test_match_basis_marks_tcgdex_quotes_as_the_cards_own_product():
    from app import card_pages as cp
    assert cp.match_basis({"source": "TCGDEX_CARDMARKET"}) == "TCGDEX_CARD_CARDMARKET_ID"
    assert cp.match_basis({"source": "CARDMARKET_BULK_SINGLES", "match_basis": NAME_ONLY}) == NAME_ONLY
    assert cp.match_basis({"source": "CARDMARKET_BULK_SINGLES"}) == "UNKNOWN"


def test_no_headline_for_an_unconfirmed_outlier():
    big = _card("X-1", 351539, basis=NAME_ONLY)
    next_one = _card("X-2", 3616)
    assert sb.outlier(big, [big, next_one]) and not sb.headline_allowed(big, [big, next_one])
    assert sb.headline_allowed(next_one, [big, next_one])


def test_movers_skip_cards_without_a_firm_price():
    loose = _card("A", 900, basis=NAME_ONLY)
    firm = _card("B", 900)
    moves = sb.movers([loose, firm], {loose["key"]: 300, firm["key"]: 300}, {loose["key"]: "a", firm["key"]: "b"})
    assert [m["card"]["number"] for m in moves] == ["B"]


def test_wanted_names_only_ebay_prices_from_three_sellers():
    data = _wanted()
    for i, card in enumerate(data["cards"]):
        card["price_label"] = "eBay asking · 4 sellers" if i == 0 else "Cardmarket"
    post = sb.wanted_article(data, pages={f"c{i}" for i in range(10)}, today=TODAY)
    assert post["body"].count("£2.50") == 1 and "on the card page" in post["body"]


def _w(i, **signals):
    return {"handle": f"c{i}", "name": f"Card {i}", "number": str(i), "set_name": "S", "language": "English",
            "price_minor": 250, "price_label": "Cardmarket", **signals}


@pytest.mark.parametrize("signals,ok", [
    ({"views": 1}, False),                      # a single page view is never demand
    ({"views": 1, "price_change_pct": 12}, True),
    ({"price_change_pct": 30}, False),          # a price rise alone is not demand
    ({"searches": 0.06}, False),
    ({"searches": 0.06, "sold_out": 1}, True),
    ({"views": 2}, True), ({"wants": 2}, True), ({"sold_out": 2}, True), ({"wants": 1}, False)])
def test_which_wanted_cards_qualify(signals, ok):
    assert sb.wanted_qualifies(_w(0, **signals)) is ok


def test_wanted_post_skips_the_week_without_eight_qualifying_cards():
    pages = {f"c{i}" for i in range(20)}
    thin = {"cards": [_w(i, views=1) for i in range(15)]}
    assert sb.wanted_article(thin, pages=pages, today=TODAY) is None
    some = {"cards": [_w(i, views=2) for i in range(7)] + [_w(i, views=1) for i in range(7, 15)]}
    assert sb.wanted_article(some, pages=pages, today=TODAY) is None
    enough = {"cards": [_w(i, views=3, sold_out=1) for i in range(8)]}
    assert sb.wanted_article(enough, pages=pages, today=TODAY) is not None


def test_wanted_post_words_have_no_counts_and_no_single_view_demand():
    data = {"cards": [_w(i, views=1, sold_out=2) for i in range(8)] + [_w(8, views=5, wants=3)]}
    body = sb.wanted_article(data, pages={f"c{i}" for i in range(9)}, today=TODAY)["body"]
    assert "Sold out in our store" in body and "Looked at repeatedly" in body and "Buyers asked for it" in body
    assert body.count("Looked at repeatedly") == 1          # single views on the other cards are not mentioned
    assert not any(f"{n} " in body.split("Why it")[1] for n in ("2 sold", "5 visits", "3 wants"))
