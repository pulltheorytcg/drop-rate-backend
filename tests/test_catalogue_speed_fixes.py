"""Speed and reliability fixes of 19 Dec 2026: every one is behind a switch that defaults off.

File-catalogue sort indexes, the one-source page read, the paged football browse, the readiness wait
and the Yu-Gi-Oh! page signing. Local bytes and fake SQL only; no provider or production access.
"""
import asyncio
import logging
from uuid import UUID

from fastapi import HTTPException
import pytest

from app import catalogue_browser as browser
from app import catalogue_collectibles
from app import r2_collectible_browse as collectibles
from app import r2_first_catalogue as codec
from app import r2_first_service as service
from app import yugioh_pictures

from tests.test_r2_first_service import (  # noqa: F401 - fixtures
    OWNER_A, Connection, cache, clean_runtime, publication, row, snapshots)

SORTS = ("name", "name_desc", "number", "newest", "oldest")


def mixed_rows():
    dates = ["2020-01-01", None, "2021-06-01", "2020-01-01", None, "2019-03-03"]
    return [row(f"p{n:03}", name=("alpha", "Beta", "ALPHA", "gamma", "beta")[n % 5] + f" {n % 7}",
                card_number=f"{'ab'[n % 2]}{n % 9:02}", set_id=f"S{n % 4}", set_name=f"Set {n % 4}",
                release_date=dates[n % 6]) for n in range(120)]


def index_names(snapshot):
    return {name for (name,) in snapshot._connection.execute("select name from sqlite_master where type='index'")}


# ---------------------------------------------------------------- sort indexes
@pytest.mark.asyncio
async def test_sort_indexes_are_not_built_unless_switched_on(snapshots, monkeypatch):
    monkeypatch.delenv("TCG_R2_FIRST_SORT_INDEXES_ENABLED", raising=False)
    assert not {"records_newest", "records_set_list"} & index_names(await snapshots(mixed_rows()))
    monkeypatch.setenv("TCG_R2_FIRST_SORT_INDEXES_ENABLED", "yes please")        # invalid value = off
    assert "records_newest" not in index_names(await snapshots(mixed_rows(), revision="fixture:two"))
    monkeypatch.setenv("TCG_R2_FIRST_SORT_INDEXES_ENABLED", "true")
    names = index_names(await snapshots(mixed_rows(), revision="fixture:three"))
    assert {"records_newest", "records_oldest", "records_type_newest", "records_type_oldest",
            "records_number_name", "records_set_list"} <= names


@pytest.mark.asyncio
async def test_every_sort_filter_and_page_is_identical_with_and_without_the_indexes(snapshots, monkeypatch):
    monkeypatch.setenv("TCG_R2_FIRST_SORT_INDEXES_ENABLED", "false")
    plain = await snapshots(mixed_rows())
    monkeypatch.setenv("TCG_R2_FIRST_SORT_INDEXES_ENABLED", "true")
    indexed = await snapshots(mixed_rows(), revision="fixture:indexed")
    checked = 0
    for sort in SORTS:
        for options in ({}, {"product_type": "CARD"}, {"set_id": "S1"}, {"q": "alpha"}):
            for offset in (0, 7, 100, 119, 500):
                a = plain.search(sort=sort, limit=10, offset=offset, **options)
                b = indexed.search(sort=sort, limit=10, offset=offset, **options)
                assert [r["provider_id"] for r in a["items"]] == [r["provider_id"] for r in b["items"]]
                assert a["total"] == b["total"]
                checked += 1
    assert checked == 100
    assert plain.sets() == indexed.sets()


# ---------------------------------------------------------- one-source page read
@pytest.mark.asyncio
@pytest.mark.parametrize("sort", SORTS)
async def test_one_source_page_is_the_same_page_read_once(snapshots, monkeypatch, sort):
    snapshot = await snapshots(mixed_rows())
    connection = Connection([cache(snapshot)])
    monkeypatch.setenv("TCG_R2_FIRST_SORT_INDEXES_ENABLED", "false")
    before = [await service.browse(connection, owner_id=OWNER_A, sort=sort, limit=10, offset=offset)
              for offset in (0, 10, 105, 115, 300)]
    reads, original = [], snapshot.search
    monkeypatch.setattr(snapshot, "search", lambda *a, **k: reads.append(k) or original(*a, **k))
    monkeypatch.setenv("TCG_R2_FIRST_SORT_INDEXES_ENABLED", "true")
    after = [await service.browse(connection, owner_id=OWNER_A, sort=sort, limit=10, offset=offset)
             for offset in (0, 10, 105, 115, 300)]
    for old, new in zip(before, after):
        assert [r["key"] for r in old["items"]] == [r["key"] for r in new["items"]]
        assert (old["total_count"], old["has_more"], old["offset"]) == (new["total_count"], new["has_more"], new["offset"])
    assert len(reads) == 5 and all(read["limit"] == 10 for read in reads)       # one read per page, never a walk


@pytest.mark.asyncio
async def test_two_sources_still_use_the_exact_merge(snapshots, monkeypatch):
    monkeypatch.setenv("TCG_R2_FIRST_SORT_INDEXES_ENABLED", "true")
    first = await snapshots([row("a1", name="Alpha"), row("a2", name="Zulu")], provider="first")
    second = await snapshots([row("b1", name="Beta")], provider="second")
    connection = Connection([cache(second), cache(first)])
    result = await service.browse(connection, owner_id=OWNER_A, sort="name", limit=2, offset=1)
    assert [r["provider_id"] for r in result["items"]] == ["b1", "a2"] and result["total_count"] == 3


# ------------------------------------------------------------ paged football browse
BIG = 130_378


def reference(n):
    return {"key": "x:" + f"{n:064x}", "name": f"Player {n:06}", "source_kind": "REFERENCE", "catalogue_id": None,
            "system_code": "SPORTS_CARDS", "card_number": str(n), "release_date": None, "metadata_only": True}


def canonical(n):
    return {"key": f"c:{n}", "name": f"Canonical {n:03}", "source_kind": "CATALOGUE", "catalogue_id": str(n),
            "system_code": "SPORTS_CARDS", "card_number": str(n), "release_date": None}


@pytest.fixture
def football(monkeypatch):
    state = {"canonical": [], "total": BIG, "reads": [], "sql": 0, "cold": False, "bad_total": False}

    async def fetch(connection, query, params, snapshot, **options):
        assert snapshot is None
        state["sql"] += 1
        return list(state["canonical"])

    async def browse(connection, **options):
        state["reads"].append(options)
        if state["cold"]:
            raise HTTPException(503, "This catalogue is warming or temporarily unavailable. Please retry shortly.",
                                headers={"Retry-After": "10"})
        start, limit = options["offset"], options["limit"]
        items = [reference(n) for n in range(start, min(start + limit, state["total"]))]
        return {"items": items, "has_more": start + limit < state["total"],
                "total_count": "many" if state["bad_total"] else state["total"], "offset": start}

    async def unchanged(connection, rows):
        return [dict(item) for item in rows]

    monkeypatch.setattr(collectibles.catalogue_r2_live, "fetch", fetch)
    monkeypatch.setattr(collectibles.r2_first_service, "browse", browse)
    monkeypatch.setattr(catalogue_collectibles, "with_collectible_details", unchanged)
    monkeypatch.setattr(browser, "with_signed_mirror", lambda item: dict(item))
    monkeypatch.setenv("TCG_COLLECTIBLE_PAGED_BROWSE_ENABLED", "true")
    return state


def page(**options):
    return asyncio.run(collectibles.browse_collectibles(
        object(), owner_id=OWNER_A, system_code="SPORTS_CARDS", category="SPORTS", sort="newest", **options))


def test_switch_off_keeps_today_s_answer_for_the_football_library(football, monkeypatch):
    monkeypatch.delenv("TCG_COLLECTIBLE_PAGED_BROWSE_ENABLED", raising=False)
    with pytest.raises(HTTPException) as error:
        page()
    assert error.value.status_code == 422 and football["reads"][0]["limit"] == 5_001


def test_first_football_page_reads_forty_rows_not_five_thousand(football):
    result = page(limit=40)
    assert [item["name"] for item in result["items"]] == [f"Player {n:06}" for n in range(40)]
    assert result["total_count"] == BIG and result["has_more"] is True
    assert result["ordering"] == "CANONICAL_FIRST_THEN_REFERENCE"
    assert [(read["limit"], read["offset"]) for read in football["reads"]] == [(40, 0)]


def test_pages_join_without_a_lost_or_repeated_row_across_the_canonical_boundary(football):
    football["canonical"] = [canonical(n) for n in range(7)]
    seen = []
    for offset in range(0, 40, 5):
        result = page(limit=5, offset=offset)
        seen += [item["key"] for item in result["items"]]
        assert result["total_count"] == BIG + 7
    expected = [f"c:{n}" for n in range(7)] + [reference(n)["key"] for n in range(33)]
    assert seen == expected and len(set(seen)) == 40
    # The same page asked twice (a retry) is the same page.
    assert [i["key"] for i in page(limit=5, offset=5)["items"]] == expected[5:10]


def test_a_small_library_keeps_the_exact_merge(football):
    football["total"] = 30
    football["canonical"] = [canonical(1)]
    result = page(limit=40)
    assert "ordering" not in result and result["total_count"] == 31
    assert football["reads"][-1]["limit"] == 5_001                   # the unchanged merge ran


def test_too_many_canonical_records_or_an_invalid_total_fall_back_to_today_s_answer(football):
    football["canonical"] = [canonical(n) for n in range(collectibles.MAX_PAGED_CANONICAL_ROWS + 1)]
    with pytest.raises(HTTPException) as error:
        page()
    assert error.value.status_code == 422
    football["canonical"], football["bad_total"], football["reads"] = [], True, []
    with pytest.raises(HTTPException) as error:                      # invalid index answer: never a guessed page
        page()
    assert error.value.status_code == 422


def test_a_cold_index_is_still_an_honest_503_with_retry_after(football):
    football["cold"] = True
    with pytest.raises(HTTPException) as error:
        page()
    assert error.value.status_code == 503 and error.value.headers == {"Retry-After": "10"}
    assert len(football["reads"]) == 1


def test_owned_only_and_deep_offsets_are_unchanged(football):
    football["canonical"] = [canonical(1)]
    result = page(owned="owned")
    assert [item["key"] for item in result["items"]] == ["c:1"] and football["reads"] == []
    with pytest.raises(HTTPException) as error:
        page(offset=5_001)
    assert error.value.status_code == 422


def test_slab_suggestions_keep_their_review_flags_on_the_paged_path(football, monkeypatch):
    monkeypatch.setattr(browser, "slab_candidate_supported", lambda item, **slab: item["name"].endswith("3"))
    result = page(limit=10, slab_name="Player 000003")
    assert [item["name"] for item in result["items"]] == ["Player 000003"]
    assert result["slab_review_required"] is True and result["slab_search_bounded"] is True


# ---------------------------------------------------------------- readiness wait
@pytest.fixture
def prewarm_state(monkeypatch):
    monkeypatch.setitem(service._prewarm, "started", None)
    monkeypatch.setitem(service._prewarm, "done", False)
    return service._prewarm


def test_readiness_never_waits_by_default_or_on_an_invalid_value(prewarm_state, monkeypatch):
    prewarm_state.update(started=service.time.monotonic(), done=False)
    monkeypatch.delenv("TCG_READY_WAITS_FOR_CATALOGUE_SECONDS", raising=False)
    assert service.warm_pending() is False
    for value in ("soon", "-5", "0", ""):
        monkeypatch.setenv("TCG_READY_WAITS_FOR_CATALOGUE_SECONDS", value)
        assert service.warm_pending() is False
    monkeypatch.setenv("TCG_READY_WAITS_FOR_CATALOGUE_SECONDS", "9999")
    assert service.ready_wait_seconds() == 100                       # under Railway's 120-second health check


def test_readiness_waits_only_while_the_load_runs_and_fails_open_after_the_wait(prewarm_state, monkeypatch):
    monkeypatch.setenv("TCG_READY_WAITS_FOR_CATALOGUE_SECONDS", "90")
    assert service.warm_pending() is False                           # the load never started (feature off)
    prewarm_state.update(started=service.time.monotonic(), done=False)
    assert service.warm_pending() is True
    prewarm_state["started"] -= 91
    assert service.warm_pending() is False                           # the wait ran out: serve anyway
    prewarm_state.update(started=service.time.monotonic(), done=True)
    assert service.warm_pending() is False


@pytest.mark.asyncio
async def test_prewarm_logs_how_long_the_cold_window_was_even_when_it_fails(prewarm_state, monkeypatch, caplog):
    def refuse(*args, **kwargs):
        raise RuntimeError("database unavailable")
    monkeypatch.setattr(service, "user_connection", refuse)
    monkeypatch.setenv("TCG_READY_WAITS_FOR_CATALOGUE_SECONDS", "90")
    with caplog.at_level(logging.WARNING), pytest.raises(Exception):
        await service.prewarm(None, OWNER_A)
    assert prewarm_state["done"] is True and service.warm_pending() is False
    assert any("R2_FIRST_PREWARM_DONE seconds=" in record.getMessage() for record in caplog.records)


def test_health_ready_reports_warming_after_the_database_check():
    import inspect
    from app import main
    source = inspect.getsource(main)
    assert source.index("DATABASE_WRITE_READY_SQL)") < source.index("r2_first_service.warm_pending()")
    assert '"catalogue": "warming"' in source


# ------------------------------------------------------------- Yu-Gi-Oh! page signing
class Pictures:
    def __init__(self):
        self.signed = []

    def signed_media_url(self, key):
        self.signed.append(key)
        if key == "broken":
            raise RuntimeError("signing failed")
        return "https://storage.example/" + key


def test_a_yugioh_page_is_signed_in_one_thread_hop_and_one_bad_key_spares_the_rest(monkeypatch):
    import app.object_storage as object_storage
    storage, hops = Pictures(), []
    monkeypatch.setattr(object_storage, "configured_object_storage", lambda: storage)
    monkeypatch.setitem(yugioh_pictures._display, "loaded_at", yugioh_pictures.time.monotonic())
    monkeypatch.setitem(yugioh_pictures._display, "keys", {"a": "key-a", "b": "broken", "c": "key-c"})

    async def to_thread(function, *args):
        hops.append(function)
        return function(*args)
    monkeypatch.setattr(yugioh_pictures.asyncio, "to_thread", to_thread)
    rows = [{"system_code": "YUGIOH", "provider": "ygoprodeck", "provider_id": name, "image_url": None}
            for name in ("a", "b", "c", "unknown")]
    rows.append({"system_code": "YUGIOH", "provider": "ygoprodeck", "provider_id": "a", "image_url": "https://x"})
    asyncio.run(yugioh_pictures.attach_pictures(rows))
    assert len(hops) == 1 and storage.signed == ["key-a", "broken", "key-c"]
    assert rows[0]["r2_image_url"].endswith("key-a") and rows[2]["image_source"] == "YGOPRODECK_COPY"
    assert "r2_image_url" not in rows[1] and "image_source" not in rows[1]      # never a half-filled row
    assert "r2_image_url" not in rows[3] and "r2_image_url" not in rows[4]
