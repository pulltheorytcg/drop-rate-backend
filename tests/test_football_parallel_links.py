"""Football parallel / duplicate page linking, line hides, held seasons (20 Dec 2026).

football_parallel_links.py, football_line_hides.py, football_checklist.publish_staged /
records_from_lines / plan_publication / dry_run_report, football_prices.remap_observations.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import copy
import json
from pathlib import Path

import pytest

from app import football_checklist as fc
from app import football_line_hides as hides
from app import football_parallel_links as links
from app import football_prices as fp

ACTOR = "00000000-0000-0000-0000-000000000001"
B = fc.BASE


def card(cid, number, athlete, run=None):
    return {"checklist_id": cid, "card_number": str(number), "athlete": athlete, "team": "Club",
            "variation": None, "print_run": run, "is_autograph": False, "is_memorabilia": False,
            "is_rookie": False, "is_short_print": False, "image_url": None}


def subset(sid, name, cards, *, product="Topps Chrome UEFA Club Competitions", season="2024-25"):
    return {"set_id": sid, "season": season, "release_year": int(season[:4]), "manufacturer": "Topps",
            "line_slug": "topps-chrome-uefa-club-competitions", "product_line": product, "subset": name,
            "parallel": "Base" if name == "Base" else name, "league": None,
            "source_url": f"{B}/set-{sid}/x", "declared_count": len(cards), "cards": cards}


PLAYERS = ["Kylian Mbappe", "Alessandro Bastoni", "Lamine Yamal", "Martin Odegaard", "Pau Cubarsi"]


def base_cards(sid, *, suffix_on=(), unknown_letter=False):
    out = []
    for i, name in enumerate(PLAYERS, start=1):
        if i in suffix_on:
            name += " Future Stars"
        if unknown_letter and name.startswith("Martin"):
            name = "Martin ?degaard"
        out.append(card(sid * 100 + i, i, name))
    return out


def colour_cards(sid, run=None, players=PLAYERS):
    return [card(sid * 100 + i, i, name, run) for i, name in enumerate(players, start=1)]


def line(subsets, parallels=(), *, season="2024-25", slug="topps-chrome-uefa-club-competitions"):
    return {"season": season, "raw_season": season, "line_slug": slug,
            "line_name": f"{season} Topps Chrome UEFA Club Competitions", "manufacturer": "Topps",
            "source_url": f"{B}/sport-soccer/year-{season}/index-{slug}/x",
            "set_ids": [s["set_id"] for s in subsets] + [p["set_id"] for p in parallels],
            "failed_sets": [], "subsets": list(subsets), "parallels": list(parallels)}


def ucc_line():
    """Base with "Future Stars" suffixes and a '?' letter; a colour page with plain names."""
    return line([
        subset(10, "Base", base_cards(10, suffix_on=(3,), unknown_letter=True)),
        subset(11, "Refractor Red", colour_cards(11, 5)),
        subset(12, "Refractor Speckle", colour_cards(12)),
        subset(20, "Autograph", [card(2001, "CA-KM", "Kylian Mbappe"), card(2002, "CA-AB", "Alessandro Bastoni")]),
        subset(21, "Chrome Autographs", [card(2101, "CA-KM", "Kylian Mbappe"), card(2102, "CA-AB", "Alessandro Bastoni")]),
        subset(30, "Hero Variation", colour_cards(30, players=PLAYERS[:2])),
        subset(40, "Rookie Kings", [card(4001, 3, "Lamine Yamal"), card(4002, 41, "Someone Else")]),
    ])


# --------------------------------------------------------------------------- the rule

def test_parallel_page_with_another_spelling_of_the_player_is_attached():
    plan = links.plan_parallel_links(ucc_line())
    red = [p for p in plan["parallels"] if p["set_id"] == 11]
    assert red == [{"set_id": 11, "parent_set_id": 10, "name": "Refractor Red", "print_run": 5,
                    "source_url": f"{B}/set-11/x", "card_count": 5, "numbers": None,
                    "via": links.LINK_VIA, "kind": links.KIND_PARALLEL}]
    assert plan["pages"][11] == plan["pages"][12] == links.KIND_PARALLEL
    # Lamine Yamal Future Stars (base) == Lamine Yamal (parallel); Martin ?degaard == Martin Odegaard
    assert plan["absorbed"][1103] == {"checklist_id": 1003, "set_id": 10, "parallel": "Refractor Red",
                                      "print_run": 5, "kind": links.KIND_PARALLEL, "parallel_renames": {}}
    assert plan["absorbed"][1104]["checklist_id"] == 1004


def test_alias_duplicate_page_is_collapsed_and_resolves_to_the_survivor():
    plan = links.plan_parallel_links(ucc_line())
    assert [(a["set_id"], a["parent_set_id"], a["name"]) for a in plan["aliases"]] == [(21, 20, "Chrome Autographs")]
    assert plan["absorbed"][2101] == {"checklist_id": 2001, "set_id": 20, "parallel": None, "print_run": None,
                                      "kind": links.KIND_ALIAS, "parallel_renames": {}}


def test_genuine_insert_with_overlapping_number_and_player_is_kept():
    plan = links.plan_parallel_links(ucc_line())
    # "Hero Variation" repeats base cards but says no colour: a different card, kept as rows.
    assert 30 not in plan["pages"] and 40 not in plan["pages"]
    assert 30 in plan["unsure"]
    view = links.view_line(ucc_line(), linking=True)
    kept = {s["set_id"]: len(s["cards"]) for s in view["subsets"]}
    assert kept == {10: 5, 20: 2, 30: 2, 40: 2}


def test_autograph_page_is_never_a_colour_parallel_of_its_insert():
    test = line([subset(10, "Base", base_cards(10)),
                 subset(50, "Legends", colour_cards(50)), subset(51, "Legends Autographs Gold", colour_cards(51, 10))])
    assert 51 not in links.plan_parallel_links(test)["pages"]


def test_two_equally_good_parents_stay_unsure():
    test = line([subset(10, "Base", base_cards(10)), subset(60, "Kaboom", colour_cards(60)),
                 subset(61, "Night", colour_cards(61)), subset(62, "Kaboom Night Gold", colour_cards(62, 10))])
    plan = links.plan_parallel_links(test)
    assert 62 not in plan["pages"]


def test_sibling_colour_page_is_not_a_parent():
    test = line([subset(10, "Base", base_cards(10)),
                 subset(70, "Fusion Variation Red Red", colour_cards(70, 5, PLAYERS[:3])),
                 subset(71, "Fusion Variation Yellow Red", colour_cards(71, None, PLAYERS[:3]))])
    plan = links.plan_parallel_links(test)
    assert 71 not in plan["pages"] or plan["absorbed"][7101]["set_id"] != 70


def test_partial_page_links_what_the_parent_has_and_keeps_the_rest_as_rows():
    extra = colour_cards(11, 25) + [card(1199, 99, "Not On Base")]
    plan = links.plan_parallel_links(line([subset(10, "Base", base_cards(10)), subset(11, "Gold", extra)]))
    assert 1199 not in plan["absorbed"] and len(plan["absorbed"]) == 5
    assert plan["rows_after"] == 6
    below = links.plan_parallel_links(line([subset(10, "Base", base_cards(10)),
                                            subset(11, "Gold", colour_cards(11, 25, PLAYERS[:2]) +
                                                   [card(1190 + i, 90 + i, f"P {i}") for i in range(3)])]))
    assert below["absorbed"] == {}  # under three quarters on the parent: not linked at all


def test_colour_page_spanning_base_and_rated_rookies_is_split_by_number():
    rookies = [card(3001, 6, "Rookie One"), card(3002, 7, "Rookie Two")]
    black = colour_cards(11, 1) + [card(1106, 6, "Rookie One", 1), card(1107, 7, "Rookie Two", 1)]
    plan = links.plan_parallel_links(line([subset(10, "Base", base_cards(10)),
                                           subset(30, "Rated Rookies", rookies), subset(11, "Black", black)]))
    entries = [(p["parent_set_id"], p["name"], p["numbers"]) for p in plan["parallels"] if p["set_id"] == 11]
    assert entries == [(10, "Black", None), (30, "Black", None)]
    assert plan["absorbed"][1106]["checklist_id"] == 3001 and plan["rows_after"] == 7


def test_page_with_its_own_parallels_moves_them_and_merges_twins():
    older = [{"set_id": 90, "parent_set_id": 10, "name": "Violet Prism Refractor", "print_run": 299,
              "source_url": f"{B}/set-90/x", "card_count": 5, "numbers": None},
             {"set_id": 91, "parent_set_id": 11, "name": "Prism", "print_run": 299,
              "source_url": f"{B}/set-91/x", "card_count": 5, "numbers": None},
             {"set_id": 92, "parent_set_id": 11, "name": "Lava", "print_run": 299,
              "source_url": f"{B}/set-92/x", "card_count": 5, "numbers": None}]
    staged = line([subset(10, "Base", base_cards(10)), subset(11, "Refractor Violet", colour_cards(11, 299))], older)
    plan = links.plan_parallel_links(staged)
    names = sorted((p["parent_set_id"], p["name"], p.get("via")) for p in plan["parallels"])
    assert names == [(10, "Refractor Violet", links.LINK_VIA), (10, "Refractor Violet Lava", links.LINK_VIA),
                     (10, "Violet Prism Refractor", None)]
    # a listing stored before linking as "Refractor Violet" card + "Prism" maps to the merged twin
    assert plan["absorbed"][1101]["parallel_renames"] == {"Prism": "Violet Prism Refractor",
                                                         "Lava": "Refractor Violet Lava"}


def test_ids_of_surviving_rows_never_change_and_records_are_identical():
    staged = ucc_line()
    before = {r["provider_id"]: r for r in fc.records_from_lines([staged], linking=False)}
    after = {r["provider_id"]: r for r in fc.records_from_lines([staged], linking=True)}
    assert set(after) < set(before)
    assert all(before[key] == row for key, row in after.items())
    gone = set(before) - set(after)
    absorbed = links.absorbed_cards([staged])
    assert {f"sportscardchecklist:{cid}" for cid in absorbed} == gone
    assert all(f"sportscardchecklist:{t['checklist_id']}" in after for t in absorbed.values())


def test_switch_off_is_exactly_today_even_with_recorded_links():
    staged = ucc_line()
    assert links.view_line(staged, linking=False) is staged
    recorded = links.stored_line(staged)
    assert recorded is not staged and all(s in recorded["subsets"] for s in staged["subsets"])  # additive
    assert links.view_line(recorded, linking=False) == staged
    assert fc.records_from_lines([recorded], linking=False) == fc.records_from_lines([staged], linking=False)


def test_stored_line_is_idempotent_and_linking_is_stable_after_storing():
    staged = ucc_line()
    once = links.stored_line(staged)
    assert links.stored_line(once) is once
    assert fc.records_from_lines([once], linking=True) == fc.records_from_lines([staged], linking=True)


def test_parallels_list_offers_linked_entries_only_while_on_and_never_aliases():
    from app import football_checklist_api as fca
    recorded = links.stored_line(ucc_line())
    of = lambda parent: [p for p in recorded["parallels"] if p["parent_set_id"] == parent]  # the SQL filter
    on = fca.parallels_for_card(of(10), "3", linking=True)
    off = fca.parallels_for_card(of(10), "3", linking=False)
    assert {p["name"] for p in on} == {"Refractor Red", "Refractor Speckle"} and off == []
    assert [p["kind"] for p in of(20)] == [links.KIND_ALIAS]
    assert fca.parallels_for_card(of(20), "CA-KM", linking=True) == []


def test_invalid_provider_data_never_breaks_the_plan():
    broken = line([subset(10, "Base", base_cards(10) + [{"checklist_id": "x"}, {"athlete": None}]),
                   {"set_id": "bad"}, subset(11, "Gold", colour_cards(11, 50) + [card(1199, 1, "(do not use)")])])
    plan = links.plan_parallel_links(broken)
    assert plan["pages"] == {11: links.KIND_PARALLEL} and 1199 not in plan["absorbed"]


# --------------------------------------------------------------------------- read-time mapping (prices)

def _obs(cid, item, seller, parallel=None, run=None, line_slug="topps-chrome-uefa-club-competitions"):
    from datetime import datetime, timezone
    return {"provider_card_id": f"sportscardchecklist:{cid}", "checklist_id": cid, "parallel": parallel,
            "print_run": run, "grade_company": None, "grade": None, "item_id": item, "seller_hash": seller * 64,
            "title": "Topps Chrome card", "condition": "Ungraded", "price_gbp_minor": 500,
            "shipping_gbp_minor": 0, "observed_at": datetime(2026, 12, 20, 10, tzinfo=timezone.utc),
            "season": "2024-25", "line_slug": line_slug}


def test_observations_on_absorbed_rows_price_under_the_parent_printing():
    from datetime import datetime, timezone
    absorbed = links.absorbed_cards([ucc_line()])
    rows = [_obs(1103, "a", "1", run=5), _obs(1003, "b", "2", "Refractor Red", 5), _obs(1103, "c", "3", run=5),
            _obs(2101, "d", "4"), _obs(1103, "e", "5", "Wave", 5), _obs(999, "f", "6", line_slug="hidden-line")]
    kept, counts = fp.remap_observations(rows, absorbed=absorbed, hidden={("2024-25", "hidden-line")})
    assert counts == {"ABSORBED_PARALLEL_UNCLEAR": 1, "HIDDEN_LINE": 1, "REMAPPED_ALIAS": 1, "REMAPPED_PARALLEL": 2}
    assert {(r["provider_card_id"], r["parallel"], r["print_run"]) for r in kept} == {
        ("sportscardchecklist:1003", "Refractor Red", 5), ("sportscardchecklist:2001", None, None)}
    assert rows[0]["checklist_id"] == 1103  # stored history is not rewritten
    stored, _ = fp.price_printings(kept, now=datetime(2026, 12, 20, 12, tzinfo=timezone.utc))
    assert [(r["provider_card_id"], r["parallel"], r["print_run"]) for r in stored] == [
        ("sportscardchecklist:1003", "Refractor Red", 5)]


# --------------------------------------------------------------------------- publication

class FakeSnapshot:
    def search(self, limit=1):
        return {"total": 1, "items": [{}]}

    def close(self):
        pass


@pytest.fixture
def publishing(monkeypatch):
    from app import r2_first_catalogue as codec, r2_first_import
    monkeypatch.setenv(fc.LOAD_FLAG, "true")
    for flag in (fc.PARALLEL_LINKING_FLAG, fc.HELD_REENTRY_FLAG, hides.FLAG):
        monkeypatch.delenv(flag, raising=False)
    calls = {"prepared": [], "published": 0, "fail_upload": False}

    class Conn:
        async def fetchval(self, sql, *args):
            return 0

    @asynccontextmanager
    async def admin(*_a, **_k):
        yield Conn()

    def prepare(records, **kwargs):
        calls["prepared"].append((list(records), kwargs["source_revision"]))
        return object()

    async def upload(bundle, store):
        if calls["fail_upload"]:
            raise RuntimeError("R2 down")
        return {}

    async def load(manifest, store):
        return FakeSnapshot()

    async def publish_verified(pool, actor, snapshot, *, expected_generation=0):
        calls["published"] += 1
        return {"status": "PUBLISHED", "generation": expected_generation + 1}
    monkeypatch.setattr(fc, "_admin_connection", admin)
    monkeypatch.setattr(codec, "prepare_catalogue", prepare)
    monkeypatch.setattr(codec, "upload_and_verify", upload)
    monkeypatch.setattr(codec, "load_catalogue", load)
    monkeypatch.setattr(r2_first_import, "publish_verified", publish_verified)
    return calls


class Store(fc.MemoryStageStore):
    def __init__(self, lines_by_season, status=None, hides_active=None):
        super().__init__()
        self.puts = 0
        self.hides = dict(hides_active or {})
        for season, lines in lines_by_season.items():
            for item in lines:
                self.lines[(season, item["line_slug"])] = {"line": item, "content_sha256": "x" * 64,
                                                            "attempts": 0, "parser_revision": fc.PARSER_REVISION,
                                                            "fetched_at": None}
            self.seasons[season] = {"season": season, "raw_season": season,
                                    "line_slugs": sorted(i["line_slug"] for i in lines),
                                    "status": (status or {}).get(season, "PUBLISHED"), "checked_at": None,
                                    "published_revision": None, "note": None}

    async def put_line(self, line_stage, **kwargs):
        self.puts += 1
        return await super().put_line(line_stage, **kwargs)


def publish(store):
    return asyncio.run(fc.publish_staged(None, ACTOR, store=store, object_store=object()))


def test_switch_off_publication_is_unchanged(publishing):
    store = Store({"2024-25": [ucc_line()]})
    result = publish(store)
    records, revision = publishing["prepared"][0]
    assert records == fc.records_from_lines([ucc_line()], linking=False) and len(records) == 23
    assert revision.startswith(fc.PARSER_REVISION + ";seasons=2024-25;sha256:")
    assert store.puts == 0 and "parallel_linking" not in result


def test_switch_on_publishes_fewer_rows_then_records_links_once(publishing, monkeypatch):
    monkeypatch.setenv(fc.PARALLEL_LINKING_FLAG, "true")
    store = Store({"2024-25": [ucc_line()]})
    result = publish(store)
    records, revision = publishing["prepared"][0]
    assert len(records) == 11 and fc.LINKS_MARKER in revision
    assert result["lines_links_recorded"] == 1 and store.puts == 1
    staged = store.lines[("2024-25", "topps-chrome-uefa-club-competitions")]["line"]
    assert len(staged["subsets"]) == 7  # nothing removed from staging
    publish(store)  # idempotent: same rows, nothing re-recorded
    assert len(publishing["prepared"][1][0]) == 11 and store.puts == 1


def test_failed_upload_leaves_the_live_generation_and_staging_untouched(publishing, monkeypatch):
    monkeypatch.setenv(fc.PARALLEL_LINKING_FLAG, "true")
    publishing["fail_upload"] = True
    store = Store({"2024-25": [ucc_line()]})
    with pytest.raises(RuntimeError):
        publish(store)
    assert publishing["published"] == 0 and store.puts == 0
    assert store.seasons["2024-25"]["published_revision"] is None


def test_held_seasons_do_not_re_enter_unless_allowed(publishing, monkeypatch):
    older = copy.deepcopy(ucc_line())
    older["season"] = "2021-22"
    store = Store({"2024-25": [ucc_line()], "2021-22": [older]}, status={"2021-22": "OVER_BUDGET"})
    publish(store)
    assert publishing["prepared"][-1][1].split(";seasons=")[1].startswith("2024-25;")
    assert store.seasons["2021-22"]["status"] == "OVER_BUDGET"
    monkeypatch.setenv(fc.HELD_REENTRY_FLAG, "true")
    publish(store)
    assert ";seasons=2024-25,2021-22;" in publishing["prepared"][-1][1]


def test_hidden_lines_are_left_out_and_restore_brings_them_back(publishing, monkeypatch):
    mls = line([subset(80, "Base", colour_cards(80), product="Topps Chrome MLS")], slug="topps-chrome-mls")
    store = Store({"2024-25": [ucc_line(), mls]},
                  hides_active={("2024-25", "topps-chrome-mls"): {"category": "MLS", "rows_at_hide": 5}})
    publish(store)
    assert len(publishing["prepared"][-1][0]) == 28  # switch off: hides not read
    monkeypatch.setenv(hides.FLAG, "true")
    result = publish(store)
    assert len(publishing["prepared"][-1][0]) == 23 and result["lines_hidden"] == 1
    assert fc.HIDES_MARKER in publishing["prepared"][-1][1]
    store.hides.clear()  # restore
    publish(store)
    assert len(publishing["prepared"][-1][0]) == 28


def test_hides_switch_on_but_unreadable_publishes_nothing(publishing, monkeypatch):
    monkeypatch.setenv(hides.FLAG, "true")

    class NoHides(Store):
        async def hidden_lines(self):
            raise hides.MigrationMissing("missing")
    with pytest.raises(hides.MigrationMissing):
        publish(NoHides({"2024-25": [ucc_line()]}))
    assert publishing["published"] == 0


def test_a_change_of_switches_makes_the_job_republish(monkeypatch):
    store = Store({"2024-25": [ucc_line()]})
    store.seasons["2024-25"]["published_revision"] = fc.PARSER_REVISION + ";seasons=2024-25;sha256:" + "0" * 64
    assert asyncio.run(fc._modes_changed(store, store.seasons)) is False
    monkeypatch.setenv(fc.PARALLEL_LINKING_FLAG, "true")
    assert asyncio.run(fc._modes_changed(store, store.seasons)) is True


class ReadOnly(Store):
    async def put_line(self, *a, **k):
        raise AssertionError("dry run wrote")

    async def mark_season(self, *a, **k):
        raise AssertionError("dry run wrote")

    async def put_season(self, *a, **k):
        raise AssertionError("dry run wrote")


def test_dry_run_reports_per_line_and_writes_nothing():
    older = copy.deepcopy(ucc_line())
    older["season"] = "2021-22"
    store = ReadOnly({"2024-25": [ucc_line()], "2021-22": [older]}, status={"2021-22": "OVER_BUDGET"})
    report = asyncio.run(fc.dry_run_report(store, other_bytes=0))
    assert report["writes"] == "NONE"
    assert report["published_seasons_totals"]["rows_before"] == 23
    assert report["published_seasons_totals"]["rows_after"] == 11
    assert report["today"]["seasons"] == ["2024-25"] and report["after"]["seasons"] == ["2024-25"]
    assert report["would_reenter_if_allowed"] == [{"season": "2021-22", "rows": 11}]
    first = [i for i in report["lines"] if i["season"] == "2024-25"][0]
    assert (first["parallel_pages_attached"], first["duplicate_pages_collapsed"]) == (2, 1)


# --------------------------------------------------------------------------- hides

def hide_line(season, slug, name, rows=3):
    return {"season": season, "line_slug": slug,
            "subsets": [{"product_line": name, "cards": [card(i, i, "P") for i in range(1, rows + 1)]}]}


@pytest.mark.parametrize("name,slug,category", [
    ("Topps Chrome MLS", "topps-chrome-mls", "MLS"),
    ("Topps Chrome Major League Soccer", "topps-chrome-major-league-soccer", "MLS"),
    ("Topps MLS 30th Anniversary Collection", "topps-mls-30th-anniversary-collection", "MLS"),
    ("Panini Absolute K League", "panini-absolute-k-league", "K_LEAGUE"),
    ("Panini Prizm K League", "panini-prizm-k-league", "K_LEAGUE"),
    ("Donruss NWSL", "donruss-nwsl", "NWSL"),
    ("Panini CONMEBOL Copa America", "panini-conmebol-copa-america", "COPA_AMERICA"),
    ("Panini Prizm Copa America", "panini-prizm-copa-america", "COPA_AMERICA"),
    ("Panini Instant", "panini-instant", "PANINI_INSTANT"),
])
def test_hide_categories(name, slug, category):
    assert hides.category_for(name, slug) == (category, None)


@pytest.mark.parametrize("name", [
    "Topps Chrome UEFA Womens Champions League", "Donruss FIFA Womens World Cup", "Topps Barcelona Team Set",
    "Panini Premier League Stickers", "Topps Match Attax UEFA Club Competitions", "Panini Adrenalyn XL FIFA 365",
    "Topps Premier League", "Panini Prizm FIFA Club World Cup"])
def test_not_approved_lines_are_never_hidden(name):
    assert hides.category_for(name) == (None, None)


def test_ambiguous_lines_are_listed_apart_and_never_included():
    assert hides.category_for("Panini Instant FIFA World Cup")[0] is None
    assert hides.category_for("Topps Lineage Argentina")[1]
    plan = hides.dry_run([hide_line("2022", "panini-instant-fifa-world-cup", "Panini Instant FIFA World Cup"),
                          hide_line("2024", "panini-instant", "Panini Instant", 36),
                          hide_line("2021", "topps-mls", "Topps MLS", 391)],
                         {"2024": {"status": "PUBLISHED"}, "2022": {"status": "OVER_BUDGET"},
                          "2021": {"status": "OVER_BUDGET"}})
    assert [(i["line_slug"], i["rows"]) for i in plan["included"]] == [("panini-instant", 36)]
    assert [i["line_slug"] for i in plan["ambiguous"]] == ["panini-instant-fifa-world-cup"]
    assert [i["line_slug"] for i in plan["held_season_matches"]] == ["topps-mls"]
    assert plan["by_category"]["PANINI_INSTANT"] == {"lines": 1, "rows": 36} and plan["rows"] == 36


class HideConn:
    def __init__(self, holdings=0):
        self.active, self.writes, self.holdings = [], [], holdings

    async def fetchval(self, sql, *args):
        if sql == hides.READY_SQL:
            return True
        if sql == hides.ACTIVE_SQL:
            return json.dumps(self.active)
        if sql == hides.HELD_SQL:
            return json.dumps([{**k, "holdings": self.holdings if k["line_slug"] == "topps-chrome-mls" else 0}
                               for k in json.loads(args[0])])
        if sql == hides.PUT_SQL:
            self.writes.append(args)
            self.active.append({"season": args[0], "line_slug": args[1], "category": args[2], "rows_at_hide": args[4]})
            return "HIDDEN"
        raise AssertionError(sql)


def _plan():
    return hides.dry_run([hide_line("2024", "topps-chrome-mls", "Topps Chrome MLS", 537),
                          hide_line("2024", "panini-k-league", "Panini K League", 565)],
                         {"2024": {"status": "PUBLISHED"}})


def test_apply_needs_the_confirm_word_and_is_idempotent():
    conn = HideConn()
    with pytest.raises(PermissionError):
        asyncio.run(hides.apply(conn, _plan(), confirm="yes"))
    first = asyncio.run(hides.apply(conn, _plan(), confirm=hides.CONFIRM_WORD))
    second = asyncio.run(hides.apply(conn, _plan(), confirm=hides.CONFIRM_WORD))
    assert len(first["written"]) == 2 and second["written"] == [] and len(second["unchanged"]) == 2
    assert len(conn.writes) == 2


def test_a_line_a_seller_holds_is_refused():
    conn = HideConn(holdings=1)
    result = asyncio.run(hides.apply(conn, _plan(), confirm=hides.CONFIRM_WORD))
    assert [i["line_slug"] for i in result["refused_held"]] == ["topps-chrome-mls"]
    assert [w[1] for w in conn.writes] == ["panini-k-league"]


def test_coverage_counts_hidden_lines_apart():
    from app.catalogue_coverage_context import catalogue_context, football_hidden_summary
    summary = football_hidden_summary([{"category": "MLS", "rows_at_hide": 537},
                                       {"category": "MLS", "rows_at_hide": 818},
                                       {"category": "NWSL", "rows_at_hide": 50}])
    assert summary == {"lines": 3, "rows": 1405, "basis": "HIDDEN_NON_UK_PRODUCT_OUT_OF_SCOPE",
                       "by_category": {"MLS": {"lines": 2, "rows": 1355}, "NWSL": {"lines": 1, "rows": 50}}}
    publication = {"active": True, "provider": "sportscardchecklist", "system_code": "SPORTS_CARDS",
                   "language": "English", "record_count": 100, "generation": 3, "manifest_sha256": "a" * 64}
    context = catalogue_context([], [publication], r2_enabled=True, football_hidden=summary)
    row = context["published_sources"][0]
    assert row["out_of_scope_hidden"] == summary and row["without_value"] == 100


def test_migration_seeds_nothing_and_forces_rls():
    sql = (Path(__file__).resolve().parents[1] / "database" / "migrations"
           / "20261220130000_football_line_hides.sql").read_text()
    assert "force row level security" in sql and "Rollback" in sql
    assert "insert into tcg_private.football_line_hides" in sql  # only inside the put function
    body = sql.split("create or replace function tcg_private.football_line_hide_put", 1)[0]
    assert "insert into" not in body and "delete" not in sql.lower().replace("never deleted", "").replace(
        "nothing is deleted", "")


def test_finish_vocabulary_keeps_the_older_rule_words():
    for word in ("red", "refractor", "prizms", "lazer", "plates", "tie-dye", "parallel"):
        assert fc._FINISH.search(word) and links._FINISH.search(word)


def test_recording_links_failing_after_publish_keeps_the_new_generation_and_says_so(publishing, monkeypatch):
    monkeypatch.setenv(fc.PARALLEL_LINKING_FLAG, "true")

    class Failing(Store):
        async def put_line(self, *a, **k):
            raise RuntimeError("database busy")
    result = publish(Failing({"2024-25": [ucc_line()]}))
    assert result["status"] == "PUBLISHED" and publishing["published"] == 1
    assert result["lines_links_recorded"] == 0 and "database busy" in result["links_record_error"]


# --------------------------------------------------------------------------- job-side dry run and hides (lead has no login)

def _mls():
    return line([subset(80, "Base", colour_cards(80), product="Topps Chrome MLS")], slug="topps-chrome-mls")


def test_dry_run_log_is_off_by_default_and_writes_nothing_when_on(monkeypatch, caplog):
    import logging
    monkeypatch.delenv(fc.DRY_RUN_LOG_FLAG, raising=False)
    store = ReadOnly({"2024-25": [ucc_line(), _mls()]})
    assert asyncio.run(fc.log_dry_run_job(None, ACTOR, store)) == {"status": "DISABLED"}
    monkeypatch.setenv(fc.DRY_RUN_LOG_FLAG, "true")
    fc._DRY_RUN_SEEN["digest"] = None
    with caplog.at_level(logging.WARNING, logger=fc.log.name):
        result = asyncio.run(fc.log_dry_run_job(None, ACTOR, store))
    assert result["status"] == "LOGGED" and result["lines_changed"] == 1
    lines = [r.getMessage() for r in caplog.records]
    totals = [m for m in lines if m.startswith("FOOTBALL_CHECKLIST_DRY_RUN_TOTALS ")]
    assert len(totals) == 1
    data = json.loads(totals[0].split(" ", 1)[1])
    assert (data["rows_before"], data["rows_after"], data["pages_linked"], data["duplicate_pages"]) == (28, 16, 2, 1)
    assert data["hides_planned"]["by_category"]["MLS"] == "1/5"
    assert [m for m in lines if m.startswith("FOOTBALL_CHECKLIST_DRY_RUN_LINE ")][0].startswith(
        "FOOTBALL_CHECKLIST_DRY_RUN_LINE season=2024-25 slug=topps-chrome-uefa-club-competitions")
    links_logged = [m for m in lines if m.startswith("FOOTBALL_CHECKLIST_DRY_RUN_LINK ")]
    assert len(links_logged) == 3 and any('page="Refractor Red" -> parent="Base"' in m for m in links_logged)
    assert all(len(m) <= fc.LOG_LINE_LIMIT for m in lines)
    # unchanged staged data: not logged again in this process
    assert asyncio.run(fc.log_dry_run_job(None, ACTOR, store)) == {"status": "UNCHANGED"}


def test_dry_run_log_failure_is_logged_and_changes_nothing(monkeypatch, caplog):
    import logging
    monkeypatch.setenv(fc.DRY_RUN_LOG_FLAG, "true")

    class Broken(ReadOnly):
        async def staged_lines(self, seasons):
            raise RuntimeError("database gone")
    with caplog.at_level(logging.ERROR, logger=fc.log.name):
        result = asyncio.run(fc.log_dry_run_job(None, ACTOR, Broken({"2024-25": [ucc_line()]}), force=True))
    assert result == {"status": "FAILED", "error_class": "RuntimeError"}
    assert any(r.getMessage() == "FOOTBALL_CHECKLIST_DRY_RUN_FAILED type=RuntimeError" for r in caplog.records)


class JobHideConn(HideConn):
    def __init__(self, *, ready=True, admin=True, **kw):
        super().__init__(**kw)
        self.ready, self.admin = ready, admin

    async def fetchval(self, sql, *args):
        if sql == hides.READY_SQL:
            return self.ready
        if sql == hides.PUT_SQL and not self.admin:
            error = RuntimeError("Platform admin required")
            error.sqlstate = "42501"
            raise error
        return await super().fetchval(sql, *args)

    def transaction(self):
        @asynccontextmanager
        async def tx():
            yield
        return tx()


def _job_hides(monkeypatch, conn):
    @asynccontextmanager
    async def admin(*_a, **_k):
        yield conn
    monkeypatch.setattr(fc, "_admin_connection", admin)
    older = copy.deepcopy(_mls())
    older["season"] = "2021"
    return Store({"2024-25": [ucc_line(), _mls()], "2021": [older]}, status={"2021": "OVER_BUDGET"})


def test_job_records_only_the_approved_published_lines_idempotently(monkeypatch, caplog):
    import logging
    monkeypatch.delenv(fc.HIDES_APPLY_FLAG, raising=False)
    conn = JobHideConn()
    store = _job_hides(monkeypatch, conn)
    assert asyncio.run(fc.apply_line_hides_job(None, ACTOR, store)) == {"status": "DISABLED"}
    monkeypatch.setenv(fc.HIDES_APPLY_FLAG, "true")
    with caplog.at_level(logging.WARNING, logger=fc.log.name):
        first = asyncio.run(fc.apply_line_hides_job(None, ACTOR, store))
        second = asyncio.run(fc.apply_line_hides_job(None, ACTOR, store))
    assert first == {"status": "APPLIED", "written": 1, "already": 0, "refused": 0}
    assert second == {"status": "APPLIED", "written": 0, "already": 1, "refused": 0}
    assert [(w[0], w[1], w[2]) for w in conn.writes] == [("2024-25", "topps-chrome-mls", "MLS")]  # never 2021
    assert "FOOTBALL_LINE_HIDES_APPLIED lines=1 rows=5 already=0 refused=0" in [r.getMessage() for r in caplog.records]


def test_job_hides_fail_closed_without_migration_or_admin_right(monkeypatch, caplog):
    import logging
    monkeypatch.setenv(fc.HIDES_APPLY_FLAG, "true")
    assert asyncio.run(fc.apply_line_hides_job(None, ACTOR, _job_hides(monkeypatch, JobHideConn(ready=False)))) == {
        "status": "MIGRATION_MISSING"}
    conn = JobHideConn(admin=False)
    with caplog.at_level(logging.ERROR, logger=fc.log.name):
        result = asyncio.run(fc.apply_line_hides_job(None, ACTOR, _job_hides(monkeypatch, conn)))
    assert result == {"status": "FAILED", "reason": "NOT_PLATFORM_ADMIN"} and conn.writes == []
    assert any("FOOTBALL_LINE_HIDES_APPLY_FAILED reason=NOT_PLATFORM_ADMIN" in r.getMessage() for r in caplog.records)


def test_republish_happens_when_only_the_hide_rows_change(monkeypatch):
    monkeypatch.setenv(hides.FLAG, "true")
    store = Store({"2024-25": [ucc_line(), _mls()]})
    marker = fc.publication_modes(linking=False, hidden=[])
    store.seasons["2024-25"]["published_revision"] = f"{fc.PARSER_REVISION}{marker};seasons=2024-25;sha256:" + "0" * 64
    assert asyncio.run(fc._modes_changed(store, store.seasons)) is False
    store.hides[("2024-25", "topps-chrome-mls")] = {"category": "MLS", "rows_at_hide": 5}  # a hide row is added
    assert asyncio.run(fc._modes_changed(store, store.seasons)) is True
    marker = fc.publication_modes(linking=False, hidden=list(store.hides))
    store.seasons["2024-25"]["published_revision"] = f"{fc.PARSER_REVISION}{marker};seasons=2024-25;sha256:" + "0" * 64
    assert asyncio.run(fc._modes_changed(store, store.seasons)) is False
    store.hides.clear()  # restored
    assert asyncio.run(fc._modes_changed(store, store.seasons)) is True


def test_publish_outcome_is_one_warning_line(publishing, monkeypatch, caplog):
    import logging
    monkeypatch.setenv(fc.PARALLEL_LINKING_FLAG, "true")
    with caplog.at_level(logging.WARNING, logger=fc.log.name):
        publish(Store({"2024-25": [ucc_line()]}))
    lines = [r for r in caplog.records if r.getMessage().startswith("FOOTBALL_CHECKLIST_PUBLISHED ")]
    assert len(lines) == 1 and lines[0].levelno == logging.WARNING
    data = json.loads(lines[0].getMessage().split(" ", 1)[1])
    assert (data["generation"], data["record_count"], data["lines_links_recorded"], data["lines_hidden"]) == (1, 11, 1, 0)


def test_job_side_lines_are_warnings(monkeypatch, caplog):
    import logging
    monkeypatch.setenv(fc.DRY_RUN_LOG_FLAG, "true")
    monkeypatch.setenv(fc.HIDES_APPLY_FLAG, "true")
    conn = JobHideConn()
    store = _job_hides(monkeypatch, conn)
    with caplog.at_level(logging.DEBUG, logger=fc.log.name):
        asyncio.run(fc.log_dry_run_job(None, ACTOR, store, force=True))
        asyncio.run(fc.apply_line_hides_job(None, ACTOR, store))
    ours = [r for r in caplog.records if r.getMessage().startswith(("FOOTBALL_CHECKLIST_DRY_RUN", "FOOTBALL_LINE_HIDES"))]
    assert ours and all(r.levelno >= logging.WARNING for r in ours)
