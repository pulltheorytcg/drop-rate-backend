"""Marvel/DC crossovers under both publishers (owner decision, 24 Dec 2026).

Real PostgreSQL (SQL, snapshot and file-index routes, paging, set tiles, counts, two owners) runs in
tests/comic_crossover_postgres.py.
"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from app import catalogue_browser as browser, comic_crossover
from app.catalogue_browse_groups import group_for, group_predicate, validate_browse_group

OWNER = UUID("10000000-0000-0000-0000-0000000000aa")


@pytest.fixture(autouse=True)
def off(monkeypatch):
    monkeypatch.delenv(comic_crossover.FLAG, raising=False)


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(comic_crossover.FLAG, "true")


@pytest.mark.parametrize("publisher,names", [
    ("Marvel; DC", {"marvel", "dc"}), ("Marvel/DC", {"marvel", "dc"}), ("Marvel & DC Comics", {"marvel", "dc comics"}),
    ("marvel  AND\tdc", {"marvel", "dc"}), ("DC, Marvel Comics", {"dc", "marvel comics"}),
    (" MARVEL ;  dc comics ", {"marvel", "dc comics"}), ("DC Thomson", {"dc thomson"}), ("Marvelous", {"marvelous"}),
    ("Marvel and", {"marvel and"}), ("Andover; DC", {"andover", "dc"}), ("Marvel; D\u0106", set()), ("", set()),
    (None, set()), (["Marvel", "DC"], set()), ({"name": "DC"}, set()), (7, set()),
])
def test_publisher_text_is_split_into_whole_names(publisher, names):
    assert comic_crossover.publisher_names(publisher) == names


@pytest.mark.parametrize("system,publisher,other", [
    ("MARVEL_COMICS", "Marvel; DC", "DC"), ("MARVEL_COMICS", "Marvel Comics / DC Comics", "DC"),
    ("DC_COMICS", "DC & Marvel", "MARVEL"), ("DC_COMICS", "dc and marvel comics", "MARVEL"),
    ("MARVEL_COMICS", "Marvel", ""), ("DC_COMICS", "DC Comics", ""),
    ("MARVEL_COMICS", "Marvelous; DC Thomson", ""), ("DC_COMICS", "DC Thomson; Marvelous", ""),
    ("MARVEL_COMICS", "Marvel DC", ""), ("MARVEL_COMICS", "Marvel; Image", ""), ("MARVEL_COMICS", None, ""),
    # Never a crossover outside Marvel and DC: a hidden other comic stays hidden, manga is untouched.
    ("OTHER_COMICS", "Marvel; DC", ""), ("COMICS", "Marvel; DC", ""), ("MANGA", "Marvel; DC", ""),
])
def test_only_a_marvel_or_dc_comic_naming_the_other_publisher_is_a_crossover(system, publisher, other):
    assert comic_crossover.also_listed_under(system, {"publisher": publisher}) == other


def test_the_displayed_group_stays_the_real_publisher(on):
    assert group_for("MARVEL_COMICS", {"publisher": "Marvel; DC"}) == "MARVEL"
    assert group_for("DC_COMICS", {"publisher": "DC & Marvel"}) == "DC"


def predicate(group):
    params = []

    def bind(value):
        params.append(value)
        return f"${len(params)}"
    return group_predicate(group, bind), params


def test_switch_off_leaves_every_group_query_and_rule_as_it_was():
    for group in ("MARVEL", "DC", "INDIE", "OTHER", "SHONEN", "PANINI"):
        sql, params = predicate(group)
        assert "crossover_name" not in sql and len(params) == 5
    assert comic_crossover.browse_scope("DC_COMICS", "") == ("DC_COMICS", "")
    assert comic_crossover.allowed_groups("MARVEL_COMICS") == ()
    with pytest.raises(ValueError):
        validate_browse_group("DC", system_code="MARVEL_COMICS")
    for options in ({"system_code": "DC_COMICS"}, {"system_code": "COMICS", "browse_group": "DC"}):
        query, _params = browser.product_query(owner_id=OWNER, **options)
        assert "crossover_name" not in query
    assert browser.sets_query(owner_id=OWNER, system_code="DC_COMICS")[0] == browser.SETS_SQL


def test_switch_on_adds_one_bracketed_branch_for_marvel_and_dc_only(on, monkeypatch):
    for group, system, aliases in (("DC", "MARVEL_COMICS", ["dc", "dc comics"]),
                                   ("MARVEL", "DC_COMICS", ["marvel", "marvel comics"])):
        sql, params = predicate(group)
        assert params[5:] == [system, aliases] and sql.count("crossover_name") == 2
        clause = comic_crossover.group_clause(group, "PUB", lambda value: "$9", "browse_profile")
        assert "regexp_split_to_table" in clause and "=any($9::text[])" in clause
        # Bracketed with the group test, so the row's own catalogue id still binds the branch.
        assert "and ((case browse_profile.system_code" in sql and sql.endswith("::text[]))))\n    )")
        monkeypatch.delenv(comic_crossover.FLAG)
        off_sql, off_params = predicate(group)
        monkeypatch.setenv(comic_crossover.FLAG, "true")
        stripped = sql.replace("and ((case", "and (case", 1)
        stripped = stripped[:stripped.index("\n          or (browse_profile.system_code=$6")] + "\n    )"
        assert stripped == off_sql and params[:5] == off_params
    for group in ("INDIE", "OTHER", "SHONEN", "PANINI"):
        assert "crossover_name" not in predicate(group)[0]


def test_switch_on_accepts_the_other_publisher_group_for_marvel_and_dc_only(on):
    assert validate_browse_group("DC", system_code="MARVEL_COMICS") == "DC"
    assert validate_browse_group("MARVEL", system_code="DC_COMICS") == "MARVEL"
    for group, system in (("MARVEL", "OTHER_COMICS"), ("DC", "OTHER_COMICS"), ("INDIE", "MARVEL_COMICS"),
                          ("MARVEL", "MANGA")):
        with pytest.raises(ValueError):
            validate_browse_group(group, system_code=system)


def test_a_marvel_or_dc_list_becomes_the_grouped_comics_list_but_a_set_tile_keeps_its_system(on):
    assert comic_crossover.browse_scope("DC_COMICS", "") == ("COMICS", "DC")
    assert comic_crossover.browse_scope("DC_COMICS", "DC") == ("COMICS", "DC")
    assert comic_crossover.browse_scope("MARVEL_COMICS", "") == ("COMICS", "MARVEL")
    assert comic_crossover.browse_scope("MARVEL_COMICS", "DC") == ("MARVEL_COMICS", "DC")   # a crossover tile
    assert comic_crossover.browse_scope("DC_COMICS", "", set_id="Batman") == ("DC_COMICS", "")
    for system in ("COMICS", "OTHER_COMICS", "MANGA", "POKEMON_TCG", ""):
        assert comic_crossover.browse_scope(system, "") == (system, "")
    assert browser.product_query(owner_id=OWNER, system_code="DC_COMICS") == browser.product_query(
        owner_id=OWNER, system_code="COMICS", browse_group="DC")
    assert browser.sets_query(owner_id=OWNER, system_code="DC_COMICS") == browser.sets_query(
        owner_id=OWNER, system_code="COMICS", browse_group="DC")


class Stop(Exception):
    pass


def route(monkeypatch, call):
    """Run a catalogue route until it builds its query; report what it built and what it read."""
    seen = {"read": 0}

    class Connection:
        async def fetch(self, *_args):
            return []

        async def fetchval(self, *_args):
            return None

    @asynccontextmanager
    async def connect(*_args, **_options):
        yield Connection()

    async def read(*_args, **_options):
        seen["read"] += 1
        return None

    def build(name):
        def capture(**options):
            seen[name] = options
            raise Stop
        return capture
    monkeypatch.setattr(browser, "user_connection", connect)
    monkeypatch.setattr(browser.catalogue_r2_live, "read", read)
    monkeypatch.setattr(browser.r2_first_service, "enabled", lambda: False)
    monkeypatch.setattr(browser, "product_query", build("product_query"))
    monkeypatch.setattr(browser, "sets_query", build("sets_query"))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="t"))
    with pytest.raises(Stop):
        asyncio.run(call(request, SimpleNamespace(user_id=OWNER), {"owner_id": OWNER}))
    return seen


PRODUCTS = dict(q="", language="", set_id="", provider=None, product_type="", owned="all", category="", sort="",
                keys=None, slab_number="", slab_name="", slab_set="", limit=40, offset=0)


def products(system_code, **options):
    return lambda request, user, access: browser.products(
        request, user, access, **{**PRODUCTS, "system_code": system_code, "browse_group": "", **options})


def sets(system_code, **options):
    return lambda request, user, access: browser.sets(
        request, user, access, system_code=system_code, **{"language": "", "q": "", "limit": 40, "offset": 0,
                                                           "browse_group": "", **options})


def test_routes_off_build_the_dc_list_exactly_as_before(monkeypatch):
    seen = route(monkeypatch, products("DC_COMICS"))
    assert seen["read"] == 1 and seen["product_query"]["system_code"] == "DC_COMICS"
    assert "browse_group" not in seen["product_query"]
    seen = route(monkeypatch, sets("DC_COMICS"))
    assert seen["read"] == 1 and seen["sets_query"]["system_code"] == "DC_COMICS" and not seen["sets_query"]["browse_group"]


def test_routes_on_answer_a_dc_list_from_current_sql_never_the_published_index(on, monkeypatch):
    seen = route(monkeypatch, products("DC_COMICS"))
    assert seen["read"] == 0
    assert (seen["product_query"]["system_code"], seen["product_query"]["browse_group"]) == ("COMICS", "DC")
    seen = route(monkeypatch, sets("MARVEL_COMICS"))
    assert seen["read"] == 0
    assert (seen["sets_query"]["system_code"], seen["sets_query"]["browse_group"]) == ("COMICS", "MARVEL")
    # A crossover set tile opened from the DC list.
    seen = route(monkeypatch, products("MARVEL_COMICS", browse_group="DC", set_id="Deadpool Batman", provider=""))
    assert (seen["product_query"]["system_code"], seen["product_query"]["browse_group"]) == ("MARVEL_COMICS", "DC")
    # The all-comics list is untouched (one row per comic, published index allowed).
    seen = route(monkeypatch, products("COMICS"))
    assert seen["read"] == 1 and "browse_group" not in seen["product_query"]


def test_the_rule_changes_no_data_and_relabels_nothing():
    source = Path(comic_crossover.__file__).read_text(encoding="utf-8").lower()
    for verb in ("insert into", "update tcg", "delete from"):
        assert verb not in source
