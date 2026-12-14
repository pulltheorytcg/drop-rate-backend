"""Plan 31: Japanese Pokémon card and set pages, and links between language versions.

All names, prices and counts here are invented test data.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app import card_pages as cp
from app import tcg_series
from test_plan30_card_pages import EBAY, NONE, Shopify, _no_sleep

NOW = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)
TCGDEX = "TCGdex"


def _row(set_id, number, name, *, provider_id=None, set_name="黒炎の支配者", release=date(2023, 7, 28)):
    return {"provider": TCGDEX, "system_code": "POKEMON_TCG", "language": "Japanese",
            "provider_id": provider_id or f"{set_id}-{number[:3]}", "set_id": set_id, "name": name,
            "card_number": number, "rarity": "Double rare", "set_name": set_name, "release_date": release,
            "name_en": "Clashing English id name"}


class Db:
    """Two stocked/known Japanese Pokémon sets, one set with no English name."""

    def __init__(self, rows, *, stocked=("SV3",), catalogue=(), stock=()):
        self.rows, self.stocked, self.catalogue, self.stock = rows, stocked, list(catalogue), list(stock)
        self.calls: list[str] = []

    async def fetch(self, sql, *args):
        self.calls.append(sql)
        if sql == cp.STOCKED_SETS_SQL:
            return [{"provider": TCGDEX, "system_code": "POKEMON_TCG", "language": "Japanese", "set_id": s}
                    for s in self.stocked]
        if sql == cp.JP_POKEMON_SETS_SQL:
            wanted = set(args[0])
            return [{"provider": TCGDEX, "system_code": "POKEMON_TCG", "language": "Japanese", "set_id": s}
                    for s in sorted({r["set_id"] for r in self.rows}) if s in wanted]
        if sql == cp.CARDS_SQL:
            return [dict(r) for r in self.rows]
        if sql == cp.JP_POKEMON_CATALOGUE_NAMES_SQL:
            return self.catalogue
        if sql == cp.STOCK_SQL:
            return self.stock
        if sql == cp.NAME_PAIRS_SQL:
            raise AssertionError("Pokémon must not borrow English names by shared printing id")
        return []


def _world(monkeypatch, db, prices):
    @asynccontextmanager
    async def fake_user_connection(pool, user_id, request_id, *, readonly_snapshot=False):
        assert readonly_snapshot
        yield db

    async def fake_prices(connection, cards, *, now):
        return {c["key"]: prices.get(c["provider_id"], NONE) for c in cards}

    monkeypatch.setattr(cp, "user_connection", fake_user_connection)
    monkeypatch.setattr(cp, "price_printings", fake_prices)
    from test_plan30_card_pages import fake_progress
    fake_progress(monkeypatch)


ROWS = [
    _row("SV3", "020/108", "コオリッポex"),
    _row("SV3", "021/108", "ふしぎなアメ"),  # an item: the species list cannot name it
    _row("SV3", "022/108", "リザードンex"),
    _row("SV2a", "006/165", "リザードンex", set_name="ポケモンカード151", release=date(2023, 6, 16)),
    _row("S6K", "045/70", "マタドガス", set_name="漆黒のガイスト", release=date(2021, 4, 23)),
]


def test_japanese_pokemon_cards_get_english_names_set_names_and_language(monkeypatch) -> None:
    db = Db(ROWS, catalogue=[{"provider": TCGDEX, "provider_id": "SV3-021", "name": "Rare Candy"}])
    _world(monkeypatch, db, {"SV3-020": EBAY})
    batch = asyncio.run(cp.load_batch(db, now=NOW))
    cards = {c["provider_id"]: c for c in batch["cards"]}
    eiscue = cards["SV3-020"]
    assert eiscue["name_en"] == "Eiscue ex" and eiscue["named"]
    assert cp.card_title(eiscue) == "Eiscue ex 020/108 SV3 Japanese"
    assert cp.card_handle(eiscue) == "eiscue-ex-020-108-sv3-japanese"
    assert eiscue["set_name_en"] == "Ruler of the Black Flame (SV3)"
    assert cards["SV3-021"]["name_en"] == "Rare Candy"  # our own catalogue's name for that exact printing
    # The same card number in another set is another page (Pokémon numbers repeat across sets).
    assert cp.card_handle(cards["SV2a-006"]) == "charizard-ex-006-165-sv2a-japanese"
    assert "S6K-045" not in cards and batch["unnamed_sets"] == ["POKEMON_TCG/Japanese/S6K"]
    sets = {s["set_id"]: s for s in batch["sets"]}
    assert sets["SV3"]["handle"] == "ruler-of-the-black-flame-sv3-japanese"
    assert [s["set_id"] for s in batch["sets"]] == ["SV3", "SV2a"]  # stocked first, then newest
    fields = cp.card_fields(eiscue, set_gid=None, related=[], now=NOW)
    assert fields["language"] == "Japanese" and fields["game"] == "Pokémon Trading Card Game"
    assert "Japanese-language card" in fields["intro"] and "コオリッポex" in fields["intro"]
    set_page = cp.set_fields(sets["SV3"], sets["SV3"]["cards"], {}, now=NOW)
    assert set_page["code"] == "SV3" and set_page["language"] == "Japanese"
    assert set_page["seo_title"].startswith("Ruler of the Black Flame (SV3) Japanese")


def test_a_card_without_an_english_name_gets_no_page_but_stays_in_its_set_list(monkeypatch) -> None:
    db = Db(ROWS)  # no catalogue name for ふしぎなアメ
    _world(monkeypatch, db, {"SV3-020": EBAY, "SV3-021": EBAY})
    shop = Shopify()
    report = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    handles = {h for t, h in shop.pages if t == "card"}
    assert "eiscue-ex-020-108-sv3-japanese" in handles
    assert not any("021-108" in h for h in handles)
    table = shop.pages[("card_set", "ruler-of-the-black-flame-sv3-japanese")]["fields"]["card_table"]
    assert "ふしぎなアメ" in table  # listed by its printed name, with no link
    group = report["counts"]["by_group"]["POKEMON_TCG/Japanese"]
    assert group["cards"] == 4 and group["cards_named"] == 3
    assert report["counts"]["errors"] == 0


def test_no_current_price_is_said_plainly_and_the_page_is_not_made_without_stock(monkeypatch) -> None:
    db = Db(ROWS[:1], stock=[{"provider": TCGDEX, "system_code": "POKEMON_TCG", "language": "Japanese",
                              "provider_id": "SV3-020", "product": "gid://shopify/Product/5",
                              "catalogue_set": "Ruler of the Black Flame"}])
    _world(monkeypatch, db, {})
    batch = asyncio.run(cp.load_batch(db, now=NOW))
    card = batch["cards"][0]
    assert card["stock"] == ["gid://shopify/Product/5"]
    fields = cp.card_fields(card, set_gid=None, related=[], now=NOW)
    assert fields["price_gbp"] == "" and "No current UK price" in fields["intro"]
    assert fields["noindex"] == "false"  # held in stock, so it is a real page
    card["stock"] = []
    assert cp.card_fields(card, set_gid=None, related=[], now=NOW)["noindex"] == "true"


def test_new_pages_arrive_in_nightly_batches_and_existing_pages_always_refresh(monkeypatch) -> None:
    rows = [_row("SV3", f"{n:03d}/108", "コオリッポex", provider_id=f"SV3-{n:03d}") for n in range(1, 6)]
    rows += [_row("SV2a", f"{n:03d}/165", "ピカチュウ", provider_id=f"SV2a-{n:03d}",
                  set_name="ポケモンカード151", release=date(2023, 6, 16)) for n in range(1, 4)]
    db = Db(rows)
    _world(monkeypatch, db, {r["provider_id"]: EBAY for r in rows})
    shop = Shopify()
    first = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, new_pages=4, now=NOW, sleep=_no_sleep))
    assert first["counts"]["created"] == 4  # the SV3 set page and three of its cards
    assert ("card_set", "pokemon-card-151-sv2a-japanese") not in shop.pages
    assert first["counts"]["sets_deferred"] == 1
    assert len([h for t, h in shop.pages if t == "card"]) == 3
    second = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, new_pages=4, now=NOW, sleep=_no_sleep))
    assert second["counts"]["created"] == 4
    third = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, new_pages=4, now=NOW, sleep=_no_sleep))
    assert {h for t, h in shop.pages if t == "card"} >= {f"pikachu-{n:03d}-165-sv2a-japanese" for n in range(1, 4)}
    assert third["counts"]["errors"] == 0
    # With no new pages allowed, existing pages are still refreshed and none is made.
    before = len(shop.pages)
    zero = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, new_pages=0, now=NOW, sleep=_no_sleep))
    assert zero["counts"]["created"] == 0 and len(shop.pages) == before


def test_the_nightly_new_page_setting(monkeypatch) -> None:
    monkeypatch.delenv(cp.NEW_PAGES_SETTING, raising=False)
    assert cp.new_pages_per_pass() == cp.NEW_PAGES_DEFAULT
    monkeypatch.setenv(cp.NEW_PAGES_SETTING, "250")
    assert cp.new_pages_per_pass() == 250
    monkeypatch.setenv(cp.NEW_PAGES_SETTING, "lots")
    assert cp.new_pages_per_pass() == cp.NEW_PAGES_DEFAULT


def test_every_english_set_name_is_the_catalogue_spelling() -> None:
    known = tcg_series._POKEMON_JAPANESE
    for set_id, name in cp.JP_POKEMON_SET_NAMES.items():
        assert tcg_series._key(name) in known, (set_id, name)
    assert len(cp.JP_POKEMON_SET_NAMES) == len(known)


@pytest.mark.parametrize(("quotes", "finish"), [
    ([{"source": "TCGDEX_CARDMARKET", "finish": "Holofoil"}], "Holofoil"),
    ([{"source": "TCGDEX_CARDMARKET", "finish": "Normal"},
      {"source": "TCGDEX_CARDMARKET_VARIANT", "finish": "Normal"}], "Normal"),
    ([{"source": "TCGDEX_CARDMARKET", "finish": "Normal"},
      {"source": "TCGDEX_CARDMARKET", "finish": "Reverse Holofoil"}], None),
    ([{"source": "TCGDEX_CARDMARKET", "finish": "Holofoil", "physical_valuation_eligible": False}], None),
    (None, None),
])
def test_a_pokemon_printing_is_priced_only_in_its_single_quoted_finish(quotes, finish) -> None:
    assert cp.single_finish(quotes) == finish


class PriceDb:
    def __init__(self, quotes, checked, asking):
        self.quotes, self.checked, self.asking = quotes, checked, asking

    async def fetch(self, sql, *args):
        from app.reference_asking_display import ASKING_DISPLAY_SQL
        if sql == ASKING_DISPLAY_SQL:
            return [self.asking] if self.asking else []
        return [{"provider": TCGDEX, "system_code": "POKEMON_TCG", "language": "Japanese",
                 "provider_id": "SV3-020", "quotes": self.quotes, "pricing_updated_at": self.checked}]


def _priced(monkeypatch, quotes, checked, asking_view=None):
    from app import reference_asking_display
    monkeypatch.setattr(reference_asking_display, "asking_estimate_view", lambda record, now: asking_view)
    card = {"provider": TCGDEX, "system_code": "POKEMON_TCG", "language": "Japanese", "provider_id": "SV3-020"}
    card["key"] = "|".join((card["provider"], card["system_code"], card["language"], card["provider_id"]))
    db = PriceDb(quotes, checked, {"key": card["key"]} if asking_view else None)
    return asyncio.run(cp.price_printings(db, [card], now=NOW))[card["key"]]


QUOTE = [{"source": "TCGDEX_CARDMARKET", "finish": "Holofoil", "price_gbp_minor": 115,
          "reference_language": "Japanese", "physical_valuation_eligible": True}]


def test_a_fresh_cardmarket_quote_prices_the_card_and_an_expired_one_never_does(monkeypatch) -> None:
    fresh = _priced(monkeypatch, QUOTE, NOW - timedelta(days=1))
    assert fresh["market_value_minor"] == 115 and fresh["source"] == "CARDMARKET"
    expired = _priced(monkeypatch, QUOTE, NOW - timedelta(days=14))
    assert expired["market_value_minor"] is None


def test_asking_in_another_finish_is_not_this_cards_price(monkeypatch) -> None:
    view = {"seller_count": 4, "estimate_minor": 900, "finish": "Reverse Holo", "observed_at": NOW}
    decision = _priced(monkeypatch, QUOTE, NOW - timedelta(days=1), view)
    assert decision["market_value_minor"] == 115
    same = dict(view, finish="Holo", estimate_minor=130)
    assert _priced(monkeypatch, QUOTE, NOW - timedelta(days=1), same)["market_value_minor"] == 130


@pytest.mark.parametrize(("stored", "printed"), [
    ("067/83", "067/083"), ("001/63", "001/063"), ("020/108", "020/108"), ("106/100", "106/100"),
    ("SV-P 001", "SV-P 001"), ("", ""),
])
def test_numbers_read_as_printed_on_the_card(stored, printed) -> None:
    assert cp.printed_number(stored) == printed


def test_a_short_stored_number_gets_its_printed_address(monkeypatch) -> None:
    db = Db([_row("M4", "067/83", "ケンタロス", set_name="ニンジャスピナー", release=date(2026, 3, 13))],
            stocked=())
    _world(monkeypatch, db, {})
    card = asyncio.run(cp.load_batch(db, now=NOW))["cards"][0]
    assert card["number"] == "067/083"
    assert cp.card_handle(card) == "tauros-067-083-m4-japanese"
    assert cp.card_title(card) == "Tauros 067/083 M4 Japanese"


@pytest.mark.parametrize(("japanese", "english"), [
    ("リザードンex", "Charizard ex"),
    ("テツノカイナex", "Iron Hands ex"),
    ("メガリザードンXex", "Mega Charizard X ex"),
    ("アローラ ナッシーex", "Alolan Exeggutor ex"),
    ("ロケット団のミュウツーex", "Team Rocket's Mewtwo ex"),
    ("Nのゾロアークex", "N's Zoroark ex"),
    ("ナンジャモのハラバリーex", "Iono's Bellibolt ex"),
    ("シロナのガブリアスex", "Cynthia's Garchomp ex"),
    ("ボスの指令", None),           # Boss's Orders: a trainer card, not an owner's Pokémon
    ("ナンジャモ", None),           # the trainer card itself
    ("ペパーのサンドウィッチ", None),  # an owner, but not a Pokémon
])
def test_japanese_pokemon_names(japanese, english) -> None:
    card = {"provider": TCGDEX, "provider_id": "X-1", "name": japanese}
    assert cp.japanese_pokemon_name(card, {}) == english


# --- Links between the Japanese and English versions -----------------------------

def _op(language, provider_id="OP09-119", name="Monkey.D.Luffy"):
    card = {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": language,
            "provider_id": provider_id, "name_en": name}
    card["key"] = "|".join((card["provider"], card["system_code"], language, provider_id))
    return card


def test_one_piece_language_twins_are_paired_and_pokemon_never_is() -> None:
    en, jp, alone = _op("English"), _op("Japanese"), _op("Japanese", "OP15-001")
    poke_en = {"provider": TCGDEX, "system_code": "POKEMON_TCG", "language": "English", "provider_id": "SV3-020",
               "key": "a"}
    poke_jp = dict(poke_en, language="Japanese", key="b")
    cp.link_twins([en, jp, alone, poke_en, poke_jp])
    assert en["twin"] == jp["key"] and jp["twin"] == en["key"]
    assert "twin" not in alone and "twin" not in poke_en and "twin" not in poke_jp


def test_a_card_page_links_its_other_language_version_first(monkeypatch) -> None:
    from test_plan30_card_pages import Db as OpDb
    base = {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "provider_id": "OP09-001",
            "set_id": "569109", "name": "Card 1", "card_number": "OP09-001", "rarity": "Rare",
            "set_name": "BOOSTER PACK -EMPERORS IN THE NEW WORLD- [OP-09]", "release_date": None, "name_en": "Card 1"}
    rows = [dict(base, language="English"), dict(base, language="Japanese"),
            dict(base, language="English", provider_id="OP09-002", card_number="OP09-002", name="Card 2",
                 name_en="Card 2")]
    db = OpDb(rows)

    async def stocked(sql, *args):
        if sql == cp.STOCKED_SETS_SQL:
            return [{"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": lang,
                     "set_id": "569109"} for lang in ("English", "Japanese")]
        return await OpDb.fetch(db, sql, *args)

    db.fetch = stocked
    _world(monkeypatch, db, {"OP09-001": EBAY, "OP09-002": EBAY})
    shop = Shopify()
    for _ in range(2):  # the second night fills links to pages made on the first
        asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    import json
    english = shop.pages[("card", "card-1-op09-001-english")]["fields"]
    japanese_id = shop.pages[("card", "card-1-op09-001-japanese")]["id"]
    assert json.loads(english["related"])[0] == japanese_id


def test_the_original_printing_owns_a_shared_address_whatever_the_set_order(monkeypatch) -> None:
    from test_plan30_card_pages import Db as OpDb
    base = {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
            "name": "Nami", "card_number": "OP03-003", "rarity": "Rare", "release_date": None, "name_en": "Nami"}
    original = dict(base, provider_id="OP03-003", set_id="569103",
                    set_name="BOOSTER PACK -PILLARS OF STRENGTH- [OP-03]")
    reprint = dict(base, provider_id="OP03-003_r1", set_id="569015", set_name="STARTER DECK -THE SEVEN WARLORDS- [ST-03]")
    db = OpDb([reprint, original])

    async def stocked(sql, *args):
        if sql == cp.STOCKED_SETS_SQL:
            return [{"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
                     "set_id": s} for s in ("569015", "569103")]
        return await OpDb.fetch(db, sql, *args)

    db.fetch = stocked
    _world(monkeypatch, db, {"OP03-003": EBAY, "OP03-003_r1": dict(EBAY, market_value_minor=99)})
    shop = Shopify()
    report = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    page = shop.pages[("card", "nami-op03-003-english")]["fields"]
    assert page["price_gbp"] == "42.50"  # the original's price, not the reprint's
    assert page["set"] == shop.pages[("card_set", "pillars-of-strength-op-03-english")]["id"]
    assert report["counts"]["duplicate_handles"] == 1


@pytest.mark.parametrize(("rarity", "phrase"), [("Uncommon", "is an Uncommon card"), ("Ultra rare", "is an Ultra rare card"),
                                                ("Double rare", "is a Double rare card"), (None, "is a card")])
def test_the_intro_reads_naturally(rarity, phrase) -> None:
    db_card = {"provider": TCGDEX, "system_code": "POKEMON_TCG", "language": "Japanese", "provider_id": "SV3-020",
               "name": "コオリッポex", "name_en": "Eiscue ex", "number": "020/108", "code": "SV3", "rarity": rarity,
               "set_name_en": "Ruler of the Black Flame (SV3)", "price": None, "stock": []}
    assert phrase in cp.card_fields(db_card, set_gid=None, related=[], now=NOW)["intro"]


def test_a_japanese_only_one_piece_card_takes_the_other_librarys_english_name_and_keeps_its_address(monkeypatch) -> None:
    from test_plan30_card_pages import Db as OpDb
    row = {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "Japanese",
           "provider_id": "EB04-009", "set_id": "569401", "name": "ナミ", "card_number": "EB04-009", "rarity": "Rare",
           "set_name": "エクストラブースター EGGHEAD CRISIS【EB-04】", "release_date": None,
           "name_en": None, "name_en_other": "Nami"}
    db = OpDb([row])

    async def stocked(sql, *args):
        if sql == cp.STOCKED_SETS_SQL:
            return [{"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "Japanese",
                     "set_id": "569401"}]
        return await OpDb.fetch(db, sql, *args)

    db.fetch = stocked
    _world(monkeypatch, db, {"EB04-009": EBAY})
    card = asyncio.run(cp.load_batch(db, now=NOW))["cards"][0]
    assert card["name_en"] == "Nami" and cp.card_title(card) == "Nami EB04-009 Japanese"
    fields = cp.card_fields(card, set_gid=None, related=[], now=NOW)
    assert "its Japanese name is ナミ" in fields["intro"] and fields["language"] == "Japanese"
    # A page that already exists under the old address keeps it; a new one gets the English address.
    shop = Shopify()
    shop.pages[("card", "eb04-009-japanese")] = {"id": "gid://shopify/Metaobject/500", "digest": "old"}
    asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    assert ("card", "nami-eb04-009-japanese") not in shop.pages
    assert shop.pages[("card", "eb04-009-japanese")]["fields"]["display_title"] == "Nami EB04-009 Japanese"
    fresh = Shopify()
    asyncio.run(cp.run_pass(object(), fresh, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    assert ("card", "nami-eb04-009-japanese") in fresh.pages


def test_two_different_english_names_in_the_other_library_lend_none() -> None:
    assert "case when count(distinct en.name) = 1" in cp.CARDS_SQL
