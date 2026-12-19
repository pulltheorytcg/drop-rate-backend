"""English display text for Japanese printings (migration 20261219190000), on real PostgreSQL.

* the migration applies twice; the two side tables are read by any signed-in user, written only by
  a platform admin, and never deleted from by the app role;
* the job's write keeps the library untouched (name, number, language, picture), writes only rows
  that differ (a second pass writes nothing), and skips a printing whose stored text has changed
  since its English name was read;
* the lookups return the English words for a library printing, for a catalogue card through its one
  verified link (none through two links), and for a set; a search on the Japanese text still finds
  the printing; two Japanese printings of one card stay two rows with their own pictures;
* a database check refuses Japanese script in an English field;
* English-name search (migration 20261219233000): the English name finds both Japanese printings of
  a card, the Japanese text still finds them, a catalogue card with two links is never matched, a
  stale display row (library text changed) matches nothing, and the trigram index exists.
"""
import asyncio
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "backend"))
from migration_statements import apply_like_the_gate  # noqa: E402
from app import english_display as ed  # noqa: E402

MIGRATION = ROOT / "database/migrations/20261219190000_reference_english_display.sql"
SEARCH_MIGRATION = ROOT / "database/migrations/20261219233000_reference_display_text_search.sql"
ADMIN = "00000000-0000-0000-0000-0000000000a1"
SELLER = "00000000-0000-0000-0000-0000000000b2"
OP, PKM = "ONE_PIECE_CARD_GAME", "POKEMON_TCG"

SCHEMA = f"""
create schema tcg;
create role tcg_api nologin nobypassrls; create role anon; create role authenticated;
grant usage on schema tcg to tcg_api;
create function tcg.current_user_id() returns uuid language sql stable
  as $$select nullif(current_setting('tcg.user_id',true),'')::uuid$$;
create function tcg.is_platform_admin() returns boolean language sql stable
  as $$select tcg.current_user_id()='{ADMIN}'::uuid$$;
create table tcg.reference_sets(provider text, system_code text, language text, set_id text, name text not null,
  release_date date, primary key(provider,system_code,language,set_id));
create table tcg.reference_cards(provider text, system_code text, language text, provider_id text, set_id text,
  name text not null, card_number text, number_key text, rarity text, image_url text, evidence jsonb default '{{}}',
  primary key(provider,system_code,language,provider_id));
create table tcg.catalogue_products(id uuid primary key, name text, set_name text, language text);
create table tcg.provider_catalogue_mappings(id serial primary key, catalogue_id uuid not null,
  system_code text not null, source_provider text not null, provider_entity_type text not null, provider_id text not null,
  provider_variant_key text not null default '', provider_language text not null default '', match_status text not null);
grant select on all tables in schema tcg to tcg_api;
insert into tcg.reference_sets values
 ('Punk Records','{OP}','Japanese','550101','ブースターパック ROMANCE DAWN【OP-01】'),
 ('Punk Records','{OP}','English','569101','BOOSTER PACK -ROMANCE DAWN- [OP-01]'),
 ('TCGdex','{PKM}','Japanese','SV9','バトルパートナーズ');
insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,number_key,rarity,image_url,evidence) values
 ('Punk Records','{OP}','Japanese','OP01-001','550101','ロロノア・ゾロ','OP01-001','OP01-001','L','https://img/jp/OP01-001.png','{{}}'),
 ('Punk Records','{OP}','Japanese','OP01-001_p1','550101','ロロノア・ゾロ','OP01-001','OP01-001','L','https://img/jp/OP01-001_p1.png','{{}}'),
 ('Punk Records','{OP}','Japanese','OP01-121','550101','限定ヤマト','OP01-121','OP01-121','SPカード','https://img/jp/OP01-121.png','{{}}'),
 ('Punk Records','{OP}','English','OP01-001','569101','Roronoa Zoro','OP01-001','OP01-001','L','https://img/en/OP01-001.png','{{}}'),
 ('Punk Records','{OP}','English','OP01-001_p1','569101','Roronoa Zoro','OP01-001','OP01-001','L','https://img/en/OP01-001_p1.png','{{}}'),
 ('TCGdex','{PKM}','Japanese','SV9-001','SV9','キャタピー','001/100','001','Common','https://img/jp/sv9-001.webp','{{"provider_local_id":"001"}}');
insert into tcg.catalogue_products values
 ('c0000000-0000-0000-0000-000000000001','ロロノア・ゾロ','ブースターパック ROMANCE DAWN【OP-01】','Japanese'),
 ('c0000000-0000-0000-0000-000000000002','ロロノア・ゾロ','ブースターパック ROMANCE DAWN【OP-01】','Japanese');
insert into tcg.provider_catalogue_mappings(catalogue_id,system_code,source_provider,provider_entity_type,provider_id,provider_language,match_status) values
 ('c0000000-0000-0000-0000-000000000001','{OP}','Punk Records','CARD_PRINTING','OP01-001','Japanese','VERIFIED'),
 ('c0000000-0000-0000-0000-000000000002','{OP}','Punk Records','CARD_PRINTING','OP01-001','Japanese','VERIFIED'),
 ('c0000000-0000-0000-0000-000000000002','{OP}','Punk Records','CARD_PRINTING','OP01-001_p1','Japanese','VERIFIED');
"""
CARD_COLUMNS = ("provider", "system_code", "language", "provider_id", "name_en", "name_basis", "source_name",
                "rarity_en", "rarity_basis", "source_rarity")
SET_COLUMNS = ("provider", "system_code", "language", "set_id", "name_en", "name_basis", "source_name")


async def as_user(db, user):
    await db.execute("set role tcg_api")
    await db.execute("select set_config('tcg.user_id',$1,false)", user)


async def main():
    dsn = os.environ["ENGLISH_DISPLAY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"localhost", "127.0.0.1"} and url.path == "/english_display_test"
    db = await asyncpg.connect(dsn)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute(SCHEMA)
        before = await db.fetch("select * from tcg.reference_cards order by provider_id,language")
        await apply_like_the_gate(db, MIGRATION.read_text(encoding="utf-8"))
        await apply_like_the_gate(db, MIGRATION.read_text(encoding="utf-8"))  # safe to apply twice
        for _ in range(2):
            await apply_like_the_gate(db, SEARCH_MIGRATION.read_text(encoding="utf-8"))
        assert await db.fetchval("select to_regclass('tcg.reference_display_text_name_en_trgm') is not null")

        await as_user(db, ADMIN)
        assert await db.fetchval(ed.TABLES_SQL)
        cards = [dict(row) for row in await db.fetch(ed.CARDS_SQL)]
        sets = [dict(row) for row in await db.fetch(ed.SETS_SQL)]
        english = [dict(row) for row in await db.fetch(ed.ENGLISH_CARDS_SQL, sorted(ed.BANDAI_TWIN_SYSTEMS))]
        english_sets = [dict(row) for row in await db.fetch(ed.ENGLISH_SETS_SQL, sorted(ed.BANDAI_TWIN_SYSTEMS))]
        assert {card["language"] for card in cards} == {"Japanese"} and len(cards) == 4
        plan = ed.build_plan(cards, sets, english, english_sets)
        card_rows, set_rows = ed.changes(plan, {}, {})
        assert {row["provider_id"] for row in card_rows} == {"OP01-001", "OP01-001_p1", "OP01-121", "SV9-001"}

        async def write():
            a = await db.fetch(ed.WRITE_CARDS_SQL, *[[row[c] for row in card_rows] for c in CARD_COLUMNS], ed.RULE)
            b = await db.fetch(ed.WRITE_SETS_SQL, *[[row[c] for row in set_rows] for c in SET_COLUMNS], ed.RULE)
            return len(a), len(b)

        assert await write() == (4, 2)
        assert await write() == (0, 0)                      # duplicate / retry: nothing rewritten
        stored = {row["provider_id"]: dict(row) for row in await db.fetch(ed.STORED_SQL)}
        assert stored["OP01-001"]["name_en"] == "Roronoa Zoro" and stored["OP01-001_p1"]["name_en"] == "Roronoa Zoro"
        # No exact source and no reviewed row: the last fallback, set name + number, marked as such.
        assert stored["OP01-121"]["name_en"] == "Romance Dawn [OP-01] OP01-121" and stored["OP01-121"]["rarity_en"] == "SP Card"
        assert stored["OP01-121"]["name_basis"] == "UNIDENTIFIED_SET_AND_NUMBER"
        assert stored["SV9-001"]["name_en"] == "Caterpie"
        stored_sets = {row["set_id"]: row["name_en"] for row in await db.fetch(ed.STORED_SETS_SQL)}
        assert stored_sets == {"550101": "Romance Dawn [OP-01]", "SV9": "Battle Partners"}

        # A printing whose library text changed since the read is skipped, not overwritten.
        await db.execute("reset role")
        await db.execute("update tcg.reference_cards set name='キャタピー改' where provider_id='SV9-001'")
        await as_user(db, ADMIN)
        changed = [dict(row, name_en="Caterpie!", name_basis="X") for row in card_rows if row["provider_id"] == "SV9-001"]
        assert await db.fetch(ed.WRITE_CARDS_SQL, *[[row[c] for row in changed] for c in CARD_COLUMNS], ed.RULE) == []
        await db.execute("reset role")
        await db.execute("update tcg.reference_cards set name='キャタピー' where provider_id='SV9-001'")

        # The library itself is exactly as it was: same rows, names, numbers, languages, pictures.
        assert await db.fetch("select * from tcg.reference_cards order by provider_id,language") == before

        # A seller reads; a seller cannot write; nobody deletes through the app role.
        await as_user(db, SELLER)
        keys = [("Punk Records", OP, "Japanese", "OP01-001"), ("Punk Records", OP, "Japanese", "OP01-001_p1"),
                ("Punk Records", OP, "Japanese", "OP01-121"), ("Punk Records", OP, "English", "OP01-001")]
        found = {row["provider_id"]: dict(row) for row in await db.fetch(
            ed.LOOKUP_SQL, *[[key[i] for key in keys] for i in range(4)]) if row["language"] == "Japanese"}
        assert set(found) == {"OP01-001", "OP01-001_p1", "OP01-121"}        # two printings: two answers
        item = {"provider": "Punk Records", "system_code": OP, "language": "Japanese", "provider_id": "OP01-001_p1",
                "name": "ロロノア・ゾロ", "set_name": "ブースターパック ROMANCE DAWN【OP-01】", "rarity": "L",
                "image_url": "https://img/jp/OP01-001_p1.png"}
        out = ed.shown(item, found["OP01-001_p1"])
        assert (out["name"], out["set_name"], out["original_name"]) == ("Roronoa Zoro", "Romance Dawn [OP-01]", "ロロノア・ゾロ")
        assert out["image_url"] == "https://img/jp/OP01-001_p1.png" and out["language"] == "Japanese"
        no_name = ed.shown({**item, "provider_id": "OP01-121", "name": "限定ヤマト", "rarity": "SPカード"}, found["OP01-121"])
        assert no_name["name"] == "Romance Dawn [OP-01] OP01-121" and no_name["original_name"] == "限定ヤマト"
        assert no_name["rarity"] == "SP Card"

        linked = {row["catalogue_id"]: dict(row) for row in await db.fetch(
            ed.CATALOGUE_LOOKUP_SQL, ["c0000000-0000-0000-0000-000000000001", "c0000000-0000-0000-0000-000000000002"])}
        assert set(linked) == {"c0000000-0000-0000-0000-000000000001"}      # two links: never guessed
        assert linked["c0000000-0000-0000-0000-000000000001"]["name_en"] == "Roronoa Zoro"
        sets_found = await db.fetch(ed.SET_LOOKUP_SQL, ["TCGdex"], [PKM], ["Japanese"], ["SV9"])
        assert [row["name_en"] for row in sets_found] == ["Battle Partners"]

        # Japanese text is still what the library is searched by.
        hits = await db.fetch("select provider_id from tcg.reference_cards where name ilike '%ゾロ%' and language='Japanese' order by 1")
        assert [row["provider_id"] for row in hits] == ["OP01-001", "OP01-001_p1"]

        # English-name search finds both Japanese printings (two keys, never merged).
        def key(*parts):
            import hashlib
            return "r:" + hashlib.md5(chr(31).join(parts).encode()).hexdigest()
        zoro = await db.fetch(ed.SEARCH_KEYS_SQL, ["zoro"], ["%zoro%"], "zoro", 50)
        assert sorted(row["key"] for row in zoro) == sorted([key("Punk Records", OP, "Japanese", "OP01-001"),
                                                             key("Punk Records", OP, "Japanese", "OP01-001_p1")])
        assert not any(row["exact"] for row in zoro)
        exact = await db.fetch(ed.SEARCH_KEYS_SQL, ["Roronoa", "Zoro"], ["%Roronoa%", "%Zoro%"], "Roronoa Zoro", 50)
        assert len(exact) == 2 and all(row["exact"] for row in exact)
        # every term must hold: an English name plus the English set name works, a wrong set does not
        assert len(await db.fetch(ed.SEARCH_KEYS_SQL, ["zoro", "romance"], ["%zoro%", "%romance%"], "zoro romance", 50)) == 2
        assert await db.fetch(ed.SEARCH_KEYS_SQL, ["zoro", "battle"], ["%zoro%", "%battle%"], "zoro battle", 50) == []
        assert await db.fetch(ed.SEARCH_KEYS_SQL, ["%"], ["%\\%%"], "%", 50) == []      # a literal %, not a wildcard
        caterpie = await db.fetch(ed.SEARCH_KEYS_SQL, ["Caterpie"], ["%Caterpie%"], "caterpie", 50)
        assert [row["key"] for row in caterpie] == [key("TCGdex", PKM, "Japanese", "SV9-001")]
        ids = await db.fetch(ed.CATALOGUE_SEARCH_SQL, ["zoro"], ["%zoro%"], "zoro", 50)
        assert [str(row["catalogue_id"]) for row in ids] == ["c0000000-0000-0000-0000-000000000001"]  # two links: never
        library = await db.fetch("select c.provider_id from tcg.reference_cards c where c.language='Japanese' and ("
                                 "c.name ilike '%'||$1||'%' or " + ed.reference_match_sql("c", "'%'||$1||'%'")
                                 + ") order by 1", "zoro")
        assert [row["provider_id"] for row in library] == ["OP01-001", "OP01-001_p1"]
        # A display row read from other text (library text changed since) matches nothing.
        await db.execute("reset role")
        await db.execute("update tcg.reference_cards set name='キャタピー改' where provider_id='SV9-001'")
        await as_user(db, SELLER)
        assert await db.fetch(ed.SEARCH_KEYS_SQL, ["Caterpie"], ["%Caterpie%"], "caterpie", 50) == []
        assert await db.fetch("select 1 from tcg.reference_cards c where " + ed.reference_match_sql("c", "'%Caterpie%'")) == []
        await db.execute("reset role")
        await db.execute("update tcg.reference_cards set name='キャタピー' where provider_id='SV9-001'")
        await as_user(db, SELLER)

        for statement in (
            "insert into tcg.reference_display_text values('Punk Records','" + OP + "','Japanese','OP01-121','X','B','限定ヤマト',null,'B',null,'R')",
            "update tcg.reference_display_text set name_en='Hacked'",
            "delete from tcg.reference_display_text",
        ):
            try:
                result = await db.execute(statement)
            except (asyncpg.InsufficientPrivilegeError, asyncpg.UniqueViolationError):
                continue
            assert result in {"UPDATE 0"}, (statement, result)
        assert await db.fetchval("select count(*) from tcg.reference_display_text where name_en='Hacked'") == 0

        # Signed out: nothing is readable.
        await db.execute("select set_config('tcg.user_id','',false)")
        assert await db.fetchval("select count(*) from tcg.reference_display_text") == 0

        # The database itself refuses Japanese script, a blank, or an English-language row in an English field.
        await db.execute("reset role")
        for values in ("'ゾロ','B','x'", "' ','B','x'"):
            try:
                await db.execute(f"insert into tcg.reference_set_display_text values('TCGdex','{PKM}','Japanese','SV9x',{values},'R')")
            except (asyncpg.CheckViolationError, asyncpg.ForeignKeyViolationError) as exc:
                assert isinstance(exc, asyncpg.CheckViolationError), values
            else:
                raise AssertionError(values)
        try:
            await db.execute(f"insert into tcg.reference_display_text values('Punk Records','{OP}','English','OP01-001','Zoro','B','Roronoa Zoro',null,'B',null,'R')")
        except asyncpg.CheckViolationError:
            pass
        else:
            raise AssertionError("an English printing must never get a display row")

        # A printing removed from the library takes its display words with it.
        await db.execute("delete from tcg.reference_cards where provider_id='OP01-121'")
        assert await db.fetchval("select count(*) from tcg.reference_display_text where provider_id='OP01-121'") == 0
    finally:
        await db.close()
    print("english display postgres: ok")


if __name__ == "__main__":
    asyncio.run(main())
