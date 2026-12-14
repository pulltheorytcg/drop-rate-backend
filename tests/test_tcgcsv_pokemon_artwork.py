"""TCGCSV picture fill for blank Pokémon references: exact, blank-only, fail-closed."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app import catalogue_browser, r2_reference_images
from app import tcgcsv_pokemon_artwork as art
from app.recognition_images import _trusted_reference_url
from app.tcgcsv_market import SourceError

NOW = datetime.now(timezone.utc)
JP = art.SetGroup("Japanese", "SM6", "禁断の光", "2018-03-02", 23685, "SM6: Forbidden Light", "2018-03-02")
EN = art.SetGroup("English", "2023sv", "McDonald's Collection 2023", "2023-08-01", 23306,
                  "McDonald's Promos 2023", "2023-09-12")
VINTAGE = art.SetGroup("Japanese", "PMCG2", "ポケモンジャングル", "1997-03-05", 23722, "Pokemon Jungle",
                       "1997-03-05", "NAME")
ENTRIES = (JP, EN, VINTAGE)


def ref(entry, number, name, n, image=None):
    return dict(provider="TCGdex", system_code="POKEMON_TCG", language=entry.language,
                provider_id=f"{entry.set_id}-{n:03}", set_id=entry.set_id, name=name,
                card_number=number, rarity=None, image_url=image,
                source_url=f"https://api.tcgdex.net/v2/x/cards/{entry.set_id}-{n:03}",
                set_name=entry.set_name, set_release=entry.set_release)


def product(entry, pid, name, number=None, *, images=1, rarity="Common"):
    fields = [dict(name="Rarity", value=rarity)] if rarity else []
    if number:
        fields.append(dict(name="Number", value=number))
    return dict(productId=pid, name=name, cleanName=name, categoryId=entry.category,
                groupId=entry.group_id, imageCount=images,
                imageUrl=f"https://tcgplayer-cdn.tcgplayer.com/product/{pid}_200w.jpg",
                url=f"https://www.tcgplayer.com/product/{pid}/pokemon-card-{pid}",
                presaleInfo=dict(isPresale=False, releasedOn=None, note=None),
                modifiedOn="2026-12-01T00:00:00", extendedData=fields)


def group(entry):
    return dict(groupId=entry.group_id, name=entry.group_name, abbreviation="X",
                categoryId=entry.category, publishedOn=entry.group_published + "T00:00:00")


def body(rows):
    return dict(success=True, errors=[], results=rows, totalItems=len(rows))


def world():
    refs = [ref(JP, "001/94", "タマタマ", 1), ref(JP, "002/94", "アローラナッシー", 2),
            ref(JP, "003/94", "ナッシー", 3, image="https://assets.tcgdex.net/ja/sm/SM6/003/high.webp"),
            ref(EN, "6/15", "Pikachu", 1), ref(VINTAGE, "024/48", "ピカチュウ", 1),
            ref(VINTAGE, "001/48", "ニドラン♀", 2)]
    products = {
        JP.group_id: [product(JP, 101, "Exeggcute - 001/094", "001/094"),
                      product(JP, 102, "Alolan Exeggutor - 002/094", "002/094"),
                      product(JP, 103, "Exeggutor - 003/094", "003/094")],
        EN.group_id: [product(EN, 201, "Pikachu - 006/015", "006/015", rarity="Promo")],
        VINTAGE.group_id: [product(VINTAGE, 301, "Pikachu"), product(VINTAGE, 302, "Nidoran F")],
    }
    groups = {85: [group(JP), group(VINTAGE)], 3: [group(EN)]}
    return refs, groups, products


def test_happy_path_matches_exact_unique_numbers_and_unique_vintage_names():
    refs, groups, products = world()
    matches, report = art.plan(refs, groups, products, entries=ENTRIES)
    found = {(r["provider_id"], p["productId"], basis) for _, r, p, basis in matches}
    assert found == {("SM6-001", 101, "EXACT_SET_NUMBER_UNIQUE_SOURCE_PRODUCT"),
                     ("SM6-002", 102, "EXACT_SET_NUMBER_UNIQUE_SOURCE_PRODUCT"),
                     ("2023sv-001", 201, "EXACT_SET_NUMBER_UNIQUE_SOURCE_PRODUCT"),
                     ("PMCG2-001", 301, "EXACT_SET_UNIQUE_NAME_NO_SOURCE_NUMBER"),
                     ("PMCG2-002", 302, "EXACT_SET_UNIQUE_NAME_NO_SOURCE_NUMBER")}
    assert report["Japanese:SM6"] | {} == {"language": "Japanese", "group_id": 23685, "blanks": 2,
                                           "matched": 2, "ambiguous": 0, "unmatched": 0}


def test_existing_image_is_never_a_candidate_and_write_sql_refuses_to_replace():
    refs, groups, products = world()
    matches, _ = art.plan(refs, groups, products, entries=ENTRIES)
    assert "SM6-003" not in {r["provider_id"] for _, r, _, _ in matches}
    assert "nullif(btrim(r.image_url),'') is null" in art.WRITE_SQL
    assert "r.source_url=$6" in art.WRITE_SQL and "r.name=$4" in art.WRITE_SQL


@pytest.mark.parametrize("change", ["second_product", "unpictured_variant", "second_reference", "vintage_variant"])
def test_ambiguity_on_either_side_is_skipped(change):
    refs, groups, products = world()
    if change == "second_product":
        products[JP.group_id].append(product(JP, 109, "Exeggcute - 001/094 (Master Ball Pattern)", "001/094"))
    if change == "unpictured_variant":
        # A product with no picture still makes the number ambiguous.
        products[JP.group_id].append(product(JP, 109, "Exeggcute (Poke Ball)", "001/094", images=0))
    if change == "second_reference":
        refs.append(ref(JP, "1/94", "タマタマ", 9, image="https://assets.tcgdex.net/x.webp"))
    if change == "vintage_variant":
        products[VINTAGE.group_id].append(product(VINTAGE, 309, "Pikachu (No Rarity)"))
    matches, report = art.plan(refs, groups, products, entries=ENTRIES)
    ids = {r["provider_id"] for _, r, _, _ in matches}
    if change == "vintage_variant":
        assert "PMCG2-001" not in ids and report["Japanese:PMCG2"]["ambiguous"] == 1
    else:
        assert "SM6-001" not in ids and "SM6-002" in ids
        assert report["Japanese:SM6"]["ambiguous"] == 1


def test_name_conflict_missing_picture_and_untranslatable_vintage_names_stay_blank():
    refs, groups, products = world()
    products[JP.group_id][0]["name"] = "Pikachu - 001/094"       # translated name disagrees
    products[JP.group_id][1]["imageCount"] = 0                    # no source picture
    refs.append(ref(VINTAGE, "047/48", "わるいカビゴン", 3))        # no defensible key
    matches, report = art.plan(refs, groups, products, entries=ENTRIES)
    assert not {"SM6-001", "SM6-002", "PMCG2-003"} & {r["provider_id"] for _, r, _, _ in matches}
    assert report["Japanese:SM6"]["name_conflict"] == 1
    assert report["Japanese:SM6"]["no_source_picture"] == 1
    assert report["Japanese:PMCG2"]["no_defensible_key"] == 1


def test_english_requires_the_same_name_and_promo_numerators_need_the_promo_total():
    refs, groups, products = world()
    products[EN.group_id][0]["name"] = "Raichu - 006/015"
    _, report = art.plan(refs, groups, products, entries=ENTRIES)
    assert report["English:2023sv"]["name_conflict"] == 1
    promo = art.SetGroup("Japanese", "SV-P", "SVプロモ", "2022-11-29", 23779, "SV-P Promotional Cards",
                         "2024-10-18", "NUMERATOR", promo_total="SV-P")
    refs = [ref(promo, "021", "博士の研究", 1), ref(promo, "022", "博士の研究", 2)]
    products = {promo.group_id: [product(promo, 1, "Professor's Research - 021/SV-P", "021/SV-P"),
                                 product(promo, 2, "Professor's Research - 022/SM-P", "022/SM-P")]}
    matches, report = art.plan(refs, {85: [group(promo)]}, products, entries=(promo,))
    assert [r["provider_id"] for _, r, _, _ in matches] == ["SV-P-001"]
    assert report["Japanese:SV-P"]["number_mismatch"] == 1


@pytest.mark.parametrize("field,value,reason", [
    ("name", "SM6: Forbidden Light (Reprint)", "GROUP_CHANGED"),
    ("publishedOn", "2019-03-02T00:00:00", "GROUP_CHANGED"),
    ("groupId", 99999, "GROUP_MISSING"),
])
def test_changed_or_missing_source_group_fails_closed(field, value, reason):
    refs, groups, products = world()
    groups[85][0][field] = value
    matches, report = art.plan(refs, groups, products, entries=ENTRIES)
    assert report["Japanese:SM6"]["reason"] == reason
    assert not [m for m in matches if m[0] is JP]


def test_changed_reference_set_fails_closed():
    refs, groups, products = world()
    for row in refs:
        if row["set_id"] == "SM6":
            row["set_release"] = "2018-03-09"
    _, report = art.plan(refs, groups, products, entries=ENTRIES)
    assert report["Japanese:SM6"]["reason"] == "REFERENCE_SET_CHANGED"


@pytest.mark.parametrize("url,expected", [
    ("https://tcgplayer-cdn.tcgplayer.com/product/573997_in_1000x1000.jpg", True),
    ("https://tcgplayer-cdn.tcgplayer.com/product/573997_200w.jpg", True),
    ("http://tcgplayer-cdn.tcgplayer.com/product/573997_in_1000x1000.jpg", False),
    ("https://tcgplayer-cdn.tcgplayer.com.evil.test/product/573997_200w.jpg", False),
    ("https://evil.test/product/573997_200w.jpg", False),
    ("https://tcgplayer-cdn.tcgplayer.com:8443/product/573997_200w.jpg", False),
    ("https://user:pw@tcgplayer-cdn.tcgplayer.com/product/573997_200w.jpg", False),
    ("https://tcgplayer-cdn.tcgplayer.com/product/573997_200w.jpg?x=1", False),
    ("https://tcgplayer-cdn.tcgplayer.com/product/573997_200w.jpg#a", False),
    ("https://tcgplayer-cdn.tcgplayer.com/product/../573997_200w.jpg", False),
    ("https://tcgplayer-cdn.tcgplayer.com/other/573997_200w.jpg", False),
    ("https://tcgplayer-cdn.tcgplayer.com/product/573997.png", False),
    ("https://www.tcgplayer.com/product/573997_200w.jpg", False),
    (None, False),
])
def test_only_the_exact_tcgplayer_picture_path_is_accepted_everywhere(url, expected):
    assert art.tcgplayer_image_url(url) is expected
    assert catalogue_browser.provider_reference_artwork_url(url, "TCGdex", "POKEMON_TCG") is expected
    assert r2_reference_images.accepted_reference_url(url, "TCGdex", "POKEMON_TCG") is expected
    assert _trusted_reference_url(url) is expected
    # Another provider/game never relays this host.
    assert not catalogue_browser.provider_reference_artwork_url(url, "Bandai Official", "POKEMON_TCG")
    assert not catalogue_browser.provider_reference_artwork_url(url, "TCGdex", "ONE_PIECE_CARD_GAME")


def test_feed_picture_must_belong_to_the_same_product():
    refs, groups, products = world()
    products[JP.group_id][0]["imageUrl"] = "https://tcgplayer-cdn.tcgplayer.com/product/999_200w.jpg"
    products[JP.group_id][1]["url"] = "https://www.tcgplayer.com/product/1/other"
    _, report = art.plan(refs, groups, products, entries=ENTRIES)
    assert report["Japanese:SM6"]["picture_url_invalid"] == 1
    assert report["Japanese:SM6"]["product_url_invalid"] == 1


@pytest.mark.parametrize("change", ["duplicate_id", "wrong_group", "bad_fields", "two_numbers"])
def test_invalid_provider_products_fail_closed(change):
    refs, groups, products = world()
    rows = products[JP.group_id]
    if change == "duplicate_id":
        rows.append(deepcopy(rows[0]))
    if change == "wrong_group":
        rows[0]["groupId"] = 1
    if change == "bad_fields":
        rows[0]["extendedData"] = "Number=001"
    if change == "two_numbers":
        rows[0]["extendedData"].append(dict(name="Number", value="002/094"))
    with pytest.raises(SourceError):
        art.plan(refs, groups, products, entries=ENTRIES)


def test_number_key_and_names():
    assert art.number_key("001/094") == art.number_key("1/94")
    assert art.number_key("SWSH001") == art.number_key("SWSH1")
    assert art.number_key("001/094") != art.number_key("001/095")
    assert art.number_key("075/076 / 076/076") is None
    assert art.number_key("146a/162") != art.number_key("146/162")
    assert art.base_name(product(EN, 1, "Bulbasaur - 1/25", "001/025")) == "Bulbasaur"
    assert art.variant_free(art.base_name(product(JP, 1, "Charmeleon - 045/M-P (GYM)", "045/M-P"))) == "Charmeleon"
    assert art.name_key("Nidoran♂") == art.name_key("Nidoran M") != art.name_key("Nidoran F")


def test_mapping_is_one_set_to_one_group_and_every_note_is_reviewed():
    ids = [e.group_id for e in art.SET_GROUPS if e.group_id]
    assert len(ids) == len(set(ids))
    assert len({(e.language, e.set_id) for e in art.SET_GROUPS}) == len(art.SET_GROUPS)
    assert all(e.key in {None, "NUMBER", "NUMERATOR", "NAME"} for e in art.SET_GROUPS)
    assert all(e.note for e in art.SET_GROUPS if e.key is None)
    assert all(not e.promo_total or e.key == "NUMERATOR" for e in art.SET_GROUPS)


# ---------------------------------------------------------------- run()

class FakeDb:
    def __init__(self, refs, previous=None):
        self.refs = {r["provider_id"]: dict(r) for r in refs}
        self.previous, self.receipts, self.writes = previous, [], []
        self.policies = 2  # migration 20261214220000 applied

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
        return [dict(r) for r in self.refs.values() if (r["language"], r["set_id"]) in wanted]

    async def fetchval(self, sql, *args):
        if sql == art.MIRROR_POLICY_SQL:
            return self.policies
        if sql == art.SKIP_RECEIPT_SQL:
            self.receipts.append({"source": args[0], "status": args[1], "report": json.loads(args[2]),
                                  "started_at": datetime.now(timezone.utc)})
            return uuid4()
        if "insert into tcg.reference_sync_runs" in sql:
            self.receipts.append({"source": args[0], "status": "RUNNING",
                                  "started_at": datetime.now(timezone.utc)})
            return uuid4()
        assert sql == art.WRITE_SQL
        language, provider_id, set_id, name, number, source_url, url, evidence = args
        row = self.refs.get(provider_id)
        if (not row or row["language"] != language or row["set_id"] != set_id or row["name"] != name
                or row["card_number"] != number or row["source_url"] != source_url
                or str(row.get("image_url") or "").strip()):
            return None
        row["image_url"], row["evidence"] = url, {"image_reference": json.loads(evidence)}
        self.writes.append(provider_id)
        return provider_id

    async def execute(self, sql, run_id, status, sets, cards, report):
        self.receipts[-1].update(status=status, cards=cards, report=json.loads(report))


def transport(groups, products, *, stamp=None, seen=None, oversized=None):
    stamp = stamp or NOW.strftime("%Y-%m-%dT%H:%M:%S+0000")

    def handler(request):
        if seen is not None:
            seen.append((request.url.path, request.headers.get("user-agent")))
        path = request.url.path.lstrip("/")
        if oversized and path == oversized:
            return httpx.Response(200, content=b" " * (8_000_001))
        if path == "last-updated.txt":
            return httpx.Response(200, text=stamp)
        parts = path.split("/")
        if parts[-1] == "groups":
            return httpx.Response(200, json=body(groups[int(parts[1])]))
        if parts[-1] == "products":
            return httpx.Response(200, json=body(products[int(parts[2])]))
        return httpx.Response(404)
    return httpx.MockTransport(handler)


@pytest.fixture
def harness(monkeypatch):
    refs, groups, products = world()
    db = FakeDb(refs)
    downloads = []

    async def image(url, **limits):
        downloads.append(url)
        assert limits == {"max_bytes": art.MAX_IMAGE_BYTES, "timeout_seconds": 12}
        return SimpleNamespace(data=b"jpeg bytes for " + url.encode())

    monkeypatch.setattr(art, "user_connection", db.connection)
    monkeypatch.setattr(art, "require_platform_admin", AsyncMock())
    monkeypatch.setattr(art, "reference_image_bytes", image)
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    return SimpleNamespace(db=db, groups=groups, products=products, downloads=downloads)


@pytest.mark.asyncio
async def test_apply_needs_the_flag(harness, monkeypatch):
    monkeypatch.delenv(art.ENABLED_FLAG, raising=False)
    assert art.enabled() is False
    with pytest.raises(RuntimeError):
        await art.run(None, uuid4(), apply=True, entries=ENTRIES)
    assert harness.db.receipts == [] and harness.db.writes == []


@pytest.mark.asyncio
async def test_dry_run_reads_only_and_reports(harness, monkeypatch):
    seen = []
    async with httpx.AsyncClient(transport=transport(harness.groups, harness.products, seen=seen)) as http:
        report = await art.run(None, uuid4(), http_client=http, entries=ENTRIES)
    assert report["status"] == "COMPLETE" and report["dry_run"] is True
    assert report["matched"] == 5 and report["written"] == 0
    assert harness.db.writes == [] and harness.db.receipts == [] and harness.downloads == []
    assert all(agent == "DropRate/1.0 (daily catalogue sync)" for _, agent in seen)
    assert report["requests"] == len(seen) <= art.MAX_REQUESTS


@pytest.mark.asyncio
async def test_apply_writes_verified_blanks_with_provenance_and_rerun_is_idempotent(harness, monkeypatch):
    monkeypatch.setenv(art.ENABLED_FLAG, "true")
    async with httpx.AsyncClient(transport=transport(harness.groups, harness.products)) as http:
        report = await art.run(None, uuid4(), apply=True, http_client=http, entries=ENTRIES)
    assert report["status"] == "COMPLETE" and report["written"] == 5
    assert sorted(harness.db.writes) == ["2023sv-001", "PMCG2-001", "PMCG2-002", "SM6-001", "SM6-002"]
    row = harness.db.refs["SM6-001"]
    assert row["image_url"] == "https://tcgplayer-cdn.tcgplayer.com/product/101_in_1000x1000.jpg"
    evidence = row["evidence"]["image_reference"]
    assert evidence["scope"] == "REFERENCE_ONLY_NOT_APPROVED_MEDIA"
    assert evidence["source"] == "TCGCSV_TCGPLAYER_CATALOGUE"
    assert evidence["source_url"] == "https://tcgcsv.com/tcgplayer/85/23685/products"
    assert (evidence["product_id"], evidence["group_id"]) == (101, 23685)
    assert evidence["fetched_at"] and len(evidence["content_sha256"]) == 64
    # The existing picture was never touched.
    assert harness.db.refs["SM6-003"]["image_url"].startswith("https://assets.tcgdex.net/")
    receipt = harness.db.receipts[-1]
    assert receipt["source"] == art.JOB and receipt["status"] == "COMPLETE" and receipt["cards"] == 5
    harness.db.receipts[:] = [receipt]
    # Daily limit: a second apply within 24 hours does nothing.
    harness.db.previous = {"status": "COMPLETE", "started_at": NOW, "report": "{}"}
    again = await art.run(None, uuid4(), apply=True, entries=ENTRIES)
    assert again["reason"] == "DAILY_LIMIT" and len(harness.db.receipts) == 1
    # A later pass finds nothing left to fill and writes nothing.
    harness.db.previous = {"status": "COMPLETE", "started_at": NOW - timedelta(days=2), "report": "{}"}
    writes = list(harness.db.writes)
    async with httpx.AsyncClient(transport=transport(harness.groups, harness.products)) as http:
        again = await art.run(None, uuid4(), apply=True, http_client=http, entries=ENTRIES)
    assert again["matched"] == 0 and again["written"] == 0 and harness.db.writes == writes


@pytest.mark.asyncio
async def test_unverifiable_picture_is_not_written(harness, monkeypatch):
    monkeypatch.setenv(art.ENABLED_FLAG, "true")

    async def unavailable(url, **_):
        return None
    monkeypatch.setattr(art, "reference_image_bytes", unavailable)
    async with httpx.AsyncClient(transport=transport(harness.groups, harness.products)) as http:
        report = await art.run(None, uuid4(), apply=True, http_client=http, entries=ENTRIES)
    assert report["verified"] == 0 and report["written"] == 0 and harness.db.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,reason", [
    ("stale", "STALE_OR_FUTURE_BUILD"),
    ("oversized", "RESPONSE_BYTE_LIMIT"),
    ("invalid", "INVALID_COLLECTION"),
    ("http", "UPSTREAM_HTTP_500"),
])
async def test_bad_oversized_or_stale_feed_fails_closed(harness, monkeypatch, failure, reason):
    monkeypatch.setenv(art.ENABLED_FLAG, "true")
    stamp = (NOW - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%S+0000") if failure == "stale" else None
    inner = transport(harness.groups, harness.products, stamp=stamp,
                      oversized="tcgplayer/85/23685/products" if failure == "oversized" else None)

    def handler(request):
        if failure == "invalid" and request.url.path.endswith("/groups"):
            return httpx.Response(200, json={"success": False, "errors": ["x"], "results": []})
        if failure == "http" and request.url.path.endswith("/products"):
            return httpx.Response(500)
        return inner.handle_request(request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        report = await art.run(None, uuid4(), apply=True, http_client=http, entries=ENTRIES)
    assert report["status"] == "INCOMPLETE" and report["reason"] == reason
    assert report["written"] == 0 and harness.db.writes == [] and harness.downloads == []
    assert harness.db.receipts[-1]["status"] == "INCOMPLETE"


@pytest.mark.asyncio
async def test_pokemon_client_only_reads_reviewed_endpoints():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))) as http:
        client = art.export_client(http)
        for path in ("tcgplayer/3/1/prices", "tcgplayer/27/groups", "tcgplayer/85/../groups",
                     "https://evil.test/tcgplayer/85/groups"):
            with pytest.raises(SourceError, match="UNREVIEWED_ENDPOINT"):
                await client.get(path)
        assert client.requests == 0


def test_mirror_policy_migration_adds_only_the_picture_path():
    sql = (Path(__file__).resolve().parents[1] / "database/migrations/"
           "20261214220000_r2_tcgplayer_reference_images.sql").read_text(encoding="utf-8")
    guard = ("reference_image_mirrors.source_url ~ '^https://tcgplayer-cdn[.]tcgplayer[.]com/product/"
             "[1-9][0-9]{0,9}_(200w|400w|in_1000x1000)[.]jpg$'")
    assert sql.count(guard) == 2 and sql.count("alter policy reference_image_mirrors_") == 2
    for host in ("assets.tcgdex.net", "cardtrader[.]com", "www[.]pokemon-card[.]com", "narutocardgame[.]gg",
                 "www.dbs-cardgame.com", "onepiece-cardgame.com"):
        assert host in sql
    assert "r.image_url=reference_image_mirrors.source_url" in sql
    lowered = sql.lower()
    assert "grant" not in lowered and "revoke" not in lowered and "disable row level security" not in lowered
    assert "tcgplayer-cdn.tcgplayer.com" in r2_reference_images.PENDING_REFERENCE_IMAGES_SQL


# ------------------------------------------------------ daily catalogue pass

@pytest.fixture
def daily(harness, monkeypatch):
    real = httpx.AsyncClient
    monkeypatch.setattr(art.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport(harness.groups, harness.products), **kw))
    monkeypatch.setenv(art.ENABLED_FLAG, "true")
    monkeypatch.delenv("DROP_RATE_CATALOGUE_BULK_HOLD", raising=False)
    return harness


@pytest.mark.asyncio
async def test_daily_fill_does_nothing_with_the_flag_off(daily, monkeypatch):
    monkeypatch.delenv(art.ENABLED_FLAG)
    monkeypatch.setattr(art, "run", AsyncMock(side_effect=AssertionError("must not run")))
    assert await art.daily_fill(None, uuid4()) is None
    assert daily.db.receipts == [] and daily.db.writes == []


@pytest.mark.asyncio
async def test_daily_fill_runs_once_then_waits_24_hours(daily, monkeypatch):
    calls = []
    original = art.run

    async def counted(*args, **kw):
        calls.append(kw)
        return await original(*args, entries=ENTRIES, **kw)
    monkeypatch.setattr(art, "run", counted)
    first = await art.daily_fill(None, uuid4())
    assert first["status"] == "COMPLETE" and first["written"] == 5
    assert calls[0]["apply"] is True and calls[0]["limit"] == art.MAX_VERIFICATIONS == 1500
    second = await art.daily_fill(None, uuid4())
    assert second["reason"] == "DAILY_LIMIT" and len(daily.db.receipts) == 1
    assert len(daily.db.writes) == 5


@pytest.mark.asyncio
async def test_daily_fill_skips_without_the_mirror_policy_migration(daily):
    daily.db.policies = 0
    report = await art.daily_fill(None, uuid4())
    assert report["reason"] == "MIRROR_POLICY_MIGRATION_MISSING"
    assert daily.db.writes == [] and daily.downloads == []
    assert [(r["status"], r["report"]["reason"]) for r in daily.db.receipts] == [
        ("INCOMPLETE", "MIRROR_POLICY_MIGRATION_MISSING")]
    # Its receipt spaces out the retries like any other pass.
    assert (await art.daily_fill(None, uuid4()))["reason"] == "DAILY_LIMIT"


@pytest.mark.asyncio
async def test_daily_fill_respects_the_operator_bulk_hold(daily, monkeypatch):
    monkeypatch.setenv("DROP_RATE_CATALOGUE_BULK_HOLD", "true")
    monkeypatch.setattr(art, "run", AsyncMock(side_effect=AssertionError("must not run")))
    assert (await art.daily_fill(None, uuid4()))["reason"] == "OPERATOR_BULK_HOLD"
    assert daily.db.receipts == []


@pytest.mark.asyncio
async def test_daily_fill_failure_is_recorded_and_never_raises(daily, monkeypatch):
    monkeypatch.setattr(art, "run", AsyncMock(side_effect=RuntimeError("boom")))
    report = await art.daily_fill(None, uuid4())
    assert report == {"reason": "RuntimeError", "written": 0}
    assert [(r["status"], r["report"]["reason"]) for r in daily.db.receipts] == [("FAILED", "RuntimeError")]
