"""Japanese One Piece / Fusion World prices from CardTrader Japanese-language offers (24 Dec 2026)."""
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from app import cardtrader_bulk_guides as bulk
from app import cardtrader_japanese_guides as jp
from app.cardtrader_client import CardTraderApiError
from app.fx import FxQuote

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)

OP_GAME, DBS_GAME = 15, 9
GAMES = [{"id": OP_GAME, "name": "One Piece"}, {"id": DBS_GAME, "name": "Dragon Ball Super"}]
CATEGORIES = [{"id": 192, "game_id": OP_GAME, "name": "One Piece Single Card"},
              {"id": 138, "game_id": DBS_GAME, "name": "Dragon Ball Super Singles"}]
EXPANSIONS = [{"id": 3334, "game_id": OP_GAME, "code": "st05", "name": "ST-05: Starter Deck ONE PIECE FILM edition"},
              {"id": 3328, "game_id": OP_GAME, "code": "st04", "name": "ST-05: Starter Deck Animal Kingdom Pirates"},
              {"id": 4539, "game_id": DBS_GAME, "code": "fb09", "name": "Fusion World: Dual Evolution"},
              {"id": 4603, "game_id": DBS_GAME, "code": "fb09p", "name": "Fusion World: Dual Evolution Pre-Release"}]


def ref(language, provider_id, name, *, provider="Punk Records", system=jp.ONE_PIECE, set_id="s1",
        number=None, rarity="Common", set_name=None, **flags):
    row = {"provider": provider, "system_code": system, "language": language, "provider_id": provider_id,
           "name": name, "set_id": set_id, "card_number": number or provider_id.split(":")[-1].split("_")[0],
           "rarity": rarity, "image_url": None,
           "set_name": set_name or ("スタートデッキ ONE PIECE FILM edition【ST-05】" if language == "Japanese"
                                    else "STARTER DECK -ONE PIECE FILM edition- [ST-05]"),
           "has_detail": False, "has_catalogue": False, "has_any_catalogue": False,
           "existing_catalogue_source": None}
    row.update(flags)
    return row


def fw(language, number, name, *, suffix="", rarity=None, set_name=None, **flags):
    set_id = "584009" if language == "Japanese" else "583009"
    return ref(language, f"{set_id}:{number}{suffix}", name, provider="Bandai Official", system=jp.FUSION,
               set_id=set_id, number=number, rarity=rarity,
               set_name=set_name or ("ブースターパック DUAL EVOLUTION [FB09]" if language == "Japanese"
                                     else "BOOSTER PACK -DUAL EVOLUTION- [FB09]"), **flags)


def bp(bp_id, number, name, *, expansion=3334, category=192, rarity="Common", field="onepiece_rarity"):
    return {"id": bp_id, "name": name, "expansion_id": expansion, "category_id": category,
            "fixed_properties": {"collector_number": number, field: rarity}}


def offer(bp_id, seller, pence, *, language="jp", condition="Near Mint", expansion=3334, graded=False,
          field="onepiece_language", **extra):
    props = {"condition": condition, "signed": False, "altered": False, field: language}
    props.update(extra.pop("props", {}))
    row = {"id": seller * 1000 + bp_id % 1000, "blueprint_id": bp_id, "graded": graded, "bundle_size": None,
           "bundled_quantity": None, "quantity": 1, "price": {"cents": pence, "currency": "GBP"},
           "properties_hash": props, "expansion": {"id": expansion}, "user": {"id": seller},
           "on_vacation": None, "description": "", "tag": ""}
    row.update(extra)
    return row


class Fx:
    def __init__(self):
        self.calls = []

    async def quote(self, *, base_currency, quote_currency, at):
        self.calls.append(base_currency)
        rate = Decimal("1") if base_currency == "GBP" else Decimal("0.85")
        return FxQuote(base_currency, quote_currency, rate, at, at, "ECB_EURO_REFERENCE_RATES")


# --------------------------------------------------------------------------------------- identity

def test_release_codes_come_from_the_printed_bracket_only():
    assert jp.release_code(jp.ONE_PIECE, "師弟の絆【OP-12】") == "OP12"
    assert jp.release_code(jp.ONE_PIECE, "STARTER DECK -Yamato- [ST-09]") == "ST09"
    assert jp.release_code(jp.ONE_PIECE, "プロモーションカード") is None
    assert jp.release_code(jp.ONE_PIECE, "A【OP-01】 B【OP-02】") is None
    assert jp.release_code(jp.FUSION, "スタートデッキEX 気の躍動[FS12]") == "FS12"


def test_only_a_base_row_printed_in_its_own_release_is_a_candidate():
    assert jp.base_number(jp.ONE_PIECE, ref("Japanese", "ST05-001", "シャンクス")) == "ST05-001"
    assert jp.base_number(jp.ONE_PIECE, ref("Japanese", "ST05-001_p1", "シャンクス", number="ST05-001")) is None
    reprint = ref("Japanese", "OP01-120", "シャンクス", set_name="プレミアムブースター【PRB-01】")
    assert jp.base_number(jp.ONE_PIECE, reprint) is None
    assert jp.base_number(jp.FUSION, fw("Japanese", "FB09-001", "孫悟空")) == "FB09-001"
    assert jp.base_number(jp.FUSION, fw("Japanese", "FB09-001", "孫悟空", suffix="_p1")) is None
    other_reprint = fw("Japanese", "FB02-049", "x", set_name="ブースターパック 誇り高き戦闘民族[FB08]")
    assert jp.base_number(jp.FUSION, other_reprint) is None
    assert jp.base_number(jp.ONE_PIECE, ref("Japanese", "ST05-001", "x", provider="Someone")) is None


def test_a_cardtrader_release_needs_its_code_and_title_to_agree():
    assert jp.expansion_code(jp.ONE_PIECE, EXPANSIONS[0]) == "ST05"
    assert jp.expansion_code(jp.ONE_PIECE, EXPANSIONS[1]) is None  # code st04, title ST-05
    assert jp.expansion_code(jp.FUSION, EXPANSIONS[2]) == "FB09"
    assert jp.expansion_code(jp.FUSION, EXPANSIONS[3]) is None  # pre-release promos
    assert jp.expansion_code(jp.FUSION, {"code": "fb09", "name": "Galactic Battle"}) is None


def one_piece_case():
    refs = [ref("Japanese", "ST05-001", "シャンクス", rarity="Leader"),
            ref("Japanese", "ST05-002", "アイン"),
            ref("English", "ST05-001", "Shanks", rarity="Leader"),
            ref("English", "ST05-002", "Ain")]
    blueprints = [bp(11, "ST05-001", "Shanks", rarity="Leader"), bp(12, "ST05-002", "Ain"),
                  bp(13, "ST05-001a", "Shanks", rarity="Alternate Art"),
                  {"id": 14, "name": "Starter Deck", "expansion_id": 3334, "category_id": 195,
                   "fixed_properties": {}}]
    return refs, blueprints


def match(system, refs, blueprints, code="ST05", expansion=EXPANSIONS[0], categories=frozenset({192})):
    english = jp.english_counterparts(system, refs)
    japanese = [r for r in refs if r["language"] == "Japanese"]
    return jp.match_release(system, japanese, english, blueprints, expansion, categories, code)


def test_base_printings_match_their_unique_blueprint():
    refs, blueprints = one_piece_case()
    assert match(jp.ONE_PIECE, refs, blueprints) == {"ST05-001": (11, "Shanks"), "ST05-002": (12, "Ain")}


def test_a_parallel_row_is_never_matched_even_with_one_parallel_blueprint():
    refs, blueprints = one_piece_case()
    refs.append(ref("Japanese", "ST05-001_p1", "シャンクス", number="ST05-001", rarity="Leader"))
    assert "ST05-001_p1" not in match(jp.ONE_PIECE, refs, blueprints)


def test_two_base_blueprints_for_one_number_price_neither():
    refs, blueprints = one_piece_case()
    blueprints.append(bp(15, "ST05-002", "Ain"))
    assert set(match(jp.ONE_PIECE, refs, blueprints)) == {"ST05-001"}


@pytest.mark.parametrize("change", ["name", "rarity", "english_rarity", "two_names", "no_english"])
def test_disagreeing_identity_is_refused(change):
    refs, blueprints = one_piece_case()
    if change == "name":
        blueprints[1]["name"] = "Ain (Film)"
    elif change == "rarity":
        blueprints[1]["fixed_properties"]["onepiece_rarity"] = "Rare"
    elif change == "english_rarity":
        refs[3]["rarity"] = "Rare"
    elif change == "two_names":
        refs.append(ref("English", "ST05-002", "Ein", provider="Bandai Official", rarity="C"))
    else:
        refs.pop(3)
    assert "ST05-002" not in match(jp.ONE_PIECE, refs, blueprints)
    assert "ST05-001" in match(jp.ONE_PIECE, refs, blueprints)


def test_two_checklists_of_the_same_printing_share_the_blueprint():
    refs, blueprints = one_piece_case()
    refs.append(ref("Japanese", "ST05-002", "アイン", provider="Bandai Official", rarity="C"))
    english = jp.english_counterparts(jp.ONE_PIECE, refs)
    japanese = [r for r in refs if r["language"] == "Japanese"]
    found = jp.match_release(jp.ONE_PIECE, japanese, english, blueprints, EXPANSIONS[0], {192}, "ST05")
    assert found["ST05-002"] == (12, "Ain")


def test_fusion_world_matches_without_a_checklist_rarity_and_refuses_conflicts():
    refs = [fw("Japanese", "FB09-069", "ブロリー"), fw("English", "FB09-069", "Broly"),
            fw("Japanese", "FB09-088", "パイクーハン", rarity="UC"), fw("English", "FB09-088", "Paikuhan"),
            fw("Japanese", "FB09-090", "x", rarity="C"), fw("English", "FB09-090", "Y")]
    blueprints = [bp(21, "FB09-069", "Broly", expansion=4539, category=138, rarity="Rare",
                     field="dragonball_rarity"),
                  bp(22, "FB09-088", "Paikuhan", expansion=4539, category=138, rarity="Uncommon",
                     field="dragonball_rarity"),
                  bp(23, "FB09-090", "Y", expansion=4539, category=138, rarity="Rare",
                     field="dragonball_rarity"),
                  bp(24, "FB09-069a", "Broly", expansion=4539, category=138, rarity="Rare",
                     field="dragonball_rarity")]
    found = match(jp.FUSION, refs, blueprints, code="FB09", expansion=EXPANSIONS[2], categories={138})
    assert found == {"584009:FB09-069": (21, "Broly"), "584009:FB09-088": (22, "Paikuhan")}


def test_missing_skips_rows_priced_elsewhere_but_refreshes_its_own():
    assert jp.missing(ref("Japanese", "ST05-001", "x"))
    assert not jp.missing(ref("Japanese", "ST05-001", "x", has_detail=True))
    assert not jp.missing(ref("Japanese", "ST05-001", "x", has_catalogue=True))
    assert not jp.missing(ref("Japanese", "ST05-001", "x", has_any_catalogue=True,
                              existing_catalogue_source="CARDMARKET_BULK_SINGLES"))
    assert jp.missing(ref("Japanese", "ST05-001", "x", has_any_catalogue=True,
                          existing_catalogue_source=jp.SOURCE))
    assert not jp.missing(ref("English", "ST05-001", "x"))


# --------------------------------------------------------------------------------------- offers

async def guide(rows, language="jp", bp_id=12):
    return await bulk.asking_guide({"provider_id": "ST05-002", "name": "アイン", "set_id": "s1",
                                    "card_number": "ST05-002", "set_name": "x"}, bp_id, 3334, rows, Fx(),
                                   NOW, {}, verified_single_blueprint=True, offer_language=language)


@pytest.mark.asyncio
async def test_three_japanese_sellers_give_the_median():
    result = await guide([offer(12, 1, 30), offer(12, 2, 40), offer(12, 3, 50), offer(12, 3, 45)])
    assert result and result[1] == 40 and result[0]["seller_count"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["english", "no_language", "graded", "played", "two_sellers", "spread",
                                 "signed", "bundle", "finish"])
async def test_offers_that_are_not_this_printing_in_japanese_do_not_count(bad):
    rows = [offer(12, 1, 30), offer(12, 2, 40), offer(12, 3, 50)]
    if bad == "english":
        rows[2] = offer(12, 3, 50, language="en")
    elif bad == "no_language":
        rows[2]["properties_hash"].pop("onepiece_language")
    elif bad == "graded":
        rows[2]["graded"] = True
    elif bad == "played":
        rows[2]["properties_hash"]["condition"] = "Played"
    elif bad == "two_sellers":
        rows[2]["user"]["id"] = 1
    elif bad == "spread":
        rows[2]["price"]["cents"] = 500
    elif bad == "signed":
        rows[2]["properties_hash"]["signed"] = True
    elif bad == "bundle":
        rows[2]["bundle_size"] = 4
    else:
        rows[2]["properties_hash"]["onepiece_foil"] = True
        rows[1]["properties_hash"]["onepiece_foil"] = False
    assert await guide(rows) is None


@pytest.mark.asyncio
async def test_the_english_guide_is_unchanged_and_never_counts_japanese_offers():
    english = [offer(12, s, 40, language="en") for s in (1, 2, 3)]
    assert (await guide(english, language="en"))[1] == 40
    assert await guide([offer(12, s, 40) for s in (1, 2, 3)], language="en") is None
    # English offers with no language field still count for the English guide, as before.
    for row in english:
        row["properties_hash"].pop("onepiece_language")
    assert (await guide(english, language="en"))[1] == 40


# --------------------------------------------------------------------------------------- pass

class Db:
    def __init__(self, refs, last=None):
        self.refs, self.last = refs, last
        self.writes, self.receipts = [], []

    @asynccontextmanager
    async def connection(self, *_args, **_kw):
        yield self

    async def fetch(self, sql, *args):
        return self.refs

    async def fetchrow(self, sql, *args):
        return self.last

    async def executemany(self, sql, values):
        assert sql == jp.WRITE_SQL
        self.writes.extend(values)

    async def fetchval(self, sql, *args):
        if sql == jp.RECEIPT_SQL:
            self.receipts.append((args[1], json.loads(args[4])))
            return 1
        return sum(1 for row in self.writes if row[0] == args[0] and row[3] in args[2])


class Client:
    def __init__(self, blueprints, offers, *, fail=None):
        self.blueprints, self.offers, self.fail = blueprints, offers, fail
        self.calls = []

    async def list_games(self):
        self.calls.append("games")
        return GAMES

    async def list_expansions(self):
        self.calls.append("expansions")
        return EXPANSIONS

    async def list_categories(self):
        self.calls.append("categories")
        return CATEGORIES

    async def list_blueprints(self, *, expansion_id):
        self.calls.append(("blueprints", expansion_id))
        if self.fail:
            raise self.fail
        return self.blueprints

    async def list_marketplace_expansion_products(self, *, expansion_id, language):
        self.calls.append(("offers", expansion_id, language))
        return self.offers


@pytest.fixture
def harness(monkeypatch):
    refs, blueprints = one_piece_case()
    db = Db(refs)
    offers = {12: [offer(12, s, 30 + s) for s in (1, 2, 3)], 11: [offer(11, 1, 100)]}
    monkeypatch.setattr(jp, "user_connection", db.connection)

    async def admin(_):
        return None
    monkeypatch.setattr(jp, "require_platform_admin", admin)

    async def no_sleep(_):
        return None
    monkeypatch.setattr(jp.asyncio, "sleep", no_sleep)
    for name in (jp.ENABLED_SETTING, jp.APPLY_SETTING, jp.LIMIT_SETTING, "DROP_RATE_CATALOGUE_BULK_HOLD"):
        monkeypatch.delenv(name, raising=False)
    return db, Client(blueprints, offers)


class Settings:
    cardtrader_api_token = "token-not-real"


@pytest.mark.asyncio
async def test_switch_off_by_default_does_nothing_at_all(harness):
    db, client = harness
    assert await jp.maintenance_pass(None, "actor", Settings(), client=client, fx_provider=Fx(), now=NOW) is None
    assert client.calls == [] and db.writes == [] and db.receipts == []


@pytest.mark.asyncio
async def test_dry_run_reads_jp_offers_and_writes_no_price(harness, monkeypatch):
    db, client = harness
    monkeypatch.setenv(jp.ENABLED_SETTING, "true")
    report = await jp.maintenance_pass(None, "actor", Settings(), client=client, fx_provider=Fx(), now=NOW)
    assert report["dry_run"] is True and report["eligible_quotes"] == 1 and db.writes == []
    assert ("offers", 3334, "jp") in client.calls and report["provider_calls"] == 5
    assert db.receipts and db.receipts[0][0] == "COMPLETE"


@pytest.mark.asyncio
async def test_apply_writes_one_japanese_quote_through_the_guarded_write(harness, monkeypatch):
    db, client = harness
    monkeypatch.setenv(jp.ENABLED_SETTING, "true")
    monkeypatch.setenv(jp.APPLY_SETTING, "true")
    report = await jp.maintenance_pass(None, "actor", Settings(), client=client, fx_provider=Fx(), now=NOW)
    assert report["writes_applied"] == 1 and len(db.writes) == 1
    row = db.writes[0]
    assert row[:4] == ("Punk Records", jp.ONE_PIECE, "Japanese", "ST05-002")
    quote = json.loads(row[4])[0]
    assert quote["source"] == jp.SOURCE == row[15] and quote["offer_language"] == "jp"
    assert quote["reference_language"] == "Japanese" and quote["physical_valuation_eligible"] is False
    assert quote["source_blueprint_id"] == 12 and row[5] == 32 and row[9] == NOW + timedelta(days=7)
    assert (row[10], row[12], row[13]) == ("アイン", "ST05-002", "スタートデッキ ONE PIECE FILM edition【ST-05】")
    assert report["inventory_writes"] == 0 and report["store_price_writes"] == 0


@pytest.mark.asyncio
async def test_a_retry_within_the_hour_does_nothing(harness, monkeypatch):
    db, client = harness
    monkeypatch.setenv(jp.ENABLED_SETTING, "true")
    db.last = {"started_at": NOW - timedelta(minutes=20), "report": json.dumps({"cursor": None})}
    assert (await jp.maintenance_pass(None, "actor", Settings(), client=client, fx_provider=Fx(),
                                      now=NOW))["reason"] == "NOT_DUE"
    assert client.calls == []


@pytest.mark.asyncio
async def test_bulk_hold_stops_it_before_any_call(harness, monkeypatch):
    db, client = harness
    monkeypatch.setenv(jp.ENABLED_SETTING, "true")
    monkeypatch.setenv("DROP_RATE_CATALOGUE_BULK_HOLD", "true")
    report = await jp.maintenance_pass(None, "actor", Settings(), client=client, fx_provider=Fx(), now=NOW)
    assert report["reason"] == "OPERATOR_BULK_HOLD" and client.calls == [] and db.writes == []


@pytest.mark.asyncio
async def test_no_token_no_call(harness, monkeypatch):
    monkeypatch.setenv(jp.ENABLED_SETTING, "true")

    class NoToken:
        cardtrader_api_token = None
    assert (await jp.maintenance_pass(None, "actor", NoToken()))["reason"] == "NO_API_TOKEN"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [CardTraderApiError("rate limited", status_code=429, retryable=True),
                                   CardTraderApiError("refused", status_code=401)])
async def test_a_provider_failure_writes_nothing_and_keeps_the_cursor(harness, monkeypatch, error):
    db, client = harness
    client.fail = error
    monkeypatch.setenv(jp.ENABLED_SETTING, "true")
    monkeypatch.setenv(jp.APPLY_SETTING, "true")
    db.last = {"started_at": NOW - timedelta(hours=2), "report": {"cursor": "previous"}}
    report = await jp.maintenance_pass(None, "actor", Settings(), client=client, fx_provider=Fx(), now=NOW)
    assert db.writes == [] and report["provider_failures"] == 1 and report["cursor"] == "previous"
    assert db.receipts[0][0] == "INCOMPLETE"


@pytest.mark.asyncio
async def test_invalid_provider_data_is_a_counted_failure_not_a_price(harness, monkeypatch):
    db, client = harness
    client.blueprints = []
    monkeypatch.setenv(jp.ENABLED_SETTING, "true")
    monkeypatch.setenv(jp.APPLY_SETTING, "true")
    report = await jp.maintenance_pass(None, "actor", Settings(), client=client, fx_provider=Fx(), now=NOW)
    assert db.writes == [] and report["provider_failures"] == 1


@pytest.mark.asyncio
async def test_a_database_failure_is_caught_and_recorded(harness, monkeypatch):
    db, client = harness
    monkeypatch.setenv(jp.ENABLED_SETTING, "true")

    async def broken(*_):
        raise RuntimeError("database gone")
    db.fetch = broken
    report = await jp.maintenance_pass(None, "actor", Settings(), client=client, fx_provider=Fx(), now=NOW)
    assert report["reason"] == "RuntimeError" and db.receipts[0][0] == "FAILED"


@pytest.mark.asyncio
async def test_the_same_pass_twice_writes_the_same_row_and_dry_to_apply_replays_its_window(harness,
                                                                                          monkeypatch):
    db, client = harness
    monkeypatch.setenv(jp.ENABLED_SETTING, "true")
    monkeypatch.setenv(jp.APPLY_SETTING, "true")
    db.last = {"started_at": NOW - timedelta(hours=2),
               "report": {"dry_run": True, "input_cursor": None, "cursor": f"{jp.ONE_PIECE}:ST05"}}
    first = await jp.maintenance_pass(None, "actor", Settings(), client=client, fx_provider=Fx(), now=NOW)
    assert first["input_cursor"] is None and first["writes_applied"] == 1
    db.last = {"started_at": NOW - timedelta(hours=2), "report": first}
    await jp.maintenance_pass(None, "actor", Settings(), client=client, fx_provider=Fx(), now=NOW)
    assert db.writes[0][:6] == db.writes[1][:6] and db.writes[0][7:] == db.writes[1][7:]


def test_the_write_sql_never_replaces_another_feed_and_checks_identity():
    sql = jp.WRITE_SQL
    assert "r.name=$11 and r.set_id=$12 and r.card_number=$13 and s.name=$14" in sql
    assert "market_value_minor,0)<=0" in sql and "quotes->0->>'source'=$16" in sql


def test_limit_is_bounded():
    assert jp.expansion_limit() == jp.DEFAULT_LIMIT
    with pytest.raises(ValueError):
        import asyncio
        asyncio.run(jp.run_pass(None, "a", None, None, limit=31))


def test_plan_skips_a_release_cardtrader_names_twice_or_wrongly():
    refs, _ = one_piece_case()
    selected, available = jp.plan_releases(refs, GAMES, CATEGORIES, EXPANSIONS)
    assert [row[0] for row in selected] == [f"{jp.ONE_PIECE}:ST05"] and available == 1
    twice = EXPANSIONS + [{"id": 9999, "game_id": OP_GAME, "code": "st-05", "name": "ST-05: again"}]
    assert jp.plan_releases(refs, GAMES, CATEGORIES, twice)[1] == 0


def test_wired_into_the_catalogue_pass_and_the_browse_label():
    maintenance = (ROOT / "backend/app/catalogue_maintenance.py").read_text()
    assert "cardtrader_japanese_guides import maintenance_pass" in maintenance
    browser = (ROOT / "backend/app/catalogue_browser.py").read_text()
    assert "then 'CARDTRADER_JAPANESE_ASKING'" in browser
    assert "'Raw · Japanese · CardTrader Japanese-language asking'" in browser


def test_stock_values_never_read_this_source():
    text = (ROOT / "backend/app/inventory_catalogue_reference.py").read_text()
    assert jp.SOURCE not in text
