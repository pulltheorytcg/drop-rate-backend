"""Held stock with no library link linked to its one exact printing (15 Dec 2026)."""
from __future__ import annotations

import asyncio
import json
from datetime import date
from uuid import uuid4

import asyncpg
import pytest

from app import unlinked_stock_links as u

OP07 = "BOOSTER PACK -500 YEARS IN THE FUTURE- [OP-07]"
OP07_JP = "ブースターパック 500年後の未来【OP-07】"
PRB02 = "PREMIUM BOOSTER -ONE PIECE CARD THE BEST vol.2- [PRB-02]"


def ref(provider_id, language="English", *, set_name=OP07, set_id="569107", name="Portgas.D.Ace",
        number="OP07-119", system="ONE_PIECE_CARD_GAME", provider="Punk Records", image="https://x.test/a.png",
        has_price=True):
    return {"provider": provider, "system_code": system, "language": language, "provider_id": provider_id,
            "set_id": set_id, "set_name": set_name, "name": name if language == "English" else "ポートガス・D・エース",
            "card_number": number, "rarity": "SecretRare", "image_url": image, "source_url": "https://x.test/c",
            "has_price": has_price}


def product(name="Portgas.D.Ace (119) (Parallel)", *, language="English", set_name="500 Years in the Future",
            number="OP07-119", game="One Piece", variant="Foil", profile="ONE_PIECE_CARD_GAME", blocked=False):
    return {"id": str(uuid4()), "product_type": "CARD", "game": game, "name": name, "set_name": set_name,
            "card_number": number, "variant": variant, "rarity": "SEC", "language": language,
            "profile_system_code": profile, "blocked": blocked}


def sets_of(refs):
    return list({(r["provider"], r["system_code"], r["language"], r["set_id"]): {
        "provider": r["provider"], "system_code": r["system_code"], "language": r["language"],
        "set_id": r["set_id"], "name": r["set_name"]} for r in refs}.values())


OP07_119 = [ref("OP07-119"), ref("OP07-119_p1"), ref("OP07-119_r1", set_name=PRB02, set_id="569302"),
            ref("OP07-119", "Japanese", set_name=OP07_JP, set_id="550107"),
            ref("OP07-119_p1", "Japanese", set_name=OP07_JP, set_id="550107")]


def run(products, refs, linked=None):
    return u.plan(products, {p["id"]: refs for p in products}, sets_of(refs), linked or {})


# --- happy path and the printing rules (CLAUDE.md section 9) -------------------------------------

def test_a_unique_parallel_links_to_its_own_parallel_printing():
    [entry] = run([product()], OP07_119)
    assert entry["status"] == "WOULD_LINK"
    assert entry["target"]["provider_id"] == "OP07-119_p1" and entry["target"]["language"] == "English"
    assert entry["confidence"] == 1 and entry["inferred_language"] is None


def test_a_parallel_never_links_to_the_base_printing():
    refs = [r for r in OP07_119 if r["provider_id"] != "OP07-119_p1"]  # library has no parallel
    [entry] = run([product()], refs)
    assert entry["status"] == "NO_REFERENCE" and entry["reason"] == "LIBRARY_LACKS_THIS_PRINTING"
    assert entry["target"] is None


def test_a_base_row_never_links_to_a_parallel_or_reprint():
    [entry] = run([product("Portgas.D.Ace")], OP07_119)
    assert entry["target"]["provider_id"] == "OP07-119"
    [entry] = run([product("Portgas.D.Ace")], [r for r in OP07_119 if r["provider_id"] != "OP07-119"])
    # The card's own release holds only the parallel: an unmarked row is the base, so it is not linked
    assert entry["status"] == "NO_REFERENCE" and entry["target"] is None


def test_an_unmarked_promo_set_row_takes_the_only_printing_of_its_number_in_that_set():
    refs = [ref("OP12-106", "Japanese", set_name="ブースターパック 師弟の絆【OP-12】", set_id="550112",
                number="OP12-106", name="Trafalgar Law"),
            ref("OP12-106_p2", "Japanese", set_name="プロモーションカード", set_id="550901", number="OP12-106"),
            ref("OP12-106", "English", set_name="BOOSTER PACK -LEGACY OF THE MASTER- [OP-12]", set_id="569112",
                number="OP12-106", name="Trafalgar Law")]
    [entry] = run([product("Trafalgar Law", language="Japanese", set_name="One Piece Promotion Cards (JP)",
                           number="OP12-106")], refs)
    assert entry["status"] == "WOULD_LINK" and entry["rule"] == "ONLY_PRINTING_IN_SET"
    assert entry["target"]["provider_id"] == "OP12-106_p2" and entry["confidence"] == 0.95
    refs.append(ref("OP12-106_p3", "Japanese", set_name="プロモーションカード", set_id="550901", number="OP12-106"))
    assert run([product("Trafalgar Law", language="Japanese", set_name="One Piece Promotion Cards (JP)",
                        number="OP12-106")], refs)[0]["status"] == "NOT_LINKED"


def test_a_reprint_links_to_the_reprint_in_its_premium_set_not_the_original():
    [entry] = run([product("Portgas.D.Ace - OP07-119 (Reprint)", set_name="Premium Booster -The Best- Vol. 2")],
                  OP07_119)
    assert entry["status"] == "WOULD_LINK" and entry["target"]["provider_id"] == "OP07-119_r1"


def test_two_candidates_do_not_link():
    refs = OP07_119 + [ref("OP07-119_p2")]
    [entry] = run([product()], refs)
    assert entry["status"] == "NOT_LINKED" and entry["reason"] == "AMBIGUOUS_SEVERAL_PRINTINGS"
    assert {c["provider_id"] for c in entry["candidates"]} == {"OP07-119_p1", "OP07-119_p2"}
    assert entry["target"] is None


def test_an_unrecognised_marker_is_reported_never_guessed():
    [entry] = run([product("Portgas.D.Ace (Event Pack Vol. 9)", set_name="One Piece Promotion Cards")], OP07_119)
    assert entry["status"] == "NOT_LINKED" and entry["reason"] == "VARIANT_NOT_RECOGNISED"
    assert entry["markers"] == ["Event Pack Vol. 9"]


def test_event_and_pre_release_sets_are_never_linked_to_the_booster_printing():
    refs = [ref("428018:BT18-043.png", system="DRAGON_BALL_SUPER_MASTERS", number="BT18-043",
                set_name="Z01 Booster -DAWN OF THE Z-LEGENDS-", set_id="428018", name="Mijorin, North Galaxy Warrior",
                provider="Bandai Official")]
    [entry] = run([product("Mijorin, North Galaxy Warrior", set_name="Dawn of the Z-Legends Pre-Release Cards",
                           number="BT18-043", game="Dragon Ball Super", profile="DRAGON_BALL_SUPER_MASTERS",
                           variant="Normal")], refs)
    assert entry["status"] == "NO_REFERENCE" and entry["reason"] == "EVENT_OR_PRE_RELEASE_PRINTING_NOT_IN_LIBRARY"


def test_an_english_row_must_carry_the_printings_own_name():
    [entry] = run([product("Sabo (119) (Parallel)")], OP07_119)
    assert entry["status"] == "NO_REFERENCE" and entry["target"] is None


# --- Korean, languages -----------------------------------------------------------------------------

def test_korean_is_never_linked_so_never_priced_even_with_a_matching_printing():
    refs = [ref("M4-002", "Japanese", system="POKEMON_TCG", provider="TCGdex", number="002/083", set_id="M4",
                set_name="ニンジャスピナー")]
    [entry] = run([product("Kakuna", language="Korean", game="Pokemon", set_name="Ninja Spinner",
                           number="002/083", variant="Normal", profile="POKEMON_TCG")], refs)
    assert entry["status"] == "NO_REFERENCE" and entry["reason"] == "KOREAN_COLLECTION_ONLY_NEVER_PRICED"
    assert entry["target"] is None and entry["candidates"] == []


def pokemon_refs():
    return [ref("M2a-223", "Japanese", system="POKEMON_TCG", provider="TCGdex", number="223/193", set_id="M2a",
                set_name="MEGAドリームex"),
            ref("sv02-223", "English", system="POKEMON_TCG", provider="TCGdex", number="223/193", set_id="sv02",
                set_name="Paldea Evolved", name="Grafaiai")]


def test_an_empty_language_is_inferred_only_when_the_set_exists_in_one_language():
    [entry] = run([product("Mega Charizard X ex", language=None, game="Pokemon", set_name="MEGA Dream ex",
                           number="223/193", variant="Holofoil", profile="POKEMON_TCG")], pokemon_refs())
    assert entry["status"] == "WOULD_LINK" and entry["inferred_language"] == "Japanese"
    assert entry["target"]["provider_id"] == "M2a-223" and entry["confidence"] == 0.95


def test_an_empty_language_is_not_inferred_when_the_set_exists_in_two_languages():
    [entry] = run([product(language=None)], OP07_119)
    assert entry["status"] == "NOT_LINKED" and entry["reason"] == "LANGUAGE_UNKNOWN_NO_HELD_COPIES"
    assert entry["matches_by_language"] == {"English": 1, "Japanese": 1}
    assert entry["target"] is None


def test_a_given_language_is_never_swapped_for_another():
    refs = [r for r in OP07_119 if r["language"] == "Japanese"]
    [entry] = run([product(language="English")], refs)
    assert entry["status"] == "NO_REFERENCE" and entry["target"] is None


# --- cross-row rules --------------------------------------------------------------------------------

def test_a_printing_another_row_holds_is_not_linked_again():
    [entry] = run([product()], OP07_119, {("Punk Records", "OP07-119_p1", "English"): {("other-row", "")}})
    assert entry["status"] == "BLOCKED" and entry["reason"] == "PRINTING_LINKED_TO_ANOTHER_ROW"


def test_two_rows_for_one_printing_link_neither_unless_pokemon_finish_twins():
    a, b = product(), product()
    assert {e["status"] for e in run([a, b], OP07_119)} == {"BLOCKED"}
    refs = [ref("me02-014", system="POKEMON_TCG", provider="TCGdex", number="014/094", set_id="me02",
                set_name="Phantasmal Flames", name="Moltres")]
    holo = product("Moltres", game="Pokemon", set_name="Phantasmal Flames", number="014/094", variant="Holofoil",
                   profile="POKEMON_TCG", language=None)
    reverse = {**holo, "id": str(uuid4()), "variant": "Reverse Holofoil"}
    entries = run([holo, reverse], refs)
    assert [e["status"] for e in entries] == ["WOULD_LINK", "WOULD_LINK"]
    assert {e["target"]["variant_key"] for e in entries} == {"Holofoil", "Reverse Holofoil"}


def test_blocked_rows_and_missing_profiles_are_not_linked():
    [entry] = run([product(blocked=True)], OP07_119)
    assert entry["status"] == "BLOCKED"
    [entry] = run([product(profile=None)], OP07_119)
    assert entry["status"] == "BLOCKED" and entry["reason"] == "NO_CATALOGUE_PROFILE"


def test_price_and_picture_are_reported_never_used_to_choose():
    priced = [dict(r, has_price=r["provider_id"] == "OP07-119_p1", image_url=None) for r in OP07_119]
    assert run([product()], priced)[0]["target"]["provider_id"] == "OP07-119_p1"
    unpriced = [dict(r, has_price=False) for r in OP07_119] + [ref("OP07-119_p2", has_price=True)]
    assert run([product()], unpriced)[0]["status"] == "NOT_LINKED"


def test_name_reading():
    assert u.read_name("Monkey.D.Luffy (111) (Parallel)", "OP10-111") == ("Monkey.D.Luffy", "PARALLEL", [])
    assert u.read_name("Vegeta (Mini) : DA - FP-047 (Tournament Pack 07)", "FP-047") == (
        "Vegeta (Mini) : DA", "OTHER", ["Tournament Pack 07"])
    assert u.read_name("Sabo - OP09-027 (3rd Anniversary Tournament 3 Brothers Pack", "OP09-027")[1] == "OTHER"
    assert u.read_name("Nefeltari Vivi - 001 (Alternate Art)", "EB03-001") == ("Nefeltari Vivi", "PARALLEL", [])
    assert u.read_name("Cavendish - EB01-012 (Reprint)", "EB01-012") == ("Cavendish", "REPRINT", [])
    assert u.set_codes("BOOSTER PACK -ADVENTURE ON KAMI’S ISLAND- [OP15-EB04]") == {"OP15", "EB04"}
    assert u.set_codes("Release Event Pack [FB01 - FB05]") == set()


# --- apply: flag, idempotency, savepoints, refusals ---------------------------------------------------

class Tx:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        self.db.savepoints += 1
        self.snapshot = (list(self.db.mappings), dict(self.db.languages))

    async def __aexit__(self, kind, exc, tb):
        if kind is not None:
            self.db.mappings, self.db.languages = self.snapshot
        return False


class FakeDb:
    """Holds the plan's inputs and the writes; a linked row leaves the plan as in production."""

    def __init__(self, products, refs, *, refuse=None):
        self.products, self.refs, self.refuse = products, refs, refuse
        self.mappings: list[dict] = []
        self.languages: dict[str, str] = {}
        self.savepoints = 0
        self.statements: list[str] = []

    def transaction(self):
        return Tx(self)

    async def fetch(self, sql, *args):
        self.statements.append(sql)
        if sql == u.UNLINKED_HELD_SQL:
            linked = {m["catalogue_id"] for m in self.mappings}
            return [{"id": p["id"]} for p in self.products if p["id"] not in linked]
        if "from tcg.catalogue_products p where p.id=any" in sql:
            return [dict(p, language=self.languages.get(p["id"], p["language"])) for p in self.products
                    if p["id"] in set(args[0])]
        if sql == u.REFERENCES_SQL:
            return self.refs
        if sql == u.HELD_SQL:
            return [dict(h, catalogue_id=p["id"]) for p in self.products for h in p.get("held", [])]
        if sql == u.SETS_SQL:
            return sets_of(self.refs)
        if sql == u.LINKED_SQL:
            return [{"source_provider": m["provider"], "provider_id": m["provider_id"],
                     "provider_language": m["language"], "provider_variant_key": m["key"],
                     "catalogue_id": m["catalogue_id"]} for m in self.mappings]
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        self.statements.append(sql)
        if sql == u.SET_LANGUAGE_SQL:
            self.languages[str(args[0])] = args[1]
            return True
        if sql == u.INSERT_SQL:
            if self.refuse:
                raise self.refuse
            cid, system, provider, pid, key, language, _source, confidence, metadata = args
            if any(m["catalogue_id"] == str(cid) for m in self.mappings):
                return None
            self.mappings.append({"catalogue_id": str(cid), "provider": provider, "provider_id": pid, "key": key,
                                  "language": language, "confidence": confidence,
                                  "metadata": json.loads(metadata)})
            return uuid4()
        raise AssertionError(sql)


def test_apply_links_once_then_is_idempotent():
    rows = [product(), product("Mega Charizard X ex", language=None, game="Pokemon", set_name="MEGA Dream ex",
                               number="223/193", variant="Holofoil", profile="POKEMON_TCG")]
    db = FakeDb(rows, OP07_119 + pokemon_refs())
    first = asyncio.run(u.apply_plan(db))
    assert first["counts"] == {"LINKED": 2} and db.savepoints == 2
    assert db.languages == {rows[1]["id"]: "Japanese"}  # the inferred language is set with the link
    meta = {m["provider_id"]: m for m in db.mappings}
    assert meta["M2a-223"]["metadata"]["verified_by"] == "SYSTEM_UNIQUE_MATCH"
    assert meta["OP07-119_p1"]["confidence"] == 1 and meta["M2a-223"]["confidence"] == 0.95
    again = asyncio.run(u.apply_plan(db))
    assert again["counts"] == {} and len(db.mappings) == 2


def test_insert_is_verified_deterministic_with_no_person_and_never_deletes():
    sql = u.INSERT_SQL.lower()
    assert "'verified','deterministic_exact'" in sql and ",null,clock_timestamp()" in sql
    assert "where not exists" in sql and "on conflict" in sql
    assert "delete" not in sql and "update" not in sql


def test_a_database_refusal_undoes_that_row_only():
    rows = [product(), product("Mega Charizard X ex", language=None, game="Pokemon", set_name="MEGA Dream ex",
                               number="223/193", variant="Holofoil", profile="POKEMON_TCG")]
    error = asyncpg.exceptions.ForeignKeyViolationError("no profile")
    error.sqlstate = "23503"
    db = FakeDb(rows, OP07_119 + pokemon_refs(), refuse=error)
    report = asyncio.run(u.apply_plan(db))
    assert report["counts"] == {"REFUSED": 2}
    assert db.mappings == [] and db.languages == {}  # the language set in the savepoint was undone
    assert {r["reason"] for r in report["results"]} == {"NO_CATALOGUE_PROFILE"}


def test_flag_off_does_nothing(monkeypatch):
    monkeypatch.delenv(u.SETTING, raising=False)

    class Pool:
        def __getattr__(self, name):
            raise AssertionError("the database was touched with the switch off")

    assert asyncio.run(u.daily_pass(Pool(), uuid4())) is None


def test_flag_on_runs_once_a_day_and_never_raises(monkeypatch):
    monkeypatch.setenv(u.SETTING, "true")
    monkeypatch.setattr(u, "_last_daily", None)
    calls = []

    def broken(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("database down")

    monkeypatch.setattr(u, "user_connection", broken)
    report = asyncio.run(u.daily_pass(object(), uuid4(), today=date(2026, 12, 15)))
    assert report == {"reason": "RuntimeError"} and calls == [1]


def test_apply_route_refuses_while_the_switch_is_off(monkeypatch):
    from fastapi import HTTPException
    monkeypatch.delenv(u.SETTING, raising=False)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(u.unlinked_stock_apply(u.UnlinkedApply(confirm="LINK_UNLINKED_STOCK"), object(), object()))
    assert caught.value.status_code == 409


def test_the_daily_catalogue_pass_calls_the_hook():
    from pathlib import Path
    source = (Path(u.__file__).parent / "catalogue_maintenance.py").read_text(encoding="utf-8")
    assert "await unlinked_stock_daily_pass(pool,actor)" in source


# --- second pass: language from held copies, MC, keyed pictures ------------------------------------

def scan(language):
    return {"language": language, "imported": False, "source": "OWNER_SCAN", "seller_confirmed": True}


def imported(language):
    return {"language": language, "imported": True, "source": None, "seller_confirmed": False}


def test_a_seller_confirmed_scan_language_links_when_every_copy_agrees():
    row = dict(product(language=None), held=[scan("English"), imported("English")])
    [entry] = run([row], OP07_119)
    assert entry["status"] == "WOULD_LINK" and entry["target"]["language"] == "English"
    assert entry["language_basis"] == "SELLER_CONFIRMED_SCAN_ALL_COPIES_AGREE" and entry["confidence"] == 0.95


def test_an_import_default_language_alone_never_decides():
    row = dict(product(language=None), held=[imported("English"), imported("English")])
    [entry] = run([row], OP07_119)
    assert entry["status"] == "NOT_LINKED" and entry["reason"] == "LANGUAGE_UNKNOWN_ONLY_AN_IMPORT_DEFAULT"


def test_copies_that_disagree_or_an_unknown_scan_never_decide():
    for held in ([scan("English"), imported("Japanese")], [scan("Unknown"), imported("English")]):
        [entry] = run([dict(product(language=None), held=held)], OP07_119)
        assert entry["status"] == "NOT_LINKED" and entry["reason"] == "LANGUAGE_UNKNOWN_HELD_COPIES_DISAGREE"


def test_held_copies_veto_a_set_inferred_language_and_korean_copies_are_never_priced():
    base = dict(product("Mega Charizard X ex", language=None, game="Pokemon", set_name="MEGA Dream ex",
                        number="223/193", variant="Holofoil", profile="POKEMON_TCG"))
    [entry] = run([dict(base, held=[imported("English")])], pokemon_refs())
    assert entry["status"] == "NOT_LINKED" and entry["reason"] == "HELD_COPIES_CONTRADICT_THE_SET_LANGUAGE"
    [entry] = run([dict(base, held=[scan("Korean")])], pokemon_refs())
    assert entry["status"] == "NO_REFERENCE" and entry["reason"] == "KOREAN_COLLECTION_ONLY_NEVER_PRICED"
    [entry] = run([dict(base, held=[imported("Japanese")])], pokemon_refs())
    assert entry["status"] == "WOULD_LINK" and entry["language_basis"] == "SET_EXISTS_IN_ONE_LANGUAGE"


def test_start_deck_100_battle_collection_resolves_only_here_not_on_card_pages():
    from app.card_pages import JP_POKEMON_SET_NAMES
    assert "MC" not in JP_POKEMON_SET_NAMES and u.JP_SET_NAMES["MC"] == "Start Deck 100 Battle Collection"
    refs = [ref("MC-630", "Japanese", system="POKEMON_TCG", provider="TCGdex", number="630/742", set_id="MC",
                set_name="スタートデッキ100 バトルコレクション")]
    [entry] = run([product("Terapagos ex", language=None, game="Pokemon", number="630/742", variant="Normal",
                           set_name="Start Deck 100 Battle Collection", profile="POKEMON_TCG")], refs)
    assert entry["status"] == "WOULD_LINK" and entry["target"]["provider_id"] == "MC-630"


def test_owner_inventory_shows_the_picture_of_a_finish_keyed_link_too():
    from pathlib import Path
    source = (Path(u.__file__).parent / "owner_inventory.py").read_text(encoding="utf-8")
    assert "m.provider_variant_key in ('',p.variant) and m.match_status='VERIFIED'" in source
