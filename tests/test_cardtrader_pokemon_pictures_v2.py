"""CardTrader Pokémon pictures, 20 Dec 2026: full-size pictures, the second-pass rules
(switch off by default) and the thumbnail upgrade job. Exact printing only; fail closed."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app import catalogue_browser
from app import cardtrader_pokemon_pictures as art

NOW = datetime.now(timezone.utc)
JP = art.SetExpansion("Japanese", "SV11B", "ブラックボルト", "2025-06-06", 4188, "sv11b", "Black Bolt | sv11B")
JP_V2 = replace(JP, verified_numbering=True)
JP_LANG = ("jp", ["jp", "kr", "zh-TW"])
EN_LANG = ("en", ["en", "fr", "de"])
POKEMON = [("ツタージャ", "Snivy"), ("ジャノビー", "Servine"), ("ジャローダ", "Serperior"), ("ポカブ", "Tepig"),
           ("チャオブー", "Pignite"), ("エンブオー", "Emboar"), ("ミジュマル", "Oshawott"), ("フタチマル", "Dewott"),
           ("ダイケンキ", "Samurott"), ("ピカチュウ", "Pikachu")]


def ref(entry, number, name, pid, image=None):
    return dict(provider="TCGdex", system_code="POKEMON_TCG", language=entry.language,
                provider_id=f"{entry.set_id}-{pid}", set_id=entry.set_id, name=name, card_number=number,
                rarity=None, image_url=image, source_url=f"https://api.tcgdex.net/v2/x/cards/{entry.set_id}-{pid}",
                set_name=entry.set_name, set_release=entry.set_release)


def blueprint(entry, bid, name, collector, version="", *, languages="default", full=True):
    if languages == "default":
        languages = JP_LANG if entry.language == "Japanese" else EN_LANG
    properties = [dict(name="condition", default_value="Near Mint", possible_values=["Near Mint"])]
    if languages:
        properties.append(dict(name="pokemon_language", default_value=languages[0],
                               possible_values=list(languages[1])))
    row = dict(id=bid, name=name, version=version, game_id=5, category_id=73, expansion_id=entry.expansion_id,
               fixed_properties=dict(collector_number=collector), editable_properties=properties,
               image_url=f"https://cardtrader.com/uploads/blueprints/image/{bid}/preview_card-{bid}.jpg")
    if full:
        row["image"] = {"url": f"/uploads/blueprints/image/{bid}/card-{bid}.jpg",
                        "preview": {"url": f"/uploads/blueprints/image/{bid}/preview_card-{bid}.jpg"}}
    return row


def expansion(entry):
    return dict(id=entry.expansion_id, game_id=5, code=entry.expansion_code, name=entry.expansion_name)


def japanese_world(entry=JP_V2, *, checkable=len(POKEMON), languages="default"):
    """Ten pictured Pokémon whose names we can check, and one blank trainer we cannot."""
    refs = [ref(entry, f"{n:03}/086", jp, n, image=f"https://assets.tcgdex.net/ja/x/{n}/high.webp")
            for n, (jp, _) in enumerate(POKEMON[:checkable], start=1)]
    refs.append(ref(entry, "079/086", "エネルギーコイン", 79))
    blueprints = [blueprint(entry, 100 + n, en, f"{n:03}", f"{n:03}/086", languages=languages)
                  for n, (_, en) in enumerate(POKEMON, start=1)]
    blueprints.append(blueprint(entry, 179, "Energy Coin", "079", "079/086", languages=languages))
    return refs, [expansion(entry)], {entry.expansion_id: blueprints}


def matched(matches):
    return {(m[1]["provider_id"], m[2]["id"]) for m in matches}


# ------------------------------------------------------------------ switch

def test_second_pass_is_off_by_default_and_changes_nothing(monkeypatch):
    monkeypatch.delenv(art.V2_FLAG, raising=False)
    assert art.v2_enabled() is False and art.active_entries() == art.SET_EXPANSIONS
    refs, expansions, exports = japanese_world(JP)
    matches, report = art.plan(refs, expansions, exports, entries=(JP,))
    assert matches == [] and report["Japanese:SV11B"]["name_not_checkable"] == 1


def test_switch_on_adds_only_the_reviewed_rules(monkeypatch):
    monkeypatch.setenv(art.V2_FLAG, "true")
    entries = {(e.language, e.set_id): e for e in art.active_entries()}
    assert len(entries) == len(art.SET_EXPANSIONS) + len(art.V2_SET_EXPANSIONS)
    assert all(e.verified_numbering for e in entries.values() if e.language == "Japanese")
    assert not any(e.verified_numbering for e in entries.values() if e.language == "English")
    assert {k for k, e in entries.items() if e.japanese_only} == {
        ("Japanese", s) for s in ("VS1", "E1", "PCG3", "PCG9", "SM4S")}
    assert {k for k, e in entries.items() if not e.compare_total} == {("Japanese", "SM7a"), ("Japanese", "M6a")}
    # Still no vintage set without printed numbers, no machine-translated set, no digital set.
    assert not {e.set_id for e in entries.values()} & {"PMCG1", "PMCG5", "neo1", "neo4", "B2a", "B1a", "P-A"}


# ------------------------------------------------------- verified numbering

def test_trainer_matches_on_its_exact_number_when_the_numbering_is_proven():
    refs, expansions, exports = japanese_world()
    matches, report = art.plan(refs, expansions, exports, entries=(JP_V2,))
    assert matched(matches) == {("SV11B-79", 179)}
    basis = matches[0][3]
    assert basis["name"] == "NOT_CHECKABLE_NUMBERING_VERIFIED" and basis["numbering_check"] == {
        "compared": 10, "disagree": 0}
    assert report["Japanese:SV11B"]["numbering_check"]["verified"] is True


def test_too_few_checked_names_leave_the_trainer_blank():
    refs, expansions, exports = japanese_world(checkable=art.NUMBERING_MIN_COMPARED - 1)
    matches, report = art.plan(refs, expansions, exports, entries=(JP_V2,))
    assert matches == [] and report["Japanese:SV11B"]["name_not_checkable"] == 1


def test_disagreeing_names_mean_the_numbering_is_not_proven():
    refs, expansions, exports = japanese_world()
    # One number in ten names another card: 10% > 5%.
    exports[JP_V2.expansion_id][0] = blueprint(JP_V2, 101, "Bulbasaur", "001", "001/086")
    matches, report = art.plan(refs, expansions, exports, entries=(JP_V2,))
    assert matches == [] and report["Japanese:SV11B"]["numbering_check"] == {
        "compared": 10, "disagree": 1, "verified": False}


def test_verified_numbering_still_needs_one_candidate_and_the_same_total():
    refs, expansions, exports = japanese_world()
    exports[JP_V2.expansion_id].append(blueprint(JP_V2, 180, "Energy Coin", "079h", "Holo | 079/086"))
    matches, report = art.plan(refs, expansions, exports, entries=(JP_V2,))
    assert matches == [] and report["Japanese:SV11B"]["ambiguous"] == 1
    refs, expansions, exports = japanese_world()
    exports[JP_V2.expansion_id][-1] = blueprint(JP_V2, 179, "Energy Coin", "079", "079/100")
    matches, report = art.plan(refs, expansions, exports, entries=(JP_V2,))
    assert matches == [] and report["Japanese:SV11B"]["unmatched"] == 1


@pytest.mark.parametrize("languages", [("zh-TW", ["zh-TW"]), ("jp", ["jp", "en"]), None])
def test_wrong_or_unstated_language_is_refused_even_with_proven_numbering(languages):
    refs, expansions, exports = japanese_world()
    exports[JP_V2.expansion_id][-1] = blueprint(JP_V2, 179, "Energy Coin", "079", "079/086", languages=languages)
    matches, report = art.plan(refs, expansions, exports, entries=(JP_V2,))
    assert matches == [] and report["Japanese:SV11B"]["language_not_stated"] == 1


def test_english_expansion_never_feeds_a_japanese_printing():
    refs, expansions, exports = japanese_world(languages=EN_LANG)
    matches, report = art.plan(refs, expansions, exports, entries=(JP_V2,))
    assert matches == [] and report["Japanese:SV11B"]["reason"] == "EXPANSION_NOT_JAPANESE"


# ------------------------------------------------------ reviewed Japanese-only

def test_unstated_language_counts_as_japanese_only_in_a_reviewed_japanese_only_expansion():
    entry = replace(JP_V2, japanese_only=True)
    refs, expansions, exports = japanese_world(entry, languages=None)
    matches, _ = art.plan(refs, expansions, exports, entries=(entry,))
    assert matched(matches) == {("SV11B-79", 179)}
    assert matches[0][3]["language"] == "REVIEWED_JAPANESE_ONLY_EXPANSION"
    # Not reviewed: refused.
    refs, expansions, exports = japanese_world(JP_V2, languages=None)
    assert art.plan(refs, expansions, exports, entries=(JP_V2,))[0] == []


def test_japanese_only_rule_ends_when_any_blueprint_offers_english():
    entry = replace(JP_V2, japanese_only=True)
    refs, expansions, exports = japanese_world(entry, languages=None)
    exports[entry.expansion_id].append(blueprint(entry, 999, "Ditto", "200", "200/086",
                                                 languages=("jp", ["jp", "en"])))
    matches, report = art.plan(refs, expansions, exports, entries=(entry,))
    assert matches == [] and report["Japanese:SV11B"]["language_not_stated"] == 1


# ---------------------------------------------------------- total not compared

def test_reviewed_wrong_total_compares_the_number_alone():
    entry = art.SetExpansion("Japanese", "SM7a", "迅雷スパーク", "2018-08-03", 3796, "sm7a", "Thunderclap Spark")
    refs = [ref(entry, "067/50", "ピカチュウ", 67)]
    exports = {3796: [blueprint(entry, 1, "Pikachu", "067", "Rainbow Secret Rare | 067/060")]}
    matches, report = art.plan(refs, [expansion(entry)], exports, entries=(entry,))
    assert matches == [] and report["Japanese:SM7a"]["unmatched"] == 1
    loose = replace(entry, compare_total=False)
    matches, _ = art.plan(refs, [expansion(loose)], exports, entries=(loose,))
    assert matched(matches) == {("SM7a-67", 1)} and matches[0][3]["total"] == "NOT_COMPARED_REVIEWED"


def test_letter_numbers_with_a_wrong_total_still_need_the_same_name():
    entry = art.SetExpansion("Japanese", "M6a", "30th CELEBRATION", "2026-09-16", 4678, "m6a",
                             "30th Celebration JP", compare_total=False)
    refs = [ref(entry, "G/103", "ミュウ", "G"), ref(entry, "R/103", "ミュウ", "R")]
    exports = {4678: [blueprint(entry, 1, "Mew", "G", "Full-Art | G/RGB"),
                      blueprint(entry, 2, "Mew ex", "R", "Full-Art | R/RGB")]}
    matches, report = art.plan(refs, [expansion(entry)], exports, entries=(entry,))
    assert matched(matches) == {("M6a-G", 1)} and report["Japanese:M6a"]["name_conflict"] == 1


# ---------------------------------------------------------- shared expansion

KIT_XY = replace(art.SetExpansion("English", "tk-xy-latia", "XY trainer Kit (Latias)", "2015-04-29", 1933,
                                  "xytkas", "XY Trainer Kit: Latias"), total="30")
KIT_EX = art.V2_SET_EXPANSIONS[0]


def test_two_sets_share_one_expansion_each_by_its_own_printed_total():
    refs = [ref(KIT_EX, "1/10", "Bagon", 1), ref(KIT_XY, "1/30", "Grass Energy", 1)]
    for row in refs:
        row["set_name"] = (KIT_EX if row["set_id"] == "tk-ex-latia" else KIT_XY).set_name
        row["set_release"] = (KIT_EX if row["set_id"] == "tk-ex-latia" else KIT_XY).set_release
    export = [blueprint(KIT_EX, 201, "Bagon", "01/10", "Non-Holo | Trainer Kit 1/10"),
              blueprint(KIT_EX, 202, "Grass Energy", "01/30", "Non-Holo | Trainer Kit 1/30")]
    matches, report = art.plan(refs, [expansion(KIT_EX)], {1933: export}, entries=(KIT_XY, KIT_EX))
    assert matched(matches) == {("tk-ex-latia-1", 201), ("tk-xy-latia-1", 202)}


def test_a_shared_expansion_without_separate_totals_is_refused():
    with pytest.raises(RuntimeError):
        art.validate_mapping((replace(KIT_XY, total=""), KIT_EX))
    with pytest.raises(RuntimeError):
        art.validate_mapping((replace(KIT_XY, total="10"), KIT_EX))
    art.validate_mapping((KIT_XY, KIT_EX))
    art.validate_mapping(art.active_entries(v2=True))


@pytest.mark.asyncio
async def test_a_shared_expansion_is_asked_for_once():
    class Client:
        calls = []

        async def list_expansions(self):
            self.calls.append("expansions")
            return [expansion(KIT_EX)]

        async def list_blueprints(self, *, expansion_id):
            self.calls.append(expansion_id)
            return []
    refs = [ref(KIT_EX, "1/10", "Bagon", 1), ref(KIT_XY, "1/30", "Grass Energy", 1)]
    client = Client()
    _, exports, failures, requests = await art.fetch_exports(client, (KIT_XY, KIT_EX), refs, sleep=AsyncMock())
    assert client.calls == ["expansions", 1933] and requests == 2 and not failures


# --------------------------------------------------------------- full size

def test_full_picture_is_the_same_file_in_the_same_blueprint_folder():
    row = blueprint(JP, 101, "Snivy", "001")
    url = art.full_picture_url(row)
    assert url == "https://cardtrader.com/uploads/blueprints/image/101/card-101.jpg"
    assert catalogue_browser.provider_reference_artwork_url(url, "TCGdex", "POKEMON_TCG")
    for bad in ("/uploads/blueprints/image/999/card-101.jpg",        # another blueprint
                "/uploads/blueprints/image/101/other.jpg",           # another file
                "/uploads/blueprints/image/101/preview_card-101.jpg",
                "/uploads/blueprints/image/101/../x/card-101.jpg",
                "https://evil.example/uploads/blueprints/image/101/card-101.jpg", None, 7):
        row["image"] = {"url": bad}
        assert art.full_picture_url(row) is None
    row.pop("image")
    assert art.full_picture_url(row) is None
    assert art.full_picture_url(blueprint(JP, 101, "Snivy", "001", full=False)) is None


@pytest.mark.parametrize("url,expected", [
    ("https://cardtrader.com/uploads/blueprints/image/5/preview_a-b(2).jpg",
     "https://cardtrader.com/uploads/blueprints/image/5/a-b(2).jpg"),
    ("https://www.cardtrader.com/uploads/blueprints/image/5/preview_x.png",
     "https://cardtrader.com/uploads/blueprints/image/5/x.png"),
    ("https://cardtrader.com/uploads/blueprints/image/5/x.png", None),          # already full
    ("https://cardtrader.com/uploads/blueprints/image/5/preview_.png", None),
    ("https://cardtrader.com/uploads/blueprints/image/5/preview_x.png?a=1", None),
    ("http://cardtrader.com/uploads/blueprints/image/5/preview_x.png", None),
    ("https://evil.example/uploads/blueprints/image/5/preview_x.png", None),
    (None, None),
])
def test_full_size_address_from_a_stored_thumbnail(url, expected):
    assert art.full_size_from_preview(url) == expected


class Db:
    """Stand-in for the fill's database (see tests/test_cardtrader_pokemon_pictures.py)."""

    def __init__(self, refs):
        self.refs, self.writes, self.receipts = refs, [], []

    @asynccontextmanager
    async def connection(self, *_a, **_k):
        yield self

    async def fetchrow(self, sql, *args):
        return None

    async def fetch(self, sql, languages, sets):
        wanted = set(zip(languages, sets))
        return [r for r in self.refs if (r["language"], r["set_id"]) in wanted]

    async def fetchval(self, sql, *args):
        if sql == art.MIRROR_POLICY_SQL:
            return 2
        if "insert into tcg.reference_sync_runs" in sql:
            return uuid4()
        assert sql == art.WRITE_SQL
        for row in self.refs:
            if row["provider_id"] == args[1] and not row["image_url"]:
                row["image_url"] = args[6]
                self.writes.append((args[1], args[6], json.loads(args[7])))
                return args[1]
        return None

    async def execute(self, *args):
        self.receipts.append(args)


@pytest.fixture
def fill(monkeypatch):
    refs, expansions, exports = japanese_world()
    db, downloads = Db(refs), []
    monkeypatch.setattr(art, "user_connection", db.connection)
    monkeypatch.setattr(art, "require_platform_admin", AsyncMock())
    monkeypatch.setenv(art.ENABLED_FLAG, "true")

    class Client:
        async def list_expansions(self):
            return expansions

        async def list_blueprints(self, *, expansion_id):
            return exports[expansion_id]
    return SimpleNamespace(db=db, downloads=downloads, exports=exports,
                           run=lambda **kw: art.run(None, uuid4(), Client(), sleep=AsyncMock(),
                                                    entries=(JP_V2,), **kw))


@pytest.mark.asyncio
async def test_fill_stores_the_full_upload_with_its_rule_in_the_evidence(fill, monkeypatch):
    async def image(url, **_kw):
        fill.downloads.append(url)
        return SimpleNamespace(data=b"big")
    monkeypatch.setattr(art, "reference_image_bytes", image)
    report = await fill.run(apply=True)
    assert report["written"] == 1 and fill.downloads == [
        "https://cardtrader.com/uploads/blueprints/image/179/card-179.jpg"]
    _, url, evidence = fill.db.writes[0]
    assert url.endswith("/179/card-179.jpg") and evidence["picture_size"] == "FULL"
    assert evidence["preview_image_url"].endswith("/179/preview_card-179.jpg")
    assert evidence["match_basis"].endswith("_V2") and evidence["second_pass_flag"] == art.V2_FLAG
    assert evidence["match_rules"]["name"] == "NOT_CHECKABLE_NUMBERING_VERIFIED"


@pytest.mark.asyncio
async def test_fill_falls_back_to_the_thumbnail_when_the_full_file_is_unusable(fill, monkeypatch):
    async def image(url, **_kw):
        fill.downloads.append(url)
        return None if "preview_" not in url else SimpleNamespace(data=b"small")
    monkeypatch.setattr(art, "reference_image_bytes", image)
    report = await fill.run(apply=True)
    assert report["written"] == 1 and len(fill.downloads) == 2
    _, url, evidence = fill.db.writes[0]
    assert "preview_" in url and evidence["picture_size"] == "PREVIEW" and "preview_image_url" not in evidence


@pytest.mark.asyncio
async def test_fill_writes_nothing_when_neither_picture_downloads(fill, monkeypatch):
    monkeypatch.setattr(art, "reference_image_bytes", AsyncMock(return_value=None))
    report = await fill.run(apply=True)
    assert report["matched"] == 1 and report["verified"] == report["written"] == 0 and fill.db.writes == []


@pytest.mark.asyncio
async def test_plain_match_keeps_its_first_pass_basis(fill, monkeypatch):
    fill.db.refs[0]["image_url"] = None      # Snivy: name checked, language stated
    monkeypatch.setattr(art, "reference_image_bytes", AsyncMock(return_value=SimpleNamespace(data=b"x")))
    await fill.run(apply=True)
    evidence = {pid: ev for pid, _, ev in fill.db.writes}
    assert evidence["SV11B-1"]["match_basis"] == "REVIEWED_EXPANSION_EXACT_NUMBER_NAME_LANGUAGE_UNIQUE_BLUEPRINT"
    assert "match_rules" not in evidence["SV11B-1"]


# ------------------------------------------------------- thumbnail upgrade job

PREVIEW = "https://cardtrader.com/uploads/blueprints/image/{0}/preview_card-{0}.jpg"


class UpgradeDb:
    def __init__(self, rows):
        self.rows, self.receipts, self.previous = rows, [], None

    @asynccontextmanager
    async def connection(self, *_a, **_k):
        yield self

    async def fetch(self, sql, language, provider_id, limit):
        assert sql == art.FULL_SIZE_READ_SQL
        found = sorted((r for r in self.rows if "/preview_" in r["image_url"]
                        and (r["language"], r["provider_id"]) > (language, provider_id)),
                       key=lambda r: (r["language"], r["provider_id"]))
        return [dict(r) for r in found[:limit]]

    async def fetchrow(self, sql, *args):
        assert sql == art.PREVIOUS_SQL and args == (art.FULL_SIZE_JOB,)
        return self.previous

    async def fetchval(self, sql, *args):
        if sql == art.FULL_SIZE_COUNT_SQL:
            return sum("/preview_" in r["image_url"] for r in self.rows)
        if sql == art.SKIP_RECEIPT_SQL:
            self.receipts.append((args[1], json.loads(args[2])))
            return uuid4()
        assert sql == art.FULL_SIZE_WRITE_SQL
        language, provider_id, old, new, upgrade = args
        for row in self.rows:
            if (row["language"], row["provider_id"]) == (language, provider_id) and row["image_url"] == old:
                row["image_url"] = new
                row["image_reference"] = {**(row["image_reference"] or {}), **json.loads(upgrade)}
                return provider_id
        return None


@pytest.fixture
def upgrade(monkeypatch):
    rows = [dict(language="Japanese", provider_id=f"SV11B-{n:03}", image_url=PREVIEW.format(n),
                 image_reference={"blueprint_id": n, "image_url": PREVIEW.format(n), "content_sha256": "old"})
            for n in range(1, 6)]
    rows.append(dict(language="English", provider_id="base1-4",
                     image_url="https://assets.tcgdex.net/en/base/base1/4/high.webp", image_reference=None))
    db = UpgradeDb(rows)
    monkeypatch.setattr(art, "user_connection", db.connection)
    monkeypatch.setattr(art, "require_platform_admin", AsyncMock())
    monkeypatch.setattr(art, "reference_image_bytes", AsyncMock(return_value=SimpleNamespace(data=b"full")))
    monkeypatch.delenv("DROP_RATE_CATALOGUE_BULK_HOLD", raising=False)
    monkeypatch.setenv(art.FULL_SIZE_FLAG, "true")
    return db


@pytest.mark.asyncio
async def test_upgrade_switch_is_off_by_default(upgrade, monkeypatch):
    monkeypatch.delenv(art.FULL_SIZE_FLAG)
    assert art.full_size_enabled() is False
    with pytest.raises(RuntimeError):
        await art.upgrade_preview_pictures(None, uuid4(), apply=True)
    assert await art.full_size_daily(None, uuid4()) is None
    assert upgrade.receipts == [] and all("/preview_" in r["image_url"] for r in upgrade.rows[:5])


@pytest.mark.asyncio
async def test_upgrade_dry_run_reports_and_writes_nothing(upgrade):
    report = await art.upgrade_preview_pictures(None, uuid4())
    assert report["dry_run"] is True and report["looked_at"] == 5 and report["full_size_found"] == 5
    assert report["written"] == 0 and report["thumbnails_before"] == 5
    assert all("/preview_" in r["image_url"] for r in upgrade.rows[:5])


@pytest.mark.asyncio
async def test_upgrade_swaps_the_thumbnail_and_keeps_the_old_address(upgrade):
    report = await art.upgrade_preview_pictures(None, uuid4(), apply=True)
    assert report["written"] == 5
    row = upgrade.rows[0]
    assert row["image_url"] == "https://cardtrader.com/uploads/blueprints/image/1/card-1.jpg"
    reference = row["image_reference"]
    assert reference["image_url"] == row["image_url"] and reference["preview_image_url"] == PREVIEW.format(1)
    assert reference["preview_content_sha256"] == "old" and reference["blueprint_id"] == 1
    assert upgrade.rows[5]["image_url"].startswith("https://assets.tcgdex.net/")   # other sources untouched
    again = await art.upgrade_preview_pictures(None, uuid4(), apply=True)      # idempotent
    assert again["looked_at"] == again["written"] == 0


@pytest.mark.asyncio
async def test_upgrade_keeps_the_thumbnail_when_the_full_file_is_unusable(upgrade, monkeypatch):
    async def image(url, **_kw):
        return None if "/3/" in url else SimpleNamespace(data=b"full")
    monkeypatch.setattr(art, "reference_image_bytes", image)
    report = await art.upgrade_preview_pictures(None, uuid4(), apply=True)
    assert report["written"] == 4 and report["kept_thumbnail"] == {"FULL_FILE_NOT_USABLE": 1}
    assert upgrade.rows[2]["image_url"] == PREVIEW.format(3)


@pytest.mark.asyncio
async def test_upgrade_never_overwrites_a_row_changed_meanwhile(upgrade, monkeypatch):
    async def image(url, **_kw):
        upgrade.rows[0]["image_url"] = "https://assets.tcgdex.net/ja/x/1/high.webp"
        return SimpleNamespace(data=b"full")
    monkeypatch.setattr(art, "reference_image_bytes", image)
    report = await art.upgrade_preview_pictures(None, uuid4(), apply=True)
    assert report["written"] == 4 and upgrade.rows[0]["image_url"].startswith("https://assets.tcgdex.net/")


@pytest.mark.asyncio
async def test_upgrade_is_bounded_and_resumes_from_its_cursor(upgrade):
    first = await art.upgrade_preview_pictures(None, uuid4(), apply=True, limit=2)
    assert first["written"] == 2 and first["cursor"] == ["Japanese", "SV11B-002"]
    second = await art.upgrade_preview_pictures(None, uuid4(), apply=True, limit=2, cursor=first["cursor"])
    assert second["written"] == 2 and second["cursor"] == ["Japanese", "SV11B-004"]
    last = await art.upgrade_preview_pictures(None, uuid4(), apply=True, limit=2, cursor=second["cursor"])
    assert last["written"] == 1 and last["cursor"] == ["", ""]                  # wraps round next time
    for bad in (0, -1, 1001, "5"):
        with pytest.raises(ValueError):
            await art.upgrade_preview_pictures(None, uuid4(), limit=bad)


@pytest.mark.asyncio
async def test_upgrade_daily_runs_once_a_day_from_the_last_cursor(upgrade, monkeypatch):
    seen = {}
    original = art.upgrade_preview_pictures

    async def spy(pool, actor, **kw):
        seen.update(kw)
        return await original(pool, actor, **kw)
    monkeypatch.setattr(art, "upgrade_preview_pictures", spy)
    upgrade.previous = {"status": "COMPLETE", "started_at": NOW - timedelta(hours=25),
                        "report": json.dumps({"cursor": ["Japanese", "SV11B-003"]})}
    report = await art.full_size_daily(None, uuid4())
    assert seen == {"apply": True, "cursor": ["Japanese", "SV11B-003"]} and report["written"] == 2
    assert upgrade.receipts[-1][0] == "COMPLETE"
    upgrade.previous = {"status": "COMPLETE", "started_at": NOW - timedelta(hours=1), "report": "{}"}
    assert (await art.full_size_daily(None, uuid4()))["reason"] == "DAILY_LIMIT"


@pytest.mark.asyncio
async def test_upgrade_daily_failure_is_recorded_and_never_raises(upgrade, monkeypatch):
    monkeypatch.setattr(art, "upgrade_preview_pictures", AsyncMock(side_effect=RuntimeError("boom")))
    report = await art.full_size_daily(None, uuid4())
    assert report == {"reason": "RuntimeError", "written": 0}
    assert upgrade.receipts == [("FAILED", {"reason": "RuntimeError", "written": 0})]


@pytest.mark.asyncio
async def test_upgrade_daily_respects_the_bulk_hold(upgrade, monkeypatch):
    monkeypatch.setenv("DROP_RATE_CATALOGUE_BULK_HOLD", "true")
    assert (await art.full_size_daily(None, uuid4()))["reason"] == "OPERATOR_BULK_HOLD"
    assert all("/preview_" in r["image_url"] for r in upgrade.rows[:5])


def test_daily_pass_calls_the_upgrade_and_survives_its_failure():
    source = (Path(__file__).resolve().parents[1] / "backend" / "app" / "catalogue_maintenance.py").read_text()
    block = source[source.index("cardtrader_full_size_daily(pool,actor)") - 300:][:500]
    assert "try:" in block and "CARDTRADER_PICTURE_FULL_SIZE_FAILED" in block


def test_upgrade_sql_only_touches_thumbnails_of_tcgdex_pokemon():
    assert "preview_" in art.FULL_SIZE_PATTERN and "r.image_url=$3" in art.FULL_SIZE_WRITE_SQL
    assert "provider,r.system_code,r.language,r.provider_id)=('TCGdex','POKEMON_TCG'" in art.FULL_SIZE_WRITE_SQL
