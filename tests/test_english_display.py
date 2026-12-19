"""English display text for Japanese printings (owner decision 19 Dec 2026).

"Even though it's a Japanese card, it should still be written in English": display text only. The
printing, its id, number, language, picture and price are never touched, and the Japanese text
stays stored (tests/english_display_postgres.py checks the SQL on real PostgreSQL).
"""
from __future__ import annotations

import asyncio
import contextlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import english_display as ed
from app.shopify_completeness import product_tags, product_title

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database/migrations/20261219190000_reference_english_display.sql"
OP, FW, PKM = "ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_FUSION_WORLD", "POKEMON_TCG"


def jp(system, provider_id, name, number, set_id="s", provider=None, rarity="Common", language="Japanese", **extra):
    provider = provider or {OP: "Punk Records", FW: "Bandai Official", PKM: "TCGdex"}[system]
    return {"provider": provider, "system_code": system, "language": language, "provider_id": provider_id,
            "set_id": set_id, "name": name, "card_number": number, "number_key": number.split("/")[0],
            "rarity": rarity, "local_id": number.split("/")[0], **extra}


def en(system, provider_id, name, number):
    return {"system_code": system, "provider_id": provider_id, "name": name, "card_number": number,
            "number_key": number.split("/")[0]}


def jset(system, set_id, name, provider=None, language="Japanese"):
    provider = provider or {OP: "Punk Records", FW: "Bandai Official", PKM: "TCGdex"}[system]
    return {"provider": provider, "system_code": system, "language": language, "set_id": set_id, "name": name}


def blueprint(number, name, *, category=73, languages=("jp", "kr"), version=None):
    return {"id": 1, "name": name, "version": version, "category_id": category,
            "fixed_properties": {"collector_number": number},
            "editable_properties": [{"name": "pokemon_language", "possible_values": list(languages)}]}


def by_id(plan):
    return {row["provider_id"]: row for row in plan["cards"]}


SV9 = [jp(PKM, f"SV9-{n}", name, f"{n}/100", "SV9") for n, name in [
    ("001", "キャタピー"), ("002", "トランセル"), ("003", "バタフリー"), ("017", "ボルケニオンex"),
    ("015", "Nのダルマッカ"), ("018", "フリーザー"), ("094", "アイリスの闘志"), ("121", "アイリスの闘志"),
    ("097", "Nの城"), ("100", "スパイクエネルギー"), ("132", "スパイクエネルギー")]]
SV9_EXPORT = [blueprint("001", "Caterpie"), blueprint("002", "Metapod"), blueprint("003", "Butterfree"),
              blueprint("017", "Volcanion ex"), blueprint("015", "N's Darumaka"), blueprint("018", "Articuno"),
              blueprint("094", "Iris's Fighting Spirit"), blueprint("121", "Iris's Fighting Spirit"),
              blueprint("097", "N's Castle"), blueprint("100", "Spiky Energy"), blueprint("132", "Spike Energy"),
              blueprint("", "Battle Partners Booster Box", category=67)]


# --- English shown, from exact sources only ---------------------------------------------------------

def test_one_piece_takes_the_english_record_with_the_same_printing_id():
    plan = ed.build_plan([jp(OP, "OP01-001", "ロロノア・ゾロ", "OP01-001")], [],
                         [en(OP, "OP01-001", "Roronoa Zoro", "OP01-001")], [])
    row = by_id(plan)["OP01-001"]
    assert (row["name_en"], row["name_basis"]) == ("Roronoa Zoro", "LIBRARY_SAME_PRINTING_ID")
    assert row["source_name"] == "ロロノア・ゾロ"  # what it was read from: the original is kept


def test_fusion_world_takes_the_english_twin_by_number_when_every_record_agrees():
    cards = [jp(FW, "584001:FB01-001", "孫悟空", "FB01-001")]
    english = [en(FW, "583001:FB01-001", "Son Goku", "FB01-001"), en(FW, "583902:FB01-001", "Son Goku", "FB01-001")]
    row = by_id(ed.build_plan(cards, [], english, []))["584001:FB01-001"]
    assert (row["name_en"], row["name_basis"]) == ("Son Goku", "LIBRARY_ENGLISH_TWIN_BY_NUMBER")


def test_english_printings_that_disagree_name_nothing():
    cards = [jp(FW, "584001:FB01-002", "ベジータ", "FB01-002")]
    english = [en(FW, "a", "Vegeta", "FB01-002"), en(FW, "b", "Vegeta : SS", "FB01-002")]
    row = by_id(ed.build_plan(cards, [], english, [], fallback=False))["584001:FB01-002"]
    assert (row["name_en"], row["name_basis"]) == (None, "ENGLISH_PRINTINGS_DISAGREE")


def test_english_printing_absent_keeps_the_original():
    row = by_id(ed.build_plan([jp(OP, "P-999", "限定ルフィ", "P-999")], [], [], [], fallback=False))["P-999"]
    assert (row["name_en"], row["name_basis"]) == (None, "ENGLISH_PRINTING_ABSENT")
    item = {"provider": "Punk Records", "system_code": OP, "language": "Japanese", "provider_id": "P-999",
            "name": "限定ルフィ", "set_name": "プロモ"}
    assert ed.shown(item, {"name_en": None, "source_name": "限定ルフィ"}) == item


def test_two_japanese_printings_of_one_card_stay_two_rows():
    cards = [jp(OP, "OP01-001", "ロロノア・ゾロ", "OP01-001"), jp(OP, "OP01-001_p1", "ロロノア・ゾロ", "OP01-001")]
    english = [en(OP, "OP01-001", "Roronoa Zoro", "OP01-001"), en(OP, "OP01-001_p1", "Roronoa Zoro", "OP01-001")]
    plan = ed.build_plan(cards, [], english, [])
    assert [row["provider_id"] for row in plan["cards"]] == ["OP01-001", "OP01-001_p1"]
    assert {row["name_en"] for row in plan["cards"]} == {"Roronoa Zoro"}
    # and never the English printing's row: a plan row is always the Japanese printing's own key
    assert {row["language"] for row in plan["cards"]} == {"Japanese"}


def test_pokemon_species_energy_and_names_already_latin():
    cards = [jp(PKM, "x-1", "リザードンex", "001/10", "X1"), jp(PKM, "x-2", "基本炎エネルギー", "002/10", "X1"),
             jp(PKM, "x-3", "Poliwrath", "003/10", "X1"), jp(PKM, "x-4", "博士の研究", "004/10", "X1")]
    rows = by_id(ed.build_plan(cards, [], [], [], fallback=False))
    assert (rows["x-1"]["name_en"], rows["x-1"]["name_basis"]) == ("Charizard ex", "POKEMON_SPECIES_TABLE")
    assert (rows["x-2"]["name_en"], rows["x-2"]["name_basis"]) == ("Basic Fire Energy", "POKEMON_ENERGY_TABLE")
    assert (rows["x-3"]["name_en"], rows["x-3"]["name_basis"]) == (None, "ALREADY_ENGLISH")
    # a trainer card is never translated by guesswork: no exact source read, no name
    assert (rows["x-4"]["name_en"], rows["x-4"]["name_basis"]) == (None, "SOURCE_NOT_READ")


def test_pokemon_trainer_names_come_from_the_reviewed_japanese_expansion_by_exact_number():
    plan = ed.build_plan(SV9, [jset(PKM, "SV9", "バトルパートナーズ")], [], [],
                         {"SV9": ed.reduce_blueprints(SV9_EXPORT)}, fallback=False)
    rows = by_id(plan)
    assert rows["SV9-094"]["name_en"] == rows["SV9-121"]["name_en"] == "Iris's Fighting Spirit"
    assert rows["SV9-094"]["name_basis"] == "CARDTRADER_JAPANESE_EXPANSION_NUMBER"
    assert rows["SV9-097"]["name_en"] == "N's Castle"
    assert (rows["SV9-001"]["name_en"], rows["SV9-001"]["name_basis"]) == ("Caterpie", "POKEMON_SPECIES_TABLE")
    assert rows["SV9-015"]["name_en"] == "N's Darumaka"
    # one Japanese name given two English names inside the set: neither is used
    assert rows["SV9-100"]["name_en"] is None and rows["SV9-132"]["name_basis"] == "PUBLISHED_NAME_NOT_DISTINCT"
    assert plan["report"]["expansions"]["SV9"]["status"] == "USED"
    assert plan["sets"][0]["name_en"] == "Battle Partners" and plan["sets"][0]["name_basis"] == "JP_POKEMON_SET_TABLE"


def test_a_published_name_that_says_more_about_the_same_card_is_used():
    cards = [c for c in SV9 if c["provider_id"] != "SV9-018"] + [jp(PKM, "SV9-018", "ゼルネアス", "018/100", "SV9")]
    export = [b for b in SV9_EXPORT if b["fixed_properties"]["collector_number"] != "018"] + [
        blueprint("018", "Xerneas ◇ Prism Star")]
    rows = by_id(ed.build_plan(cards, [], [], [], {"SV9": ed.reduce_blueprints(export)}))
    assert rows["SV9-018"]["name_en"] == "Xerneas ◇ Prism Star"


def test_one_english_name_for_two_different_japanese_names_names_neither():
    cards = SV9[:6] + [jp(PKM, "SV9-045", "フェアリーチャーム超", "045/100", "SV9"),
                       jp(PKM, "SV9-046", "フェアリーチャーム闘", "046/100", "SV9")]
    export = SV9_EXPORT[:6] + [blueprint("045", "Fairy Charm"), blueprint("046", "Fairy Charm")]
    rows = by_id(ed.build_plan(cards, [], [], [], {"SV9": ed.reduce_blueprints(export)}, fallback=False))
    assert rows["SV9-045"]["name_en"] is None and rows["SV9-046"]["name_en"] is None
    assert rows["SV9-045"]["name_basis"] == "PUBLISHED_NAME_NOT_DISTINCT"


# --- fail closed on the provider's side -------------------------------------------------------------

def test_an_expansion_whose_numbers_do_not_line_up_with_ours_is_not_used():
    shifted = [blueprint(f"{int(b['fixed_properties']['collector_number'] or 0) + 1:03d}", b["name"])
               for b in SV9_EXPORT if b["category_id"] == 73]
    plan = ed.build_plan(SV9, [jset(PKM, "SV9", "バトルパートナーズ")], [], [], {"SV9": ed.reduce_blueprints(shifted)},
                         fallback=False)
    rows = by_id(plan)
    assert plan["report"]["expansions"]["SV9"]["status"] == "REJECTED_CROSS_CHECK"
    assert rows["SV9-094"]["name_en"] is None            # trainers keep their Japanese text
    assert rows["SV9-001"]["name_en"] == "Caterpie"      # our own exact names are unaffected


def test_an_expansion_that_lists_english_copies_is_not_a_japanese_expansion():
    export = [blueprint(b["fixed_properties"]["collector_number"], b["name"], languages=("en", "jp"))
              for b in SV9_EXPORT if b["category_id"] == 73]
    plan = ed.build_plan(SV9, [jset(PKM, "SV8x", "未知のセット")], [], [], {"SV9": ed.reduce_blueprints(export)},
                         fallback=False)
    assert plan["report"]["expansions"]["SV9"]["status"] == "REJECTED_ENGLISH_LANGUAGE_LISTED"
    assert by_id(plan)["SV9-094"]["name_en"] is None
    assert plan["sets"][0]["name_en"] is None and plan["sets"][0]["name_basis"] == "NO_EXACT_ENGLISH"


def test_a_number_with_two_published_names_is_never_used():
    reduced = ed.reduce_blueprints([blueprint("037", "Mimikyu GX"), blueprint("037", "Shiinotic"),
                                    blueprint("", "Morty", version="Ultra Rare | 048/050")])
    assert reduced["names"] == {"037": None, "048": "Morty"}


@pytest.mark.parametrize("payload", [None, {"error": "x"}, "nope", [1, 2], [["a"]]])
def test_invalid_provider_data_is_refused(payload):
    with pytest.raises(ValueError):
        ed.reduce_blueprints(payload)


def test_a_renamed_or_duplicated_expansion_is_not_trusted():
    live = [{"id": 3988, "game_id": 5, "code": "sv9", "name": "Battle Partners"}]
    assert ed.find_expansion(live, "SV9")["id"] == 3988
    assert ed.find_expansion([{**live[0], "name": "Journey Together"}], "SV9") is None
    assert ed.find_expansion(live * 2, "SV9") is None
    assert ed.find_expansion([{**live[0], "game_id": 1}], "SV9") is None
    assert ed.find_expansion({"error": "x"}, "SV9") is None
    assert ed.find_expansion(live, "PMCG1") is None  # vintage sets have no number at the source


class Client:
    def __init__(self, exports, *, expansions=None, fail_list=False):
        self.exports, self.calls, self.fail_list = exports, [], fail_list
        self.expansions = expansions if expansions is not None else [
            {"id": 3988, "game_id": 5, "code": "sv9", "name": "Battle Partners"},
            {"id": 3898, "game_id": 5, "code": "sv8", "name": "Super Electric Breaker"}]

    async def list_expansions(self):
        if self.fail_list:
            raise RuntimeError("down")
        return self.expansions

    async def list_blueprints(self, *, expansion_id):
        self.calls.append(expansion_id)
        value = self.exports[expansion_id]
        if isinstance(value, Exception):
            raise value
        return value


async def no_sleep(_seconds):
    return None


def test_provider_failure_and_partial_failure_keep_what_can_be_read():
    client = Client({3988: SV9_EXPORT, 3898: RuntimeError("timeout")})
    published, failed = asyncio.run(ed.read_published(client, ["SV8", "SV9"], sleep=no_sleep))
    assert set(published) == {"SV9"} and failed == {"SV8": "EXPORT_FAILED:RuntimeError"}
    published, failed = asyncio.run(ed.read_published(Client({3988: {"error": "bad"}}), ["SV9"], sleep=no_sleep))
    assert published == {} and failed == {"SV9": "EXPORT_FAILED:ValueError"}
    published, failed = asyncio.run(ed.read_published(Client({}, fail_list=True), ["SV9"], sleep=no_sleep))
    assert published == {} and failed == {"SV9": "EXPANSION_LIST_FAILED:RuntimeError"}
    published, failed = asyncio.run(ed.read_published(None, ["SV9"], sleep=no_sleep))
    assert failed == {"SV9": "CARDTRADER_NOT_CONFIGURED"}
    assert asyncio.run(ed.read_published(client, [], sleep=no_sleep)) == ({}, {})


def test_a_set_that_could_not_be_read_leaves_stored_names_alone():
    plan = ed.build_plan(SV9, [], [], [], {})
    stored = {("TCGdex", PKM, "Japanese", "SV9-094"): {"name_en": "Iris's Fighting Spirit", "source_name": "アイリスの闘志",
                                                       "name_basis": "CARDTRADER_JAPANESE_EXPANSION_NUMBER"}}
    cards, _ = ed.changes(plan, stored, {})
    written = {row["provider_id"] for row in cards}
    assert "SV9-094" not in written and "SV9-001" in written
    # a definite "no exact English name" is recorded, so the set is not asked for again every day
    plan = ed.build_plan(SV9, [], [], [], {"SV9": ed.reduce_blueprints(SV9_EXPORT)}, fallback=False)
    cards, _ = ed.changes(plan, {}, {})
    assert {row["provider_id"]: row["name_basis"] for row in cards}["SV9-100"] == "PUBLISHED_NAME_NOT_DISTINCT"
    assert not ed.changes(ed.build_plan([jp(PKM, "x-3", "Poliwrath", "003/10", "X1")], [], [], []), {}, {})[0]


# --- set names and rarity -------------------------------------------------------------------------

def test_bandai_set_names_come_from_the_english_set_with_the_same_code():
    english = ["BOOSTER PACK -ROMANCE DAWN- [OP-01]", "BOOSTER PACK -THE AZURE SEA’S SEVEN- [OP14-EB04]",
               "BOOSTER PACK -AWAKENED PULSE- [FB01]", "Release Event Pack [FB01 - FB05]",
               "STARTER DECK -Straw Hat Crew- [ST-01]", "ULTRA DECK -The Three Captains- [ST-10]", "Promotion card"]
    name = lambda text: ed.bandai_set_name(text, english)
    assert name("ブースターパック ROMANCE DAWN【OP-01】") == ("Romance Dawn [OP-01]", "LIBRARY_ENGLISH_SET_BY_CODE")
    assert name("ブースターパック 蒼海の七傑【OP-14】")[0] == "The Azure Sea’s Seven [OP-14]"   # its own code
    assert name("ブースターパック 覚醒の鼓動[FB01]")[0] == "Awakened Pulse [FB01]"                 # not the event pack
    assert name("スタートデッキ 麦わらの一味【ST-01】")[0] == "Starter Deck: Straw Hat Crew [ST-01]"
    assert name("アルティメットデッキ “三船長”集結【ST-10】")[0] == "Ultra Deck: The Three Captains [ST-10]"
    assert name("エクストラブースター EGGHEAD CRISIS【EB-04】") == (
        "Extra Booster Egghead Crisis [EB-04]", "BANDAI_JAPANESE_PRODUCT_WORDS")
    assert name("プロモーションカード") == ("Promotion Cards", "BANDAI_JAPANESE_PRODUCT_WORDS")
    assert name("謎の商品") == (None, "NO_EXACT_ENGLISH")
    assert name("ブースターパック 謎【OP-99】") == (None, "NO_EXACT_ENGLISH")   # product word + code alone is no name


def test_pokemon_set_names_reviewed_table_first_then_the_reviewed_expansion():
    assert ed.pokemon_set_name("SV5a", "クリムゾンヘイズ", False) == ("Crimson Haze", "JP_POKEMON_SET_TABLE")
    assert ed.pokemon_set_name("SM6", "禁断の光", True) == ("Forbidden Light", "CARDTRADER_EXPANSION_NAME")
    assert ed.pokemon_set_name("SM6", "禁断の光", False) == (None, "NO_EXACT_ENGLISH")
    assert ed.pokemon_set_name("neo1", "金、銀、新世界へ...", True) == (None, "NO_EXACT_ENGLISH")
    assert ed.expansion_display_name("White Flare | sv11W") == "White Flare"


def test_rarity_uses_the_fixed_table_only():
    assert ed.english_rarity("SPカード") == ("SP Card", "OFFICIAL_RARITY_TABLE")
    assert ed.english_rarity("Rare") == (None, "ALREADY_ENGLISH")
    assert ed.english_rarity("レア") == (None, "NO_EXACT_ENGLISH")


def test_the_reviewed_expansion_table_is_well_formed():
    assert not {"PMCG1", "PMCG6", "neo1", "neo4"} & set(ed.POKEMON_EXPANSIONS)
    assert all(code == code.strip() and ed.english_text(name) for code, name in ed.POKEMON_EXPANSIONS.values())
    assert len({code.casefold() for code, _ in ed.POKEMON_EXPANSIONS.values()}) == len(ed.POKEMON_EXPANSIONS)


def test_korean_and_chinese_rows_get_no_guessed_name():
    cards = [jp(PKM, "k-1", "피카츄", "001/10", "K1", language="Korean"),
             jp(OP, "c-1", "DON!!", "DON", "C1", provider="CardTrader", language="Chinese")]
    rows = by_id(ed.build_plan(cards, [], [], []))
    assert (rows["k-1"]["name_en"], rows["k-1"]["name_basis"]) == (None, "NO_EXACT_ENGLISH")
    assert rows["c-1"]["name_basis"] == "ALREADY_ENGLISH"


# --- what the screens get ---------------------------------------------------------------------------

ITEM = {"key": "r:abc", "catalogue_id": None, "provider": "TCGdex", "system_code": PKM, "language": "Japanese",
        "provider_id": "SV9-094", "name": "アイリスの闘志", "set_name": "バトルパートナーズ", "set_id": "SV9",
        "card_number": "094/100", "rarity": "Uncommon", "image_url": "https://assets.tcgdex.net/ja/SV/SV9/094/high.webp",
        "market_value_minor": 120, "source_kind": "REFERENCE"}
FOUND = {"provider": "TCGdex", "system_code": PKM, "language": "Japanese", "provider_id": "SV9-094",
         "stored_name": "アイリスの闘志", "stored_set_name": "バトルパートナーズ", "stored_rarity": "Uncommon",
         "name_en": "Iris's Fighting Spirit", "source_name": "アイリスの闘志", "rarity_en": None, "source_rarity": "Uncommon",
         "set_name_en": "Battle Partners", "set_source_name": "バトルパートナーズ"}


def test_shown_changes_words_only_and_keeps_the_original():
    out = ed.shown(ITEM, FOUND)
    assert out["name"] == "Iris's Fighting Spirit" and out["original_name"] == "アイリスの闘志"
    assert out["set_name"] == "Battle Partners" and out["original_set_name"] == "バトルパートナーズ"
    assert out["display_text_rule"] == ed.RULE
    same = ("key", "catalogue_id", "provider", "system_code", "language", "provider_id", "set_id", "card_number",
            "rarity", "image_url", "market_value_minor", "source_kind")
    assert all(out[field] == ITEM[field] for field in same)   # printing, picture and price untouched
    assert out["language"] == "Japanese"                       # still marked as the Japanese printing


def test_a_stored_name_read_from_other_text_is_not_shown():
    stale = dict(FOUND, source_name="古い名前", set_source_name="古いセット")
    assert ed.shown(ITEM, stale) == ITEM
    renamed_library = dict(FOUND, stored_name="別の名前")
    assert ed.shown(ITEM, renamed_library)["name"] == ITEM["name"]


class Connection:
    def __init__(self, rows=None, error=None):
        self.rows, self.error, self.queries, self.savepoints = rows or {}, error, [], 0

    def transaction(self):
        connection = self

        @contextlib.asynccontextmanager
        async def scope():
            connection.savepoints += 1
            yield
        return scope()

    async def fetch(self, sql, *params):
        self.queries.append((sql, params))
        if self.error:
            raise self.error
        return self.rows.get(sql, [])


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.delenv(ed.DISPLAY_FLAG, raising=False)
    monkeypatch.delenv(ed.FILL_FLAG, raising=False)
    monkeypatch.setattr(ed, "_missing_until", 0.0)


def test_switch_off_nothing_is_read_and_the_same_items_come_back():
    connection, items = Connection({ed.LOOKUP_SQL: [FOUND]}), [ITEM]
    assert asyncio.run(ed.overlay(connection, items)) is not None
    assert asyncio.run(ed.overlay(connection, items))[0] is ITEM and connection.queries == []
    assert asyncio.run(ed.overlay_sets(connection, [{"name": "バトルパートナーズ"}]))[0]["name"] == "バトルパートナーズ"
    assert asyncio.run(ed.daily_fill(object(), "actor")) is None


def test_switch_on_library_rows_read_in_english_and_english_rows_are_left_alone(monkeypatch):
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    english = dict(ITEM, key="r:en", language="English", provider_id="sv09-001", name="Caterpie", set_name="Journey Together")
    connection = Connection({ed.LOOKUP_SQL: [FOUND]})
    out = asyncio.run(ed.overlay(connection, [ITEM, english]))
    assert out[0]["name"] == "Iris's Fighting Spirit" and out[0]["provider_id"] == "SV9-094"
    assert out[1] is english
    assert connection.queries[0][1] == (["TCGdex"], [PKM], ["Japanese"], ["SV9-094"])   # only the Japanese row asked
    assert connection.savepoints == 1


def test_a_collection_row_reads_through_its_one_verified_library_printing(monkeypatch):
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    owned = {"id": "i1", "catalogue_id": "c1", "name": "アイリスの闘志", "set_name": "バトルパートナーズ",
             "rarity": "Uncommon", "language": "Japanese", "store_price_minor": 500}
    edited = dict(owned, id="i2", catalogue_id="c2", name="アイリスの闘志 (サイン入り)")
    found = {k: v for k, v in FOUND.items() if k not in ("provider", "system_code", "language", "provider_id")}
    connection = Connection({ed.CATALOGUE_LOOKUP_SQL: [dict(found, catalogue_id="c1"), dict(found, catalogue_id="c2")]})
    out = asyncio.run(ed.overlay(connection, [owned, edited]))
    assert out[0]["name"] == "Iris's Fighting Spirit" and out[0]["store_price_minor"] == 500
    assert out[1]["name"] == "アイリスの闘志 (サイン入り)"   # a row with its own wording keeps it
    assert out[1]["set_name"] == "Battle Partners"


def test_no_english_stored_falls_back_to_the_original(monkeypatch):
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    assert asyncio.run(ed.overlay(Connection({ed.LOOKUP_SQL: []}), [ITEM]))[0] is ITEM


def test_missing_tables_or_a_failed_read_leave_the_answer_unchanged(monkeypatch):
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    connection = Connection(error=RuntimeError('relation "tcg.reference_display_text" does not exist'))
    assert asyncio.run(ed.overlay(connection, [ITEM]))[0] is ITEM
    assert connection.savepoints == 1                     # the failure stayed inside its own savepoint
    assert asyncio.run(ed.overlay(connection, [ITEM]))[0] is ITEM and len(connection.queries) == 1  # not re-asked at once
    assert asyncio.run(ed.overlay_sets(connection, [dict(jset(PKM, "SV9", "バトルパートナーズ"))]))[0]["name"] == "バトルパートナーズ"


def test_set_rows_read_in_english(monkeypatch):
    monkeypatch.setenv(ed.DISPLAY_FLAG, "true")
    hit = {"provider": "TCGdex", "system_code": PKM, "language": "Japanese", "set_id": "SV9",
           "name_en": "Battle Partners", "source_name": "バトルパートナーズ"}
    row = {**jset(PKM, "SV9", "バトルパートナーズ"), "set_name": "バトルパートナーズ"}
    out = asyncio.run(ed.overlay_sets(Connection({ed.SET_LOOKUP_SQL: [hit]}), [row], field="set_name"))
    assert out[0]["set_name"] == "Battle Partners" and out[0]["original_set_name"] == "バトルパートナーズ"
    assert out[0]["set_id"] == "SV9" and out[0]["language"] == "Japanese"


# --- the job ----------------------------------------------------------------------------------------

class JobConnection:
    def __init__(self, state):
        self.state = state

    async def fetchval(self, sql, *params):
        if sql == ed.TABLES_SQL:
            return self.state["tables"]
        if sql == ed.RECEIPT_SQL:
            self.state["receipts"].append((params[1], params[2]))
            return "id"
        raise AssertionError(sql)

    async def fetchrow(self, sql, *params):
        assert sql == ed.PREVIOUS_SQL
        return self.state.get("previous")

    async def fetch(self, sql, *params):
        if sql in (ed.WRITE_CARDS_SQL, ed.WRITE_SETS_SQL):
            self.state["writes"].append((sql, params))
            return [{"id": value} for value in params[3]]
        return self.state["reads"].get(sql, [])


def job(monkeypatch, **state):
    state = {"tables": True, "receipts": [], "writes": [], "reads": {}, **state}

    @contextlib.asynccontextmanager
    async def user_connection(pool, actor, request_id, **_):
        yield JobConnection(state)

    monkeypatch.setattr("app.db.user_connection", user_connection)
    return state


READS = {ed.CARDS_SQL: SV9 + [jp(OP, "OP01-001", "ロロノア・ゾロ", "OP01-001", "550101")],
         ed.SETS_SQL: [jset(PKM, "SV9", "バトルパートナーズ"), jset(OP, "550101", "ブースターパック ROMANCE DAWN【OP-01】")],
         ed.ENGLISH_CARDS_SQL: [en(OP, "OP01-001", "Roronoa Zoro", "OP01-001")],
         ed.ENGLISH_SETS_SQL: [{"system_code": OP, "name": "BOOSTER PACK -ROMANCE DAWN- [OP-01]"}]}


def test_the_job_plans_without_writing_then_writes_with_a_receipt(monkeypatch):
    state = job(monkeypatch, reads=READS)
    client = Client({3988: SV9_EXPORT})
    report = asyncio.run(ed.run(object(), "actor", apply=False, client=client, sleep=no_sleep))
    assert report["status"] == "PLANNED" and state["writes"] == [] and state["receipts"] == []
    line = report["by_line"][f"{PKM}/Japanese"]
    assert line["name_english_after"] == 11                                         # 11 cards: every one in English
    assert line["name:UNIDENTIFIED_SET_AND_NUMBER"] == 2                             # the 2 held back, labelled by set + number
    assert report["unidentified"] == ["SV9-100", "SV9-132"]
    assert report["by_line"][f"{OP}/Japanese"]["name:LIBRARY_SAME_PRINTING_ID"] == 1
    report = asyncio.run(ed.run(object(), "actor", apply=True, client=client, sleep=no_sleep))
    assert report["status"] == "COMPLETE" and report["written"] == 12 and report["sets_written"] == 2
    assert state["receipts"][0][0] == "COMPLETE" and client.calls == [3988, 3988]   # one request per set per pass
    sql, params = state["writes"][0]
    assert "tcg.reference_cards r on" in sql and "r.name=v.source_name" in sql      # only while the text still stands
    assert not re.search(r"\b(update|delete from|insert into)\s+tcg\.reference_(cards|sets)\b", ed.WRITE_CARDS_SQL + ed.WRITE_SETS_SQL)


def test_the_job_with_the_provider_down_still_fills_our_own_names_and_says_incomplete(monkeypatch):
    state = job(monkeypatch, reads=READS)
    report = asyncio.run(ed.run(object(), "actor", apply=True, client=Client({}, fail_list=True), sleep=no_sleep))
    assert report["status"] == "INCOMPLETE" and report["provider_failures"] == {"SV9": "EXPANSION_LIST_FAILED:RuntimeError"}
    params = state["writes"][0][1]
    basis = dict(zip(params[3], params[5]))
    assert basis["SV9-001"] == "POKEMON_SPECIES_TABLE" and basis["OP01-001"] == "LIBRARY_SAME_PRINTING_ID"
    # the trainer the provider would name gets a fallback for now, marked as one, never as exact
    assert basis["SV9-094"] == "UNIDENTIFIED_SET_AND_NUMBER"
    assert dict(zip(params[3], params[4]))["SV9-094"] == "Battle Partners 094/100"


def test_the_job_does_nothing_before_the_migration(monkeypatch):
    state = job(monkeypatch, tables=False)
    report = asyncio.run(ed.run(object(), "actor", apply=True, client=Client({})))
    assert report["reason"] == "MIGRATION_MISSING" and state["writes"] == []
    assert state["receipts"][0][0] == "INCOMPLETE"


def test_daily_hook_runs_once_a_day_and_never_raises(monkeypatch):
    monkeypatch.setenv(ed.FILL_FLAG, "true")
    state = job(monkeypatch, reads=READS, previous={"status": "COMPLETE", "started_at": datetime.now(timezone.utc)})
    assert asyncio.run(ed.daily_fill(object(), "actor", client=Client({3988: SV9_EXPORT})))["reason"] == "ALREADY_RUN_TODAY"
    state["previous"] = {"status": "INCOMPLETE", "started_at": datetime.now(timezone.utc)}   # no hourly retry storm
    assert asyncio.run(ed.daily_fill(object(), "actor", client=Client({})))["reason"] == "ALREADY_RUN_TODAY"
    state["previous"] = {"status": "COMPLETE", "started_at": datetime.now(timezone.utc) - timedelta(days=2)}
    monkeypatch.setattr(ed, "REQUEST_PAUSE_SECONDS", 0)
    assert asyncio.run(ed.daily_fill(object(), "actor", client=Client({3988: SV9_EXPORT})))["status"] == "COMPLETE"

    async def broken(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(ed, "run", broken)
    assert asyncio.run(ed.daily_fill(object(), "actor", client=Client({})))["reason"] == "RuntimeError"
    assert state["receipts"][-1][0] == "FAILED"
    monkeypatch.setenv("DROP_RATE_CATALOGUE_BULK_HOLD", "true")
    assert asyncio.run(ed.daily_fill(object(), "actor"))["reason"] in {"OPERATOR_BULK_HOLD", "RuntimeError"}


def test_only_sets_with_unnamed_or_old_rows_cost_a_request():
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    stored = {ed._card_key(card): {"source_name": card["name"], "resolved_at": now} for card in SV9}
    assert ed.sets_to_read(SV9, {}, now=now.timestamp()) == ["SV9"]
    assert ed.sets_to_read(SV9, stored, now=now.timestamp()) == []
    assert ed.sets_to_read(SV9, stored, now=(now + timedelta(days=31)).timestamp()) == ["SV9"]
    assert ed.sets_to_read([jp(PKM, "n-1", "ピカチュウ", "001", "neo1")], {}, now=now.timestamp()) == []


# --- listings: English words, clearly Japanese ------------------------------------------------------

def test_shopify_title_is_english_and_says_japanese():
    item = {"id": "1", "inventory_code": "INV-1", "catalogue_id": "c", "product_type": "CARD", "game": "One Piece",
            "name": "ロロノア・ゾロ", "set_name": "ブースターパック ROMANCE DAWN【OP-01】", "card_number": "OP01-001",
            "variant": "Foil", "rarity": "L", "language": "Japanese", "catalogue_language": "Japanese",
            "condition": "Near Mint", "grading_company": None, "grade": None, "seal_status": None,
            "store_price_minor": 500,
            "library": {"provider": "Punk Records", "system_code": OP, "language": "Japanese", "provider_id": "OP01-001",
                        "name": "ロロノア・ゾロ", "card_number": "OP01-001", "set_id": "550101",
                        "set_name": "ブースターパック ROMANCE DAWN【OP-01】", "english_same_id": ["Roronoa Zoro"]}}
    title = product_title(item)
    assert title.startswith("Roronoa Zoro") and "Japanese" in title and "ロロノア" not in title
    assert "Language:Japanese" in product_tags(item)


# --- migration --------------------------------------------------------------------------------------

def test_migration_only_adds_two_protected_side_tables():
    sql = MIGRATION.read_text(encoding="utf-8")
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--")).lower()
    assert body.count("create table if not exists tcg.reference_") == 2
    assert not re.search(r"\b(alter table tcg\.reference_(cards|sets)\b|drop table|truncate|delete from|update tcg\.)", body)
    assert "disable row level security" not in body
    for table in ("reference_display_text", "reference_set_display_text"):
        assert f"alter table tcg.{table} force row level security" in body
        assert f"for update to tcg_api using((select tcg.is_platform_admin()))" in body
    assert "grant select, insert, update on" in body and "delete" not in body.split("grant select")[1].split(";")[0]
    assert "on delete cascade" in body   # a printing removed from the library takes its display words with it
