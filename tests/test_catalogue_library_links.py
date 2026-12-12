"""Legacy catalogue cards linked to exactly one card-library printing (video review 4 Dec, item B)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncio
import json

import asyncpg
import pytest
from pydantic import ValidationError

from app import catalogue_library_links as links

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 4, 14, 0, tzinfo=timezone.utc)
SET = "BOOSTER PACK -500 YEARS IN THE FUTURE- [OP-07]"


def ref(provider_id, language="English", *, name="Basil Hawkins", set_name=SET, quotes=()):
    return {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": language,
            "provider_id": provider_id, "set_id": "569107", "name": name, "card_number": "OP07-029",
            "rarity": "SuperRare", "image_url": None, "source_url": "https://example.test/op07",
            "evidence": {}, "set_name": set_name, "quotes": list(quotes), "catalogue_quotes": []}


def product(pid, *, language="English", name="Basil Hawkins", blocked=False, game="One Piece",
            profile="ONE_PIECE_CARD_GAME"):
    return {"id": pid, "product_type": "CARD", "game": game, "name": name, "set_name": "500 Years in the Future",
            "card_number": "OP07-029", "rarity": "SR", "variant": "Foil", "language": language,
            "blocked": blocked, "profile_system_code": profile}


def guide_quote():
    return {"source": "CARDMARKET_BULK_SINGLES", "reference_identity": {"name": "Basil Hawkins", "set_id": "569107",
            "card_number": "OP07-029", "set_name": SET}, "reference_printing_id": "OP07-029",
            "reference_rarity": "SuperRare", "price_gbp_minor": 15, "original_minor": 18,
            "observed_at": (NOW - timedelta(days=2)).isoformat(), "fx_rate_to_gbp": "0.8333",
            "original_currency": "EUR", "fx_source": "ECB_EURO_REFERENCE_RATES"}


REFS = [ref("OP07-029"), ref("OP07-029_p1"), ref("OP07-029_r1", set_name="PREMIUM BOOSTER -ONE PIECE CARD THE BEST vol.2- [PRB-02]")]


def plan(products, refs=REFS, linked=None):
    return links.plan_links(products, {p["id"]: refs for p in products}, linked or {}, now=NOW)


def test_a_legacy_row_links_to_exactly_its_base_printing_never_the_parallel():
    [entry] = plan([product("a")])
    assert entry["status"] == "EXACTLY_ONE"
    assert entry["target"]["provider_id"] == "OP07-029" and entry["target"]["language"] == "English"


def test_a_parallel_row_never_takes_the_base_printing():
    [entry] = plan([product("p", name="Basil Hawkins (Parallel)")])
    assert entry["status"] == "NONE" and entry["target"] is None


def test_a_row_without_a_language_is_listed_for_a_person():
    [entry] = plan([product("n", language=None)])
    assert entry["status"] == "LANGUAGE_UNKNOWN" and entry["target"] is None
    assert entry["matches_by_language"] == {"English": 1}


def test_two_rows_for_one_printing_are_duplicates_and_neither_is_linked():
    entries = plan([product("a"), product("b")])
    assert [e["status"] for e in entries] == ["DUPLICATE_OF_ANOTHER_ROW"] * 2
    assert entries[0]["duplicates"] == ["b"]


def test_a_printing_already_linked_elsewhere_is_not_linked_again():
    [entry] = plan([product("a")], linked={("Punk Records", "OP07-029", "English"): "other-row"})
    assert entry["status"] == "PRINTING_LINKED_TO_ANOTHER_ROW" and entry["linked_row"] == "other-row"
    [same] = plan([product("a")], linked={("Punk Records", "OP07-029", "English"): "a"})
    assert same["status"] == "EXACTLY_ONE"


def test_blocked_and_unsupported_rows_are_reported_not_linked():
    assert plan([product("x", blocked=True)])[0]["status"] == "BLOCKED_BY_REVIEW_MAPPING"
    assert plan([product("y", game="Sports Cards")])[0]["status"] == "GAME_NOT_SUPPORTED"


def test_price_is_reported_never_used_to_choose():
    priced = [ref("OP07-029", quotes=[guide_quote()]), ref("OP07-029_p1")]
    [with_guide] = plan([product("a")], refs=priced)
    [without] = plan([product("a")], refs=[ref("OP07-029"), ref("OP07-029_p1")])
    assert with_guide["target"] == without["target"]
    assert (with_guide["gains_current_value"], without["gains_current_value"]) == (True, False)


def test_summary_counts_per_game():
    entries = plan([product("a"), product("n", language=None), product("p", name="Basil Hawkins (Parallel)")])
    assert links.summarise(entries) == {"One Piece": {"EXACTLY_ONE": 1, "LANGUAGE_UNKNOWN": 1, "NONE": 1}}


def test_apply_needs_the_confirm_word_and_named_bounded_rows():
    with pytest.raises(ValidationError):
        links.LinkApply(confirm="YES", catalogue_ids=["00000000-0000-4000-8000-000000000001"])
    with pytest.raises(ValidationError):
        links.LinkApply(confirm="LINK_LIBRARY_PRINTINGS", catalogue_ids=[])
    with pytest.raises(ValidationError):
        links.LinkApply(confirm="LINK_LIBRARY_PRINTINGS", catalogue_ids=["00000000-0000-4000-8000-000000000001"] * 51)


def test_apply_inserts_only_verified_deterministic_links_and_deletes_nothing():
    source = (ROOT / "backend/app/catalogue_library_links.py").read_text(encoding="utf8")
    assert "'VERIFIED','DETERMINISTIC_EXACT',1" in source and "on conflict" in source
    assert "delete from" not in source.lower() and "update tcg." not in source.lower()
    assert 'if entry["status"] != "EXACTLY_ONE":' in source
    from app.access_control import require_platform_admin_request
    assert any(dep.dependency is require_platform_admin_request for dep in links.router.dependencies)
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf8")
    assert "app.include_router(catalogue_library_links_router)" in main


# --- 4 Dec follow-up: refusals predicted, one savepoint per row, language report ---

def test_a_row_without_a_catalogue_profile_is_predicted_not_linkable():
    # The mapping trigger refuses such a row with SQLSTATE 23503 (the 409 that failed a batch).
    [entry] = plan([product("a", profile=None)])
    assert entry["status"] == "NO_CATALOGUE_PROFILE"
    [other] = plan([product("a", profile="POKEMON_TCG")])
    assert other["status"] == "PROFILE_SYSTEM_MISMATCH" and other["profile_system_code"] == "POKEMON_TCG"


def test_two_rows_for_one_printing_are_listed_as_pairs():
    entries = plan([product("a"), product("b")])
    assert links.printing_pairs(entries) == [{"printing": "Punk Records:English:OP07-029",
                                             "catalogue_ids": ["a", "b"], "kind": "DUPLICATE_OF_ANOTHER_ROW",
                                             "name": "Basil Hawkins", "card_number": "OP07-029"}]
    [linked] = plan([product("a")], linked={("Punk Records", "OP07-029", "English"): "other-row"})
    assert links.printing_pairs([linked])[0]["catalogue_ids"] == ["a", "other-row"]


Refusal = asyncpg.ForeignKeyViolationError  # SQLSTATE 23503, as the mapping trigger raises it


class FakeConnection:
    def __init__(self, refuse=(), taken=()):
        self.refuse, self.taken, self.inserted, self.savepoints = set(refuse), set(taken), [], 0

    def transaction(self):
        connection = self

        class Savepoint:
            async def __aenter__(self):
                connection.savepoints += 1

            async def __aexit__(self, *exc):
                return False
        return Savepoint()

    async def fetchval(self, sql, *args):
        if sql is links.PRINTING_OWNER_SQL:
            return "11111111-1111-4111-8111-111111111111"
        cid = str(args[0])
        if cid in self.refuse:
            raise Refusal("Catalogue product profile is required before provider mapping")
        if cid in self.taken:
            return None
        self.inserted.append(cid)
        return 1


def run_apply(monkeypatch, ids, connection):
    import contextlib
    from types import SimpleNamespace

    @contextlib.asynccontextmanager
    async def user_connection(*args, **kwargs):
        yield connection

    async def admin(_):
        return None

    async def load_plan(_, *, now):
        return [{"catalogue_id": cid, "status": "EXACTLY_ONE",
                 "target": {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
                            "provider_id": f"OP07-0{i:02d}", "source_url": None}} for i, cid in enumerate(ids)]

    monkeypatch.setattr(links, "user_connection", user_connection)
    monkeypatch.setattr(links, "require_platform_admin", admin)
    monkeypatch.setattr(links, "load_plan", load_plan)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    payload = links.LinkApply(confirm="LINK_LIBRARY_PRINTINGS", catalogue_ids=ids)
    import asyncio
    return asyncio.run(links.library_links_apply(payload, request, SimpleNamespace(user_id="u")))


IDS = [f"00000000-0000-4000-8000-00000000000{i}" for i in range(1, 5)]


def test_one_refused_row_does_not_fail_the_others(monkeypatch):
    connection = FakeConnection(refuse={IDS[1]}, taken={IDS[2]})
    result = run_apply(monkeypatch, IDS, connection)
    by_id = {row["catalogue_id"]: row for row in result["results"]}
    assert by_id[IDS[1]]["status"] == "REFUSED" and by_id[IDS[1]]["reason"] == "NO_CATALOGUE_PROFILE"
    assert by_id[IDS[2]]["status"] == "SKIPPED" and by_id[IDS[2]]["reason"] == "PRINTING_LINKED_MEANWHILE"
    assert by_id[IDS[2]]["linked_row"] == "11111111-1111-4111-8111-111111111111"
    assert result["counts"] == {"LINKED": 2, "REFUSED": 1, "SKIPPED": 1}
    # The outer transaction plus one savepoint per row.
    assert connection.savepoints == 1 + len(IDS)


def test_languages_are_read_only_as_whole_words():
    assert links.languages_named(["Luffy OP01-001 Japanese", "lang:EN"]) == {"Japanese", "English"}
    assert links.languages_named(["Pikachu 025/165 Holo"]) == set()
    assert links.languages_named(["Charmander (JP)"]) == {"Japanese"}
    assert links.languages_named(["Golden Pikachu"]) == set()  # "en" inside a word is not English


def test_resolvability_uses_only_our_records_and_flags_contradictions():
    entry = {"catalogue_id": "c", "game": "Pokemon", "matches_by_language": {"English": 1, "Japanese": 0}}
    stock = [{"language": "English", "imported": True, "shopify_inventory_item_gid": "gid://shopify/InventoryItem/1"}]
    agrees = links.resolvability(entry, stock, {"English"})
    assert agrees["verdict"] == "RESOLVABLE_SHOPIFY_AGREES" and agrees["seller_language_from_import_only"]
    assert links.resolvability(entry, stock, {"Japanese"})["verdict"] == "SHOPIFY_CONTRADICTS"
    assert links.resolvability(entry, stock, set())["verdict"] == "SELLER_LANGUAGE_ONLY"
    assert links.resolvability(entry, [{"language": "Japanese"}], set())["verdict"] == "SELLER_LANGUAGE_CONTRADICTS"
    assert links.resolvability(entry, [], set())["verdict"] == "NO_LANGUAGE_EVIDENCE"
    assert links.resolvability(entry, stock, None)["verdict"] == "SHOPIFY_NOT_READ"
    several = {**entry, "matches_by_language": {"English": 1, "Japanese": 1}}
    picked = links.resolvability(several, stock, {"English"})
    assert picked["verdict"] == "RESOLVABLE_SHOPIFY_PICKS_LANGUAGE" and picked["shopify_picked_language"] == "English"
    assert picked["question"] == "LANGUAGE"
    assert picked["suggestion"] == {"language": "English", "source": "SHOP_TITLE_UNCONFIRMED",
                                    "label": "from the shop title, unconfirmed"}
    assert links.resolvability(several, stock, set())["suggestion"] is None
    assert links.resolvability(several, stock, set())["verdict"] == "NOT_SINGLE_CANDIDATE"
    reprint = {**entry, "matches_by_language": {"English": 2}}
    assert links.resolvability(reprint, stock, {"English"})["question"] == "PRINTING"
    assert links.resolvability(reprint, stock, {"English"})["verdict"] == "NOT_SINGLE_CANDIDATE"


def test_language_report_writes_nothing_and_reads_shopify_only():
    source = (ROOT / "backend/app/catalogue_library_links.py").read_text(encoding="utf8")
    report = source[source.index("# --- Language-unknown rows"):]
    assert "readonly_snapshot=True" in report
    assert "mutation" not in report.casefold() and "insert " not in report.casefold()
    assert "nodes(ids: $ids)" in links.SHOPIFY_TITLES_QUERY


# --- Language apply for RESOLVABLE_SHOPIFY_AGREES rows (set language and link, per row) ---

def test_unknown_rows_list_their_candidates_for_a_person():
    [entry] = plan([product("n", language=None)])
    [candidate] = entry["candidates_by_language"]["English"]
    assert candidate["provider_id"] == "OP07-029" and candidate["language"] == "English"


def agreed_row(cid, language="English"):
    return {"catalogue_id": cid, "verdict": "RESOLVABLE_SHOPIFY_AGREES", "single_candidate_language": language,
            "shopify_languages": [language], "shopify_title": "Basil Hawkins OP07-029 English",
            "seller_languages": [language], "seller_language_from_import_only": True,
            "matches_by_language": {language: 1}}


def test_prediction_puts_the_language_in_and_plans_the_link():
    products = [product("a", language=None), product("b", language=None)]
    inputs = (products, {"a": REFS, "b": REFS}, {}, [])
    one = links.predict_language_links([agreed_row("a")], inputs)
    assert one["a"]["link_status"] == "EXACTLY_ONE" and one["a"]["target"]["provider_id"] == "OP07-029"
    assert one["a"]["evidence"]["rule"] == links.LANGUAGE_RULE
    both = links.predict_language_links([agreed_row("a"), agreed_row("b")], inputs)
    assert {item["link_status"] for item in both.values()} == {"DUPLICATE_OF_ANOTHER_ROW"}
    no_profile = links.predict_language_links([agreed_row("a")], ([product("a", language=None, profile=None)],
                                                                     {"a": REFS}, {}, []))
    assert no_profile["a"]["link_status"] == "NO_CATALOGUE_PROFILE"


class LanguageConnection(FakeConnection):
    def __init__(self, language_taken=(), **kwargs):
        super().__init__(**kwargs)
        self.language_taken, self.languages = set(language_taken), []

    async def fetchval(self, sql, *args):
        if sql is links.SET_LANGUAGE_SQL:
            cid = str(args[0])
            if cid in self.refuse:
                raise Refusal("profile required")
            if cid in self.language_taken:
                return False
            self.languages.append((cid, args[1], json.loads(args[2])))
            return True
        return await super().fetchval(sql, *args)


def run_language_apply(monkeypatch, ids, connection, verdicts):
    import contextlib
    from types import SimpleNamespace

    @contextlib.asynccontextmanager
    async def user_connection(*args, **kwargs):
        yield connection

    async def admin(_):
        return None

    async def rows(request, user):
        number = {cid: f"OP07-0{i + 10}" for i, cid in enumerate(ids)}
        products = [{**product(cid, language=None), "card_number": number[cid]} for cid in ids]
        refs = {cid: [{**ref(number[cid]), "card_number": number[cid]}] for cid in ids}
        return [agreed_row(cid) if verdicts.get(cid) == "AGREES" else
                {**agreed_row(cid), "verdict": "NOT_SINGLE_CANDIDATE"} for cid in ids],             (products, refs, {}, []), True

    monkeypatch.setattr(links, "user_connection", user_connection)
    monkeypatch.setattr(links, "require_platform_admin", admin)
    monkeypatch.setattr(links, "language_rows", rows)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    payload = links.LanguageApply(confirm="SET_LANGUAGE_AND_LINK", catalogue_ids=ids)
    import asyncio
    return asyncio.run(links.library_links_language_apply(payload, request, SimpleNamespace(user_id="u")))


def test_language_apply_sets_and_links_each_row_in_its_own_savepoint(monkeypatch):
    connection = LanguageConnection(language_taken={IDS[1]}, refuse={IDS[2]})
    verdicts = {IDS[0]: "AGREES", IDS[1]: "AGREES", IDS[2]: "AGREES", IDS[3]: "NOT"}
    result = run_language_apply(monkeypatch, IDS, connection, verdicts)
    by_id = {row["catalogue_id"]: row for row in result["results"]}
    assert by_id[IDS[0]]["status"] == "LANGUAGE_SET_AND_LINKED" and by_id[IDS[0]]["language"] == "English"
    assert by_id[IDS[1]] == {"catalogue_id": IDS[1], "status": "SKIPPED", "reason": "LANGUAGE_SET_MEANWHILE"}
    assert by_id[IDS[2]]["status"] == "REFUSED" and by_id[IDS[2]]["reason"] == "NO_CATALOGUE_PROFILE"
    assert by_id[IDS[3]]["reason"] == "NOT_SINGLE_CANDIDATE"
    [(cid, language, evidence)] = connection.languages
    assert cid == IDS[0] and language == "English" and evidence["rule"] == links.LANGUAGE_RULE
    assert evidence["printing"] == "Punk Records:English:OP07-010"
    assert connection.inserted == [IDS[0]]


def test_language_apply_needs_the_confirm_word():
    with pytest.raises(ValidationError):
        links.LanguageApply(confirm="LINK_LIBRARY_PRINTINGS", catalogue_ids=[IDS[0]])


def test_the_shop_title_pick_is_never_in_the_apply_set():
    picked = {**agreed_row("a"), "verdict": "RESOLVABLE_SHOPIFY_PICKS_LANGUAGE",
              "matches_by_language": {"English": 1, "Japanese": 1}}
    assert links.predict_language_links([picked], ([product("a", language=None)], {"a": REFS}, {}, [])) == {}


def test_the_language_function_is_narrow():
    sql = (ROOT / "database/migrations/20261205090000_legacy_card_language.sql").read_text(encoding="utf8")
    assert "security definer" in sql and "tcg.is_platform_admin()" in sql
    assert "and language is null" in sql and "product_type = 'CARD'" in sql
    assert "LEGACY_CARD_LANGUAGE_SET" in sql and "revoke all on function" in sql
    assert "grant update" not in sql.lower()


# --- Finish twins: one printing, two finishes priced apart (4 Dec 2026) ---

def twin_products():
    return [{**product("n", language=None), "variant": "Holofoil"}, {**product("r", language=None), "variant": "Foil"}]


def test_finish_twins_link_to_one_printing_under_their_own_finish(monkeypatch):
    monkeypatch.setitem(links.FINISH_KEYED, "ONE_PIECE_CARD_GAME", frozenset({"Holofoil", "Foil"}))
    patched = [{**p, "language": "English"} for p in twin_products()]
    plain = links.plan_links(patched, {"n": REFS, "r": REFS}, {}, now=NOW)
    assert [e["status"] for e in plain] == ["DUPLICATE_OF_ANOTHER_ROW"] * 2
    finished = links.plan_links(patched, {"n": REFS, "r": REFS}, {}, now=NOW, finish_keys=True)
    assert [e["status"] for e in finished] == ["EXACTLY_ONE"] * 2
    assert [e["target"]["variant_key"] for e in finished] == ["Holofoil", "Foil"]
    assert {e["target"]["provider_id"] for e in finished} == {"OP07-029"}
    # A finish already linked to another row is still caught, per finish.
    taken = links.plan_links(patched, {"n": REFS, "r": REFS}, {("Punk Records", "OP07-029", "English", "Foil"): "x"},
                             now=NOW, finish_keys=True)
    assert [e["status"] for e in taken] == ["EXACTLY_ONE", "PRINTING_LINKED_TO_ANOTHER_ROW"]
    # Without finish mode nothing changes: the plain key is variant ''.
    assert all(e["target"] is None or e["target"]["variant_key"] == "" for e in plain)


def test_a_three_part_linked_key_still_means_variant_blank():
    [entry] = plan([product("a")], linked={("Punk Records", "OP07-029", "English"): "other-row"})
    assert entry["status"] == "PRINTING_LINKED_TO_ANOTHER_ROW"


def test_finish_twins_are_only_the_rows_that_were_duplicates(monkeypatch):
    monkeypatch.setitem(links.FINISH_KEYED, "ONE_PIECE_CARD_GAME", frozenset({"Holofoil", "Foil"}))
    single = {**product("s", language=None), "card_number": "OP07-030"}
    inputs = ([*twin_products(), single], {"n": REFS, "r": REFS, "s": [{**ref("OP07-030"), "card_number": "OP07-030"}]},
              {}, [])
    rows = [agreed_row("n"), agreed_row("r"), agreed_row("s")]
    finished, twins = links.finish_twins(rows, inputs)
    assert twins == {"n", "r"}
    assert finished["n"]["variant"] == "Holofoil" and finished["r"]["target"]["variant_key"] == "Foil"


def test_finish_apply_inserts_the_finish_key_and_skips_non_twins(monkeypatch):
    import asyncio, contextlib
    from types import SimpleNamespace
    monkeypatch.setitem(links.FINISH_KEYED, "ONE_PIECE_CARD_GAME", frozenset({"Holofoil", "Foil"}))
    ids = {"n": IDS[0], "r": IDS[1], "s": IDS[2]}
    products = [{**product(ids["n"], language=None), "variant": "Holofoil"},
                {**product(ids["r"], language=None), "variant": "Foil"},
                {**product(ids["s"], language=None), "card_number": "OP07-030"}]
    refs = {ids["n"]: REFS, ids["r"]: REFS, ids["s"]: [{**ref("OP07-030"), "card_number": "OP07-030"}]}

    class Conn(LanguageConnection):
        async def fetchval(self, sql, *args):
            if sql is links.INSERT_SQL:
                self.variant_keys = getattr(self, "variant_keys", []) + [args[8]]
            return await super().fetchval(sql, *args)

    connection = Conn()

    @contextlib.asynccontextmanager
    async def user_connection(*a, **k):
        yield connection

    async def admin(_):
        return None

    async def rows(request, user):
        return [agreed_row(v) for v in ids.values()], (products, refs, {}, []), True

    monkeypatch.setattr(links, "user_connection", user_connection)
    monkeypatch.setattr(links, "require_platform_admin", admin)
    monkeypatch.setattr(links, "language_rows", rows)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    payload = links.FinishApply(confirm="SET_LANGUAGE_AND_LINK_FINISHES", catalogue_ids=list(ids.values()))
    result = asyncio.run(links.library_links_finish_apply(payload, request, SimpleNamespace(user_id="u")))
    by_id = {r["catalogue_id"]: r for r in result["results"]}
    assert by_id[ids["n"]]["status"] == by_id[ids["r"]]["status"] == "LANGUAGE_SET_AND_LINKED"
    assert by_id[ids["s"]] == {"catalogue_id": ids["s"], "status": "SKIPPED", "reason": "NOT_A_FINISH_TWIN"}
    assert sorted(connection.variant_keys) == ["Foil", "Holofoil"]
    assert all(evidence["rule"] == links.FINISH_RULE and evidence["finish"] in {"Holofoil", "Foil"}
               for _, _, evidence in connection.languages)
    with pytest.raises(ValidationError):
        links.FinishApply(confirm="SET_LANGUAGE_AND_LINK", catalogue_ids=[IDS[0]])


def test_pokemon_finishes_priced_apart_are_the_finish_keys():
    assert links.FINISH_KEYED["POKEMON_TCG"] == {"Normal", "Holofoil", "Reverse Holofoil"}
    assert "coalesce($9,'')" in links.INSERT_SQL and "provider_variant_key=coalesce($4,'')" in links.PRINTING_OWNER_SQL


def test_a_leftover_finish_twin_stays_a_twin_after_its_sibling_is_linked(monkeypatch):
    """4 Dec 2026: 100 finish links cleared a dry run of 161 because each linked row's sibling stopped
    being a duplicate and looked like a plain link. It must stay a finish twin and never take ''."""
    monkeypatch.setitem(links.FINISH_KEYED, "ONE_PIECE_CARD_GAME", frozenset({"Holofoil", "Foil"}))
    leftover = {**product("r", language=None), "variant": "Foil"}
    linked = {("Punk Records", "OP07-029", "English", "Holofoil"): "n"}
    plain = links.plan_links([{**leftover, "language": "English"}], {"r": REFS}, linked, now=NOW)
    assert plain[0]["status"] == "PRINTING_LINKED_UNDER_A_FINISH" and plain[0]["linked_row"] == "n"
    inputs = ([leftover], {"r": REFS}, linked, [])
    finished, twins = links.finish_twins([agreed_row("r")], inputs)
    assert twins == {"r"}
    assert finished["r"]["link_status"] == "EXACTLY_ONE" and finished["r"]["target"]["variant_key"] == "Foil"
    # The plain language apply would skip it rather than link it without its finish.
    assert links.predict_language_links([agreed_row("r")], inputs)["r"]["link_status"] == "PRINTING_LINKED_UNDER_A_FINISH"


# --- The owner's one-tap answers (6 Dec 2026) ---

OWNER_REFS = REFS


def owner_inputs(language=None, linked=None):
    return ([product(IDS[0], language=language)], {IDS[0]: OWNER_REFS}, linked or {}, [IDS[0]])


def test_an_owner_answer_links_only_one_of_the_rows_own_candidates():
    answer = links.predict_owner_answer(owner_inputs(), IDS[0], "English", "Punk Records", "OP07-029")
    assert answer["status"] == "LINK"
    assert answer["item"]["language"] == "English" and answer["item"]["target"]["language"] == "English"
    assert answer["item"]["target"]["provider_id"] == "OP07-029"
    assert answer["item"]["evidence"]["answered_by"] == "OWNER_ONE_TAP"
    # The parallel is never a candidate of the base row, so the owner cannot link it by mistake.
    assert links.predict_owner_answer(owner_inputs(), IDS[0], "English", "Punk Records",
                                      "OP07-029_p1")["status"] == "NOT_A_CANDIDATE"
    # The same printing under another language than its own is not a candidate either.
    assert links.predict_owner_answer(owner_inputs(), IDS[0], "Korean", "Punk Records",
                                      "OP07-029")["status"] == "NOT_A_CANDIDATE"


def test_an_owner_answer_keeps_every_other_link_rule():
    taken = {("Punk Records", "OP07-029", "English"): "99999999-9999-4999-8999-999999999999"}
    assert links.predict_owner_answer(owner_inputs(linked=taken), IDS[0], "English", "Punk Records",
                                      "OP07-029")["status"] == "PRINTING_LINKED_TO_ANOTHER_ROW"
    no_profile = ([product(IDS[0], language=None, profile=None)], {IDS[0]: OWNER_REFS}, {}, [IDS[0]])
    assert links.predict_owner_answer(no_profile, IDS[0], "English", "Punk Records",
                                      "OP07-029")["status"] == "NO_CATALOGUE_PROFILE"


def test_a_language_alone_links_nothing_and_an_answered_card_is_not_asked_again():
    assert links.predict_owner_answer(owner_inputs(), IDS[0], "English", None, None)["status"] == "LANGUAGE_ONLY"
    assert links.predict_owner_answer(owner_inputs("English"), IDS[0], "Japanese", None,
                                      None)["status"] == "NOT_LANGUAGE_UNKNOWN_OR_ALREADY_LINKED"


def run_answer(monkeypatch, connection, **body):
    import asyncio, contextlib
    from types import SimpleNamespace

    @contextlib.asynccontextmanager
    async def user_connection(*args, **kwargs):
        yield connection

    async def admin(_):
        return None

    async def load_inputs(_):
        return owner_inputs()

    monkeypatch.setattr(links, "user_connection", user_connection)
    monkeypatch.setattr(links, "require_platform_admin", admin)
    monkeypatch.setattr(links, "load_inputs", load_inputs)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    payload = links.LanguageAnswer(catalogue_id=IDS[0], **body)
    return asyncio.run(links.library_links_language_answer(payload, request, SimpleNamespace(user_id="u")))


def test_the_answer_route_sets_the_language_and_links_with_the_owner_rule(monkeypatch):
    connection = LanguageConnection()
    result = run_answer(monkeypatch, connection, language="English", provider="Punk Records", provider_id="OP07-029")
    assert result["status"] == "LANGUAGE_SET_AND_LINKED" and result["language"] == "English"
    [(cid, language, evidence)] = connection.languages
    assert (cid, language, evidence["rule"]) == (IDS[0], "English", links.OWNER_RULE)
    assert evidence["printing"] == "Punk Records:English:OP07-029"
    assert connection.inserted == [IDS[0]]


def test_the_answer_route_sets_a_language_alone_without_a_link(monkeypatch):
    connection = LanguageConnection()
    result = run_answer(monkeypatch, connection, language="English")
    assert result == {"mode": "APPLY", "catalogue_id": IDS[0], "status": "LANGUAGE_SET", "language": "English"}
    [(cid, language, evidence)] = connection.languages
    assert language == "English" and evidence["rule"] == links.OWNER_RULE and "printing" not in evidence
    assert connection.inserted == []
    taken = LanguageConnection(language_taken={IDS[0]})
    assert run_answer(monkeypatch, taken, language="English")["reason"] == "LANGUAGE_SET_MEANWHILE"


def test_the_answer_route_refuses_half_a_printing_and_unknown_languages(monkeypatch):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as refused:
        run_answer(monkeypatch, LanguageConnection(), language="English", provider="Punk Records")
    assert refused.value.status_code == 422
    with pytest.raises(ValidationError):
        links.LanguageAnswer(catalogue_id=IDS[0], language="Klingon")
    skipped = run_answer(monkeypatch, LanguageConnection(), language="English", provider="Punk Records",
                         provider_id="OP07-029_p1")
    assert skipped["status"] == "SKIPPED" and skipped["reason"] == "NOT_A_CANDIDATE"


# --- The owner's one-tap printing answers (6 Dec 2026) ---

def printing_inputs(products, refs=None, linked=None):
    return (products, {p["id"]: (REFS if refs is None else refs) for p in products}, linked or {},
            [p["id"] for p in products])


def test_rows_with_no_single_match_list_every_printing_at_their_number_in_their_language():
    # Name written differently: no exact match (NONE), but both printings at OP07-029 are offered.
    renamed = product(IDS[0], name="Basil Hawkins (Alt)")
    japanese = ref("OP07-029", "Japanese")
    [row] = links.printing_questions(printing_inputs([renamed], REFS + [japanese]))
    assert row["status"] == "NONE" and row["language"] == "English"
    assert {(c["provider_id"], c["exact_match"]) for c in row["candidates"]} == {
        ("OP07-029", False), ("OP07-029_p1", False), ("OP07-029_r1", False)}
    assert all(c["language"] == "English" for c in row["candidates"]), "never another language"
    # A row that links by itself, or has no language, is not a printing question.
    assert links.printing_questions(printing_inputs([product(IDS[1])])) == []
    assert links.printing_questions(printing_inputs([product(IDS[1], language=None)])) == []
    # No library printing at that number: listed with no choices (the missing-printings list).
    [missing] = links.printing_questions(printing_inputs([product(IDS[2])], refs=[]))
    assert missing["candidates"] == []


def test_a_printing_answer_links_only_a_listed_printing_and_keeps_the_link_rules():
    renamed = product(IDS[0], name="Basil Hawkins (Alt)")
    ok = links.predict_printing_answer(printing_inputs([renamed]), IDS[0], "Punk Records", "OP07-029_p1")
    assert ok["status"] == "LINK" and ok["target"]["provider_id"] == "OP07-029_p1"
    assert ok["target"]["language"] == "English" and ok["evidence"]["answered_by"] == "OWNER_ONE_TAP"
    assert links.predict_printing_answer(printing_inputs([renamed]), IDS[0], "Punk Records",
                                         "OP99-001")["status"] == "NOT_A_CANDIDATE"
    taken = {("Punk Records", "OP07-029_p1", "English"): "99999999-9999-4999-8999-999999999999"}
    assert links.predict_printing_answer(printing_inputs([renamed], linked=taken), IDS[0], "Punk Records",
                                         "OP07-029_p1")["status"] == "PRINTING_LINKED_TO_ANOTHER_ROW"
    finish = {("Punk Records", "OP07-029_p1", "English", "Foil"): "99999999-9999-4999-8999-999999999999"}
    assert links.predict_printing_answer(printing_inputs([renamed], linked=finish), IDS[0], "Punk Records",
                                         "OP07-029_p1")["status"] == "PRINTING_LINKED_UNDER_A_FINISH"
    no_profile = {**renamed, "profile_system_code": None}
    assert links.predict_printing_answer(printing_inputs([no_profile]), IDS[0], "Punk Records",
                                         "OP07-029")["status"] == "NO_CATALOGUE_PROFILE"
    assert links.predict_printing_answer(printing_inputs([product(IDS[0])]), IDS[0], "Punk Records",
                                         "OP07-029")["status"] == "NOT_A_PRINTING_QUESTION"


def run_printing_answer(monkeypatch, connection, provider_id):
    import asyncio, contextlib
    from types import SimpleNamespace

    @contextlib.asynccontextmanager
    async def user_connection(*args, **kwargs):
        yield connection

    async def admin(_):
        return None

    async def load_inputs(_):
        return printing_inputs([product(IDS[0], name="Basil Hawkins (Alt)")])

    monkeypatch.setattr(links, "user_connection", user_connection)
    monkeypatch.setattr(links, "require_platform_admin", admin)
    monkeypatch.setattr(links, "load_inputs", load_inputs)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    payload = links.PrintingAnswer(catalogue_id=IDS[0], provider="Punk Records", provider_id=provider_id)
    return asyncio.run(links.library_links_printing_answer(payload, request, SimpleNamespace(user_id="u")))


def test_the_printing_answer_route_links_one_row_and_names_refusals(monkeypatch):
    class Conn(FakeConnection):
        async def fetchval(self, sql, *args):
            assert sql is links.INSERT_SQL
            self.metadata = json.loads(args[7])
            return await super().fetchval(sql, *args)

    connection = Conn()
    result = run_printing_answer(monkeypatch, connection, "OP07-029_p1")
    assert result["status"] == "LINKED" and connection.inserted == [IDS[0]]
    assert connection.metadata["rule"] == links.PRINTING_RULE
    assert connection.metadata["printing"] == "Punk Records:English:OP07-029_p1"
    refused = run_printing_answer(monkeypatch, Conn(refuse={IDS[0]}), "OP07-029")
    assert refused["status"] == "REFUSED" and refused["reason"] == "NO_CATALOGUE_PROFILE"
    assert run_printing_answer(monkeypatch, Conn(taken={IDS[0]}), "OP07-029")["reason"] == "PRINTING_LINKED_MEANWHILE"
    not_listed = run_printing_answer(monkeypatch, Conn(), "OP99-001")
    assert not_listed == {"mode": "APPLY", "catalogue_id": IDS[0], "status": "SKIPPED", "reason": "NOT_A_CANDIDATE"}


# --- Name-based choices for cards with no number (DON!!, 6 Dec 2026) ---

def don_product(pid, name="DON!! Card (Gol.D.Roger) (Gold)"):
    return {**product(pid, name=name), "card_number": None, "rarity": "DON!!", "set_name": "Carrying On His Will"}


def don_ref(provider_id, name, language="Unknown"):
    return {"provider": "CardTrader", "system_code": "ONE_PIECE_CARD_GAME", "language": language,
            "provider_id": provider_id, "set_id": "1", "name": name, "card_number": "", "rarity": "DON!!",
            "image_url": "https://img.test/d.jpg", "source_url": "https://api.cardtrader.com/x", "set_name": "OP-13"}


def test_name_words_drop_the_generic_words():
    assert links.name_words("DON!! Card (Gol.D.Roger) (Gold)") == ["gol", "gold", "roger"]
    assert links.name_words("DON!! Card (Egghead)") == ["egghead"]


class NameConnection:
    def __init__(self, held, rows):
        self.held, self.rows, self.asked = set(held), rows, []

    async def fetch(self, sql, *args):
        if sql is links.HELD_SQL:
            return [{"catalogue_id": i} for i in args[0] if str(i) in self.held]
        assert sql is links.NAMELESS_SQL
        self.asked.append(args)
        return self.rows


def test_a_held_card_with_no_number_gets_name_matched_choices_in_its_language_or_unknown():
    inputs = ([don_product(IDS[0]), don_product(IDS[1])], {}, {}, [IDS[0], IDS[1]])
    connection = NameConnection(held={IDS[0]}, rows=[don_ref("900", "DON!! (Gol.D.Roger | Gold Foil)")])
    asyncio.run(links.add_name_references(connection, inputs))
    [(system, languages, rarity, patterns)] = connection.asked  # only the held card is looked up
    assert (system, languages, rarity) == ("ONE_PIECE_CARD_GAME", ["English", "Unknown"], "DON!!")
    assert patterns == ["%gol%", "%gold%", "%roger%"]
    rows = {r["catalogue_id"]: r for r in links.printing_questions(inputs)}
    assert rows[IDS[1]]["candidates"] == []  # not held: never looked up
    [choice] = rows[IDS[0]]["candidates"]
    assert (choice["provider_id"], choice["language"], choice["by_name"]) == ("900", "Unknown", True)
    answer = links.predict_printing_answer(inputs, IDS[0], "CardTrader", "900")
    assert answer["status"] == "LINK" and answer["target"]["language"] == "Unknown"
    assert answer["evidence"]["matched_by"] == "NAME_WORDS"


def test_unknown_language_rows_are_only_offered_for_cards_with_no_number():
    # A numbered card never takes an Unknown-language row as a choice.
    numbered = product(IDS[0], name="Basil Hawkins (Alt)")
    [row] = links.printing_questions(([numbered], {IDS[0]: REFS + [{**ref("OP07-029_x", "Unknown")}]}, {}, [IDS[0]]))
    assert all(c["language"] == "English" for c in row["candidates"])


# --- Held copies agree (12 Dec 2026): One Piece rows whose held copies all record one language ---

def held_row(cid, *, held=("English",), shop=("English",), game="One Piece", holds=True):
    return {"catalogue_id": cid, "verdict": "NOT_SINGLE_CANDIDATE", "game": game, "seller_holds": holds,
            "seller_languages": list(held), "shopify_languages": None if shop is None else list(shop),
            "matches_by_language": {}, "single_candidate_language": None, "shopify_title": "x",
            "seller_language_from_import_only": False}


def test_held_copies_language_is_narrow():
    assert links.held_copies_language(held_row("a")) == "English"
    assert links.held_copies_language(held_row("a", shop=())) == "English"          # Shopify silent
    assert links.held_copies_language(held_row("a", shop=("Japanese",))) is None     # Shopify names another
    assert links.held_copies_language(held_row("a", shop=("English", "Japanese"))) is None
    assert links.held_copies_language(held_row("a", shop=None)) is None             # Shopify not read
    assert links.held_copies_language(held_row("a", held=("English", "Unknown"))) is None
    assert links.held_copies_language(held_row("a", held=())) is None
    assert links.held_copies_language(held_row("a", held=("Korean",), shop=())) is None
    assert links.held_copies_language(held_row("a", game="Pokemon")) is None
    assert links.held_copies_language(held_row("a", holds=False)) is None


def test_held_copies_rows_link_only_when_the_planner_finds_exactly_one_printing():
    products = [product("a", language=None), product("b", language=None)]
    inputs = (products, {"a": REFS, "b": [ref("OP07-029", "Japanese")]}, {}, [])
    chosen = links.held_copies_chosen([held_row("a"), held_row("b")])
    predicted = links.predict_language_links([held_row("a"), held_row("b")], inputs, chosen=chosen)
    assert predicted["a"]["link_status"] == "EXACTLY_ONE" and predicted["a"]["target"]["provider_id"] == "OP07-029"
    assert predicted["a"]["language"] == "English"
    assert predicted["b"]["link_status"] != "EXACTLY_ONE"     # no English printing: never linked
    # The existing Shopify-agrees apply is unchanged: these rows are not in it.
    assert links.predict_language_links([held_row("a")], inputs) == {}


def test_held_copies_apply_uses_its_own_rule_confirm_word_and_set(monkeypatch):
    import contextlib
    from types import SimpleNamespace
    connection = LanguageConnection()

    @contextlib.asynccontextmanager
    async def user_connection(*args, **kwargs):
        yield connection

    async def admin(_):
        return None

    async def rows(request, user):
        number = {cid: f"OP07-0{i + 10}" for i, cid in enumerate(IDS)}
        products = [{**product(cid, language=None), "card_number": number[cid]} for cid in IDS]
        refs = {cid: [{**ref(number[cid]), "card_number": number[cid]}] for cid in IDS}
        held = [held_row(IDS[0]), held_row(IDS[1], shop=("Japanese",)), held_row(IDS[2], held=("Korean",)),
                held_row(IDS[3])]
        return held, (products, refs, {}, []), True

    monkeypatch.setattr(links, "user_connection", user_connection)
    monkeypatch.setattr(links, "require_platform_admin", admin)
    monkeypatch.setattr(links, "language_rows", rows)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))
    payload = links.HeldLanguageApply(confirm="SET_LANGUAGE_FROM_HELD_COPIES_AND_LINK", catalogue_ids=IDS)
    result = asyncio.run(links.library_links_held_language_apply(payload, request, SimpleNamespace(user_id="u")))
    status = {row["catalogue_id"]: row["status"] for row in result["results"]}
    assert status[IDS[0]] == status[IDS[3]] == "LANGUAGE_SET_AND_LINKED"
    assert status[IDS[1]] == status[IDS[2]] == "SKIPPED"
    assert {evidence["rule"] for _, _, evidence in connection.languages} == {links.HELD_RULE}
    with pytest.raises(ValidationError):
        links.HeldLanguageApply(confirm="SET_LANGUAGE_AND_LINK", catalogue_ids=[IDS[0]])
