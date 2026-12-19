"""CardTrader picture fill for blank Pokémon references: same number, name and language; fail-closed."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app import catalogue_browser
from app import cardtrader_pokemon_pictures as art
from app.cardtrader_client import CardTraderApiError

NOW = datetime.now(timezone.utc)
JP = art.SetExpansion("Japanese", "SV11B", "ブラックボルト", "2025-06-06", 4188, "sv11b", "Black Bolt | sv11B")
EN = art.SetExpansion("English", "tk-xy-latia", "XY trainer Kit (Latias)", "2015-04-29", 1933, "xytkas",
                      "XY Trainer Kit: Latias")
ENTRIES = (JP, EN)
JP_LANGUAGES = ("jp", ["jp", "kr", "zh-TW"])
EN_LANGUAGES = ("en", ["en", "fr", "de"])


def ref(entry, number, name, n, image=None):
    return dict(provider="TCGdex", system_code="POKEMON_TCG", language=entry.language,
                provider_id=f"{entry.set_id}-{n:03}", set_id=entry.set_id, name=name,
                card_number=number, rarity=None, image_url=image,
                source_url=f"https://api.tcgdex.net/v2/x/cards/{entry.set_id}-{n:03}",
                set_name=entry.set_name, set_release=entry.set_release)


def blueprint(entry, bid, name, collector, version="", *, languages="default", category=73, image="default"):
    if languages == "default":
        languages = JP_LANGUAGES if entry.language == "Japanese" else EN_LANGUAGES
    properties = [dict(name="condition", default_value="Near Mint", possible_values=["Near Mint"])]
    if languages:
        properties.append(dict(name="pokemon_language", default_value=languages[0],
                               possible_values=list(languages[1])))
    if image == "default":
        image = f"https://cardtrader.com/uploads/blueprints/image/{bid}/preview_card-{bid}(2).jpg"
    return dict(id=bid, name=name, version=version, game_id=5, category_id=category,
                expansion_id=entry.expansion_id, fixed_properties=dict(collector_number=collector),
                editable_properties=properties, image_url=image)


def expansion(entry):
    return dict(id=entry.expansion_id, game_id=5, code=entry.expansion_code, name=entry.expansion_name)


def world():
    refs = [ref(JP, "001/086", "ツタージャ", 1), ref(JP, "002/086", "ジャノビー", 2),
            ref(JP, "003/086", "ジャローダex", 3, image="https://assets.tcgdex.net/ja/sv/SV11B/003/high.webp"),
            ref(JP, "079/086", "エネルギーコイン", 79),
            ref(EN, "1/30", "Grass Energy", 1), ref(EN, "4/30", "Fletchling", 4)]
    exports = {
        JP.expansion_id: [blueprint(JP, 101, "Snivy", "001", "001/086"),
                          blueprint(JP, 102, "Servine", "002", "002/086"),
                          blueprint(JP, 103, "Serperior ex", "003", "Ultra Rare | 003/086"),
                          blueprint(JP, 179, "Energy Coin", "079", "079/086"),
                          blueprint(JP, 190, "Black Bolt Booster", "", category=66)],
        EN.expansion_id: [blueprint(EN, 201, "Bagon", "01/10", "Non-Holo | Trainer Kit 1/10"),
                          blueprint(EN, 202, "Grass Energy", "01/30", "Non-Holo | Trainer Kit 1/30"),
                          blueprint(EN, 204, "Fletchling", "04/30", "Non-Holo | Trainer Kit 4/30")],
    }
    return refs, [expansion(JP), expansion(EN)], exports


def matched(matches):
    return {(r["provider_id"], b["id"]) for _, r, b in matches}


def test_happy_path_same_number_name_and_language():
    refs, expansions, exports = world()
    matches, report = art.plan(refs, expansions, exports, entries=ENTRIES)
    # The ten-card kit's "1/10" in the same expansion is another printed number.
    assert matched(matches) == {("SV11B-001", 101), ("SV11B-002", 102),
                               ("tk-xy-latia-001", 202), ("tk-xy-latia-004", 204)}
    # A trainer whose Japanese name cannot be checked stays blank, and is counted.
    assert report["Japanese:SV11B"]["name_not_checkable"] == 1
    assert report["Japanese:SV11B"]["blanks"] == 3 and report["Japanese:SV11B"]["matched"] == 2


def test_a_row_that_already_has_a_picture_is_never_a_match():
    refs, expansions, exports = world()
    matches, _ = art.plan(refs, expansions, exports, entries=ENTRIES)
    assert "SV11B-003" not in {r["provider_id"] for _, r, _ in matches}


def test_japanese_print_never_takes_a_picture_from_an_english_expansion():
    refs, expansions, exports = world()
    for row in exports[JP.expansion_id]:
        for prop in row["editable_properties"]:
            if prop["name"] == "pokemon_language":
                prop.update(default_value="en", possible_values=["en", "fr"])
    matches, report = art.plan(refs, expansions, exports, entries=(JP,))
    assert matches == [] and report["Japanese:SV11B"]["reason"] == "EXPANSION_NOT_JAPANESE"


@pytest.mark.parametrize("languages", [None, ("jp", ["jp", "en"]), ("zh-TW", ["jp", "zh-TW"]), ("jp", "jp")])
def test_japanese_print_needs_a_blueprint_that_states_japanese_and_not_english(languages):
    refs, expansions, exports = world()
    exports[JP.expansion_id][0] = blueprint(JP, 101, "Snivy", "001", "001/086", languages=languages)
    matches, report = art.plan(refs, expansions, exports, entries=(JP,))
    assert matched(matches) == {("SV11B-002", 102)}
    assert report["Japanese:SV11B"]["language_not_stated"] == 1


def test_english_print_never_takes_a_japanese_blueprint():
    refs, expansions, exports = world()
    exports[EN.expansion_id][2] = blueprint(EN, 204, "Fletchling", "04/30", languages=JP_LANGUAGES)
    matches, _ = art.plan(refs, expansions, exports, entries=(EN,))
    assert matched(matches) == {("tk-xy-latia-001", 202)}


def test_two_candidates_on_either_side_leave_the_card_blank():
    refs, expansions, exports = world()
    # CardTrader's own letter for a second finish is still the same printed number.
    exports[JP.expansion_id].append(blueprint(JP, 111, "Snivy", "001h", "Holo | 001/086"))
    refs.append(ref(JP, "002/086", "ジャノビー", 12))
    matches, report = art.plan(refs, expansions, exports, entries=(JP,))
    assert matches == [] and report["Japanese:SV11B"]["ambiguous"] == 3


def test_number_total_and_name_must_all_agree():
    refs, expansions, exports = world()
    exports[JP.expansion_id][0] = blueprint(JP, 101, "Snivy", "001", "001/100")   # other total
    exports[JP.expansion_id][1] = blueprint(JP, 102, "Serperior", "002", "002/086")  # other name
    matches, report = art.plan(refs, expansions, exports, entries=(JP,))
    row = report["Japanese:SV11B"]
    assert matches == [] and row["unmatched"] == 1 and row["name_conflict"] == 1


def test_names_that_can_be_checked():
    def name(language, value):
        return art.reference_name(dict(language=language, name=value))
    assert name("Japanese", "ツタージャ") == "snivy"
    assert name("Japanese", "基本鋼エネルギー") == name("English", "Basic Metal Energy") == "metalenergy"
    assert name("Japanese", "アーボック（デルタ種）") == art.blueprint_name({"name": "Arbok δ Delta Species"})
    assert name("Japanese", "モルペコV-UNION") == art.blueprint_name({"name": "Morpeko V-UNION"})
    assert name("Japanese", "mewtwo") == "mewtwo"          # our source already holds it in English
    assert name("Japanese", "エネルギーコイン") is None and name("Japanese", "基本謎エネルギー") is None
    assert art.blueprint_name({"name": "Machoke Lv.39"}) == "machoke"
    assert art.blueprint_name({"name": "Dialga LV.X"}) == "dialgalvx"
    assert art.blueprint_name({"name": "Naganadel & Guzzlord Tag Team GX"}) == "naganadelguzzlordgx"


def test_prism_star_is_not_the_plain_card():
    entry = art.SetExpansion("English", "sm5", "Ultra Prism", "2018-02-02", 9, "upr", "Ultra Prism")
    refs = [ref(entry, "83/156", "Arceus", 83)]
    exports = {9: [blueprint(entry, 1, "Arceus ◇", "083", "083/156")]}
    matches, report = art.plan(refs, [expansion(entry)], exports, entries=(entry,))
    assert matches == [] and report["English:sm5"]["name_conflict"] == 1


@pytest.mark.parametrize("image,reason", [
    (None, "no_source_picture"),
    ("https://cardtrader.com/uploads/blueprints/image/999/preview_x.jpg", "picture_url_invalid"),   # other blueprint
    ("https://evil.example/uploads/blueprints/image/101/preview_x.jpg", "picture_url_invalid"),
    ("http://cardtrader.com/uploads/blueprints/image/101/preview_x.jpg", "picture_url_invalid"),
    ("https://cardtrader.com/uploads/blueprints/image/101/preview_x.jpg?a=1", "picture_url_invalid"),
    ("https://cardtrader.com/uploads/blueprints/image/101/../../x.jpg", "picture_url_invalid"),
])
def test_picture_address_must_be_cardtraders_own_for_that_blueprint(image, reason):
    refs, expansions, exports = world()
    exports[JP.expansion_id][0] = blueprint(JP, 101, "Snivy", "001", "001/086", image=image)
    matches, report = art.plan(refs, expansions, exports, entries=(JP,))
    assert matched(matches) == {("SV11B-002", 102)} and report["Japanese:SV11B"][reason] == 1


def test_accepted_picture_address_is_one_the_catalogue_and_mirror_already_accept():
    url = art.picture_url(blueprint(JP, 101, "Snivy", "001"))
    assert url and catalogue_browser.provider_reference_artwork_url(url, "TCGdex", "POKEMON_TCG")
    migration = (Path(__file__).resolve().parents[1] / "database" / "migrations"
                 / "20261030142942_r2_cardtrader_image_filenames.sql").read_text()
    assert "cardtrader[.]com/uploads/blueprints/image/[0-9]+/[A-Za-z0-9_.()-]+[.](png|webp|jpg|jpeg)" in migration


@pytest.mark.parametrize("change,reason", [
    (lambda e, x, r: e.pop(0), "EXPANSION_MISSING"),
    (lambda e, x, r: e[0].update(name="Black Bolt"), "EXPANSION_CHANGED"),
    (lambda e, x, r: e[0].update(code="blk"), "EXPANSION_CHANGED"),
    (lambda e, x, r: e[0].update(game_id=1), "EXPANSION_CHANGED"),
    (lambda e, x, r: e.append(dict(e[0])), "EXPANSION_MISSING"),
    (lambda e, x, r: x.pop(JP.expansion_id), "EXPORT_NOT_FETCHED"),
    (lambda e, x, r: r[0].update(set_name="別のセット"), "REFERENCE_SET_CHANGED"),
    (lambda e, x, r: r[0].update(set_release="2025-06-07"), "REFERENCE_SET_CHANGED"),
    (lambda e, x, r: x[JP.expansion_id][0].update(expansion_id=4195), "BLUEPRINT_IDENTITY_INVALID"),
    (lambda e, x, r: x[JP.expansion_id][1].update(id=101), "BLUEPRINT_IDENTITY_INVALID"),
    (lambda e, x, r: x[JP.expansion_id].append("junk"), "BLUEPRINT_IDENTITY_INVALID"),
    (lambda e, x, r: x.update({JP.expansion_id: []}), "BLUEPRINT_EXPORT_SIZE_INVALID"),
    (lambda e, x, r: x.update({JP.expansion_id: {"error": "x"}}), "BLUEPRINT_EXPORT_SIZE_INVALID"),
])
def test_changed_or_invalid_source_data_skips_that_set_only(change, reason):
    refs, expansions, exports = world()
    change(expansions, exports, refs)
    matches, report = art.plan(refs, expansions, exports, entries=ENTRIES)
    assert report["Japanese:SV11B"]["reason"] == reason and report["Japanese:SV11B"]["matched"] == 0
    assert matched(matches) == {("tk-xy-latia-001", 202), ("tk-xy-latia-004", 204)}   # partial failure


def test_reviewed_table_is_one_set_to_one_expansion_and_holds_no_unsafe_set():
    assert len({e.expansion_id for e in art.SET_EXPANSIONS}) == len(art.SET_EXPANSIONS)
    listed = {e.set_id for e in art.SET_EXPANSIONS}
    # No vintage set without printed numbers, no machine-translated set, no digital set.
    assert not listed & {"PMCG1", "PMCG5", "neo1", "neo4", "B2a", "B1a", "P-A"}


# ---------------------------------------------------------------- run / apply

class Db:
    def __init__(self, refs):
        self.refs, self.previous, self.receipts, self.writes, self.policies = refs, None, [], [], 2

    @asynccontextmanager
    async def connection(self, *_args, **_kw):
        yield self

    async def fetchrow(self, sql, *args):
        assert sql == art.PREVIOUS_SQL and args == (art.JOB,)
        if self.previous is None and self.receipts:
            return {"status": self.receipts[-1]["status"], "started_at": self.receipts[-1]["started_at"]}
        return self.previous

    async def fetch(self, sql, languages, sets):
        assert sql == art.READ_SQL
        wanted = set(zip(languages, sets))
        return [r for r in self.refs if (r["language"], r["set_id"]) in wanted]

    async def fetchval(self, sql, *args):
        if sql == art.MIRROR_POLICY_SQL:
            return self.policies
        if sql == art.SKIP_RECEIPT_SQL:
            self.receipts.append({"status": args[1], "started_at": NOW, "report": json.loads(args[2])})
            return uuid4()
        if "insert into tcg.reference_sync_runs" in sql:
            self.receipts.append({"status": "RUNNING", "started_at": NOW, "report": None})
            return uuid4()
        assert sql == art.WRITE_SQL
        language, provider_id, set_id, name, number, source_url, url, evidence = args
        for row in self.refs:
            # The SQL guard: same identity and still blank.
            if ((row["language"], row["provider_id"], row["set_id"], row["name"], row["card_number"],
                 row["source_url"]) == (language, provider_id, set_id, name, number, source_url)
                    and not row["image_url"]):
                row["image_url"] = url
                self.writes.append((provider_id, url, json.loads(evidence)))
                return provider_id
        return None

    async def execute(self, sql, run_id, status, sets, cards, report):
        self.receipts[-1].update(status=status, report=json.loads(report), cards=cards)


class Client:
    def __init__(self, expansions, exports):
        self.expansions, self.exports, self.calls, self.fail = expansions, exports, [], {}

    async def list_expansions(self):
        self.calls.append("expansions")
        if "expansions" in self.fail:
            raise self.fail["expansions"]
        return self.expansions

    async def list_blueprints(self, *, expansion_id):
        self.calls.append(expansion_id)
        if expansion_id in self.fail:
            raise self.fail[expansion_id]
        return self.exports[expansion_id]


@pytest.fixture
def harness(monkeypatch):
    refs, expansions, exports = world()
    db, downloads = Db(refs), []

    async def image(url, **_kw):
        downloads.append(url)
        return SimpleNamespace(data=b"picture:" + url.encode())
    monkeypatch.setattr(art, "user_connection", db.connection)
    monkeypatch.setattr(art, "require_platform_admin", AsyncMock())
    monkeypatch.setattr(art, "reference_image_bytes", image)
    monkeypatch.setenv(art.ENABLED_FLAG, "true")
    monkeypatch.delenv("DROP_RATE_CATALOGUE_BULK_HOLD", raising=False)
    client = Client(expansions, exports)
    return SimpleNamespace(db=db, client=client, downloads=downloads,
                           run=lambda **kw: art.run(None, uuid4(), client, sleep=AsyncMock(),
                                                    entries=ENTRIES, **kw))


@pytest.mark.asyncio
async def test_switch_is_off_by_default_and_apply_needs_it(harness, monkeypatch):
    monkeypatch.delenv(art.ENABLED_FLAG)
    assert art.enabled() is False
    with pytest.raises(RuntimeError):
        await harness.run(apply=True)
    assert harness.db.receipts == [] and harness.db.writes == [] and harness.client.calls == []


@pytest.mark.asyncio
async def test_dry_run_reads_and_writes_nothing(harness):
    report = await harness.run()
    assert report["dry_run"] is True and report["matched"] == 4 and report["status"] == "COMPLETE"
    assert report["written"] == 0 and harness.db.writes == [] and harness.db.receipts == []
    assert harness.downloads == [] and harness.client.calls == ["expansions", 4188, 1933]


@pytest.mark.asyncio
async def test_apply_writes_blank_rows_only_with_provenance_and_a_receipt(harness):
    before = deepcopy(harness.db.refs[2])
    report = await harness.run(apply=True)
    assert report["status"] == "COMPLETE" and report["verified"] == report["written"] == 4
    assert harness.db.refs[2] == before                       # the pictured row is untouched
    provider_id, url, evidence = sorted(harness.db.writes)[0]
    assert provider_id == "SV11B-001" and url.startswith("https://cardtrader.com/uploads/blueprints/image/101/")
    assert evidence["scope"] == "REFERENCE_ONLY_NOT_APPROVED_MEDIA" and evidence["blueprint_id"] == 101
    assert evidence["expansion_id"] == 4188 and evidence["source_languages"][0] == "jp"
    assert evidence["reference_identity"]["language"] == "Japanese" and len(evidence["content_sha256"]) == 64
    assert evidence["terms_url"] == art.TERMS_URL
    assert [r["status"] for r in harness.db.receipts] == ["COMPLETE"] and harness.db.receipts[0]["cards"] == 4


@pytest.mark.asyncio
async def test_retry_within_a_day_does_nothing_and_a_later_run_writes_nothing_twice(harness):
    await harness.run(apply=True)
    again = await harness.run(apply=True)
    assert again["reason"] == "DAILY_LIMIT" and len(harness.db.writes) == 4
    assert harness.client.calls.count("expansions") == 1
    harness.db.previous = {"status": "COMPLETE", "started_at": NOW - timedelta(hours=25)}
    later = await harness.run(apply=True)
    # Nothing is blank in the matched rows any more: no export is asked for the English set.
    assert later["written"] == 0 and len(harness.db.writes) == 4 and later["matched"] == 0


@pytest.mark.asyncio
async def test_a_picture_that_does_not_download_is_not_written(harness, monkeypatch):
    async def image(url, **_kw):
        return None if "/101/" in url else SimpleNamespace(data=b"x")
    monkeypatch.setattr(art, "reference_image_bytes", image)
    report = await harness.run(apply=True)
    assert report["matched"] == 4 and report["verified"] == report["written"] == 3
    assert "SV11B-001" not in {w[0] for w in harness.db.writes}


@pytest.mark.asyncio
async def test_a_row_filled_by_someone_else_meanwhile_is_not_overwritten(harness, monkeypatch):
    async def image(url, **_kw):
        harness.db.refs[0]["image_url"] = "https://assets.tcgdex.net/ja/sv/SV11B/001/high.webp"
        return SimpleNamespace(data=b"x")
    monkeypatch.setattr(art, "reference_image_bytes", image)
    report = await harness.run(apply=True)
    assert report["written"] == 3 and harness.db.refs[0]["image_url"].startswith("https://assets.tcgdex.net/")


@pytest.mark.asyncio
async def test_one_failed_export_leaves_that_set_out_and_the_rest_carries_on(harness):
    harness.client.fail[4188] = CardTraderApiError("CardTrader request failed", status_code=500)
    report = await harness.run(apply=True)
    assert report["status"] == "INCOMPLETE" and report["provider_failures"] == 1
    assert report["by_set"]["Japanese:SV11B"]["reason"] == "EXPORT_FAILED_CardTraderApiError"
    assert {w[0] for w in harness.db.writes} == {"tk-xy-latia-001", "tk-xy-latia-004"}
    assert harness.db.receipts[-1]["status"] == "INCOMPLETE"


@pytest.mark.asyncio
async def test_a_refused_key_or_rate_limit_stops_asking_for_the_day(harness):
    harness.client.fail[4188] = CardTraderApiError("CardTrader request failed", status_code=429)
    report = await harness.run(apply=True)
    assert harness.client.calls == ["expansions", 4188] and report["written"] == 0
    assert harness.db.receipts[-1]["status"] == "INCOMPLETE"


@pytest.mark.asyncio
async def test_expansion_list_failure_writes_nothing_and_closes_the_receipt(harness):
    harness.client.fail["expansions"] = CardTraderApiError("CardTrader request failed", status_code=503)
    report = await harness.run(apply=True)
    assert report["status"] == "INCOMPLETE" and report["reason"] == "CardTraderApiError"
    assert harness.db.writes == [] and harness.downloads == []
    assert [r["status"] for r in harness.db.receipts] == ["INCOMPLETE"]


@pytest.mark.asyncio
async def test_apply_waits_for_the_mirror_policy(harness):
    harness.db.policies = 0
    report = await harness.run(apply=True)
    assert report["reason"] == "MIRROR_POLICY_MIGRATION_MISSING" and harness.client.calls == []
    assert harness.db.writes == [] and harness.db.receipts[-1]["status"] == "INCOMPLETE"


# ------------------------------------------------------------------ daily hook

SETTINGS = SimpleNamespace(cardtrader_api_token="token")


@pytest.mark.asyncio
async def test_daily_fill_does_nothing_with_the_switch_off(harness, monkeypatch):
    monkeypatch.delenv(art.ENABLED_FLAG)
    monkeypatch.setattr(art, "run", AsyncMock(side_effect=AssertionError("must not run")))
    assert await art.daily_fill(None, uuid4(), SETTINGS) is None
    assert harness.db.receipts == []


@pytest.mark.asyncio
async def test_daily_fill_skips_without_a_key_or_under_the_bulk_hold(harness, monkeypatch):
    monkeypatch.setattr(art, "run", AsyncMock(side_effect=AssertionError("must not run")))
    assert (await art.daily_fill(None, uuid4(), SimpleNamespace(cardtrader_api_token=None)))["reason"] == "NO_API_TOKEN"
    monkeypatch.setenv("DROP_RATE_CATALOGUE_BULK_HOLD", "true")
    assert (await art.daily_fill(None, uuid4(), SETTINGS))["reason"] == "OPERATOR_BULK_HOLD"
    assert harness.db.receipts == []


@pytest.mark.asyncio
async def test_daily_fill_applies_with_the_configured_key(harness, monkeypatch):
    original, seen = art.run, {}

    async def counted(pool, actor, client, **kw):
        seen.update(kw, client=type(client).__name__)
        return await original(pool, actor, harness.client, entries=ENTRIES, sleep=AsyncMock(), **kw)
    monkeypatch.setattr(art, "run", counted)
    report = await art.daily_fill(None, uuid4(), SETTINGS)
    assert seen == {"apply": True, "client": "CardTraderClient"} and report["written"] == 4


@pytest.mark.asyncio
async def test_daily_fill_failure_is_recorded_and_never_raises(harness, monkeypatch):
    monkeypatch.setattr(art, "run", AsyncMock(side_effect=RuntimeError("boom")))
    report = await art.daily_fill(None, uuid4(), SETTINGS)
    assert report == {"reason": "RuntimeError", "written": 0}
    assert [(r["status"], r["report"]["reason"]) for r in harness.db.receipts] == [("FAILED", "RuntimeError")]


def test_daily_pass_calls_the_fill_and_survives_its_failure():
    source = (Path(__file__).resolve().parents[1] / "backend" / "app" / "catalogue_maintenance.py").read_text()
    block = source[source.index("cardtrader_pokemon_daily_fill(pool,actor,settings)") - 400:][:700]
    assert "try:" in block and "CARDTRADER_POKEMON_PICTURES_FAILED" in block
