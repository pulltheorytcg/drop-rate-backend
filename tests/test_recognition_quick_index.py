"""Package 24-D part 1: the instant guess searches the whole stored picture index.

No network, no database, no AI provider and no sleeps: the fingerprints table
is a list of rows served in keyset pages by a counting fake, time is a fake
clock, and the scan runs through the in-memory recorder of the Magic
end-to-end test.
"""
from __future__ import annotations

import asyncio
import random
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from app import recognition, recognition_quick_index as qi, recognition_speed
from app.recognition_images import decode_image_data_url, hash_similarity
from app.settings import Settings

from test_recognition_magic_scan_end_to_end import photo, scanner  # noqa: F401  (fixture)
from test_recognition_scan_speed import _quick_request, base_env, scanner_user

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = (ROOT / "database/migrations/20261204200000_recognition_quick_index.sql").read_text()
T0 = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
MASK = (1 << 256) - 1


@pytest.fixture(autouse=True)
def clean_state():
    qi.STORE.reset(); qi.reset_guesses(); recognition_speed.reset_shared_hints()
    recognition_speed._IN_FLIGHT.clear()
    yield
    qi.STORE.reset(); qi.reset_guesses(); recognition_speed.reset_shared_hints()


def flip(value: int, bits: int, seed: int = 1) -> int:
    """The same fingerprint with exactly ``bits`` bits changed."""
    for position in random.Random(seed).sample(range(256), bits):
        value ^= 1 << position
    return value


def row(n: int, hashes, *, system="ONE_PIECE_CARD_GAME", number=None, version=1, at=None):
    return {"id": UUID(int=n), "system_code": system, "card_number": f"OP01-{n:03d}" if number is None else number,
            "source_hashes": [value.to_bytes(32, "big") for value in hashes],
            "updated_at": at or T0 + timedelta(seconds=n), "version": version}


class Table:
    """The fingerprints table behind tcg.recognition_quick_index_page."""

    def __init__(self, rows=()):
        self.rows, self.calls, self.fail = list(rows), [], None

    async def page(self, after_at, after_id, limit):
        self.calls.append((after_at, after_id, limit))
        if self.fail:
            raise self.fail
        ordered = sorted(self.rows, key=lambda item: (item["updated_at"], item["id"]))
        return [item for item in ordered if (item["updated_at"], item["id"]) > (after_at, after_id)][:limit]


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now


def random_rows(count, seed=7, per_row=8):
    rng = random.Random(seed)
    return [row(n, [rng.getrandbits(256) for _ in range(per_row)]) for n in range(1, count + 1)]


async def built(rows, *, max_rows=qi.DEFAULT_MAX_ROWS, clock=None):
    table, store = Table(rows), qi.QuickIndexStore(clock or Clock())
    index, why = await store.get(table.page, max_rows=max_rows)
    assert why is None
    return index, table, store


# --- 1. The search is exact --------------------------------------------------

@pytest.mark.asyncio
async def test_the_search_agrees_with_the_scan_similarity_measure_for_every_row():
    rng = random.Random(3)
    rows = random_rows(300)
    source = tuple(rng.getrandbits(256) for _ in range(8))
    index, _, _ = await built(rows)
    expected = sorted(((hash_similarity(source, tuple(int.from_bytes(h, "big") for h in item["source_hashes"])),
                        item["id"].hex) for item in rows), key=lambda pair: (-pair[0], pair[1]))
    found = index.search(source)
    assert (found["similarity"], found["id"]) == expected[0]
    assert found["runner_up_similarity"] == expected[1][0]
    assert found["runners_up"] == [(expected[1][1], expected[1][0]), (expected[2][1], expected[2][0])]
    assert found["rows"] == 300 and found["scope"] == qi.SCOPE_FULL


# --- 2. Thresholds: today's values, as constants and as settings --------------

def test_the_thresholds_are_todays_values_and_can_be_set(monkeypatch):
    base_env(monkeypatch)
    settings = Settings.from_env()
    assert (settings.recognition_quick_match_min_similarity_bps, settings.recognition_quick_match_min_margin_bps) \
        == (9400, 1000)
    assert recognition_speed.quick_match_thresholds(settings) == (
        recognition_speed.QUICK_MATCH_MIN_SIMILARITY, recognition_speed.QUICK_MATCH_MIN_MARGIN) == (0.94, 0.10)
    assert settings.recognition_quick_index_enabled is True and settings.recognition_quick_index_max_rows == 100_000
    monkeypatch.setenv("TCG_RECOGNITION_QUICK_MATCH_MIN_SIMILARITY_BPS", "9600")
    monkeypatch.setenv("TCG_RECOGNITION_QUICK_MATCH_MIN_MARGIN_BPS", "1500")
    monkeypatch.setenv("TCG_RECOGNITION_QUICK_INDEX_ENABLED", "false")
    monkeypatch.setenv("TCG_RECOGNITION_QUICK_INDEX_MAX_ROWS", "50000")
    changed = Settings.from_env()
    assert recognition_speed.quick_match_thresholds(changed) == (0.96, 0.15)
    assert (changed.recognition_quick_index_enabled, changed.recognition_quick_index_max_rows) == (False, 50_000)
    # A settings object from before this package keeps today's thresholds.
    assert recognition_speed.quick_match_thresholds(SimpleNamespace()) == (0.94, 0.10)


@pytest.mark.parametrize("name,value", [
    ("TCG_RECOGNITION_QUICK_MATCH_MIN_SIMILARITY_BPS", "8000"),     # would offer weak look-alikes
    ("TCG_RECOGNITION_QUICK_MATCH_MIN_SIMILARITY_BPS", "high"),
    ("TCG_RECOGNITION_QUICK_MATCH_MIN_MARGIN_BPS", "0"),            # would offer shared artwork
    ("TCG_RECOGNITION_QUICK_INDEX_ENABLED", "maybe"),
    ("TCG_RECOGNITION_QUICK_INDEX_MAX_ROWS", "5000000"),            # unbounded memory
])
def test_bad_threshold_and_size_settings_are_refused(monkeypatch, name, value):
    base_env(monkeypatch)
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=name):
        Settings.from_env()


@pytest.mark.asyncio
@pytest.mark.parametrize("top_bits,runner_bits,reason", [
    (15, 60, "STRONG_UNIQUE_REFERENCE_MATCH"),    # 0.94141 with the runner-up 0.76563
    (16, 60, "TOP_MATCH_TOO_WEAK"),               # 0.9375 is under 0.94
    (5, 31, "STRONG_UNIQUE_REFERENCE_MATCH"),     # margin 0.10156
    (5, 30, "NOT_UNIQUE"),                        # margin 0.09766
    (0, 0, "NOT_UNIQUE"),                         # two different cards with one picture
])
async def test_similarity_and_margin_boundaries(top_bits, runner_bits, reason):
    source = random.Random(11).getrandbits(256)
    rows = [row(1, [flip(source, top_bits, 1)]), row(2, [flip(source, runner_bits, 2)]),
            row(3, [source ^ MASK])]
    index, _, _ = await built(rows)
    found = index.search((source,))
    assert qi.decide(found, min_similarity=0.94, min_margin=0.10) == reason
    # Stricter settings refuse what today's values offer.
    if reason == "STRONG_UNIQUE_REFERENCE_MATCH" and top_bits == 15:
        assert qi.decide(found, min_similarity=0.96, min_margin=0.10) == "TOP_MATCH_TOO_WEAK"
    assert qi.decide(None, min_similarity=0.94, min_margin=0.10) == "NO_REFERENCE_MATCH"


@pytest.mark.asyncio
async def test_the_same_card_in_another_language_is_not_a_rival_but_another_number_is():
    source = random.Random(5).getrandbits(256)
    english, japanese = row(1, [flip(source, 4, 1)], number="OP01-016"), row(2, [flip(source, 9, 2)], number="op01-016")
    index, _, _ = await built([english, japanese, row(3, [source ^ MASK], number="OP01-017")])
    found = index.search((source,))
    assert found["id"] == UUID(int=1).hex and found["runner_up_similarity"] == 0.0
    assert qi.decide(found, min_similarity=0.94, min_margin=0.10) == "STRONG_UNIQUE_REFERENCE_MATCH"
    # The same picture under another collector number (a reprint): no guess.
    reprint = row(4, [flip(source, 6, 3)], number="OP05-119")
    again, _, _ = await built([english, japanese, reprint])
    assert qi.decide(again.search((source,)), min_similarity=0.94, min_margin=0.10) == "NOT_UNIQUE"
    # Another game never shares a group, and a card without a number is its own.
    assert qi.card_group("POKEMON_TCG", "16", "a") != qi.card_group("ONE_PIECE_CARD_GAME", "16", "a")
    assert qi.card_group("POKEMON_TCG", "058/102", "a") == qi.card_group("POKEMON_TCG", "58", "b")
    assert qi.card_group("ONE_PIECE_CARD_GAME", "", "a") != qi.card_group("ONE_PIECE_CARD_GAME", None, "b")


# --- 3. The bound: pages of at most PAGE_ROWS, nothing per warm request -------

@pytest.mark.asyncio
async def test_the_build_reads_keyset_pages_and_a_warm_search_reads_nothing(monkeypatch):
    monkeypatch.setattr(qi, "PAGE_ROWS", 50)
    rows = random_rows(120)
    clock = Clock()
    index, table, store = await built(rows, clock=clock)
    assert index.rows == 120
    # Three pages of at most 50, each starting after the last row of the one before.
    assert [call[2] for call in table.calls] == [50, 50, 50]
    assert table.calls[0][:2] == (qi.EPOCH, qi.ZERO_ID)
    assert table.calls[1][:2] == (rows[49]["updated_at"], rows[49]["id"])
    assert table.calls[2][:2] == (rows[99]["updated_at"], rows[99]["id"])
    # Warm: any number of quick matches inside the refresh interval run no page query.
    for _ in range(25):
        again, why = await store.get(table.page)
        assert again is index and why is None
    assert len(table.calls) == 3 and store.page_queries == 3


@pytest.mark.asyncio
async def test_a_refresh_is_one_stamp_query_a_minute_and_only_reads_what_changed(monkeypatch):
    monkeypatch.setattr(qi, "PAGE_ROWS", 50)
    # Fingerprinted an hour apart, so only the newest row is inside the commit-order overlap window.
    rows = [{**item, "updated_at": T0 - timedelta(hours=200 - n)} for n, item in enumerate(random_rows(120))]
    clock = Clock()
    index, table, store = await built(rows, clock=clock)
    table.calls.clear()
    clock.now += qi.REFRESH_SECONDS - 1
    await store.get(table.page)
    assert table.calls == [], "not yet a minute: no query"
    clock.now += 2
    for _ in range(10):                      # ten requests at once share one refresh
        current, _ = await store.get(table.page)
        assert current is index, "requests are answered from the copy they have; nobody waits"
    await store._task
    assert len(table.calls) == 1 and table.calls[0][2] == 50
    assert index.stamp == (rows[-1]["updated_at"], rows[-1]["id"])
    assert table.calls[0][0] == index.stamp[0] - qi.REFRESH_OVERLAP, "from the stamp, with the commit-order overlap"
    assert store.index.hashes is index.hashes, "nothing changed: the same arrays, no rebuild"

    # A re-fingerprinted card (version 2) and a new card arrive on the next refresh.
    changed = random.Random(99).getrandbits(256)
    table.rows[4] = row(5, [changed], version=2, at=T0 + timedelta(hours=1))
    table.rows.append(row(500, [changed ^ MASK], at=T0 + timedelta(hours=1, seconds=1)))
    clock.now += qi.REFRESH_SECONDS + 1
    table.calls.clear()
    await store.get(table.page); await store._task
    assert len(table.calls) == 1
    assert store.index.rows == 121
    assert store.index.search((changed,))["id"] == UUID(int=5).hex
    assert store.index.search((changed,))["similarity"] == 1.0
    assert store.index.stamp == (T0 + timedelta(hours=1, seconds=1), UUID(int=500))


@pytest.mark.asyncio
async def test_the_copy_never_holds_more_than_the_row_cap_and_says_when_it_is_partial(monkeypatch):
    monkeypatch.setattr(qi, "PAGE_ROWS", 50)
    index, table, _ = await built(random_rows(400, per_row=16), max_rows=100)
    assert index.rows == 100 and index.truncated is True
    assert len(table.calls) == 2, "stops reading at the cap instead of paging through the table"
    assert index.nbytes <= qi.memory_bound_bytes(100)
    assert index.search((1,))["scope"] == qi.SCOPE_PARTIAL
    # The documented ceiling for the default cap: 16 fingerprints of 32 bytes plus 56 bytes a card.
    assert qi.memory_bound_bytes(qi.DEFAULT_MAX_ROWS) == 100_000 * (16 * 32 + 56) < 60 * 1024 * 1024
    assert qi.memory_bound_bytes(250_000) < 150 * 1024 * 1024, "the largest value the setting accepts"


@pytest.mark.asyncio
async def test_rows_with_unreadable_fingerprints_are_left_out():
    good = random.Random(1).getrandbits(256)
    rows = [row(1, [good]), {**row(2, []), "source_hashes": None}, {**row(3, []), "source_hashes": [b"short"]}]
    index, _, _ = await built(rows)
    assert index.rows == 1 and index.search((good,))["runner_up_similarity"] is None


# --- 4. Lazy build: shared, never blocking for long, safe when the table is missing ----

@pytest.mark.asyncio
async def test_requests_arriving_together_share_one_build():
    table, store = Table(random_rows(30)), qi.QuickIndexStore(Clock())
    results = await asyncio.gather(*(store.get(table.page) for _ in range(8)))
    assert len(table.calls) == 1
    assert all(index is results[0][0] and why is None for index, why in results)


@pytest.mark.asyncio
async def test_a_request_does_not_wait_for_a_slow_build_and_the_build_still_finishes():
    table, store, release = Table(random_rows(30)), qi.QuickIndexStore(Clock()), asyncio.Event()

    async def slow(*args):
        await release.wait()
        return await table.page(*args)

    assert await store.get(slow, wait_seconds=0) == (None, "INDEX_WARMING")
    assert await store.get(slow, wait_seconds=0) == (None, "INDEX_WARMING")
    release.set()
    await store._task
    index, why = await store.get(slow, wait_seconds=0)
    assert why is None and index.rows == 30 and len(table.calls) == 1


@pytest.mark.asyncio
async def test_a_missing_function_is_a_reason_not_an_error_and_is_not_asked_again_for_five_minutes():
    clock = Clock()
    table, store = Table(random_rows(5)), qi.QuickIndexStore(clock)
    table.fail = RuntimeError("function tcg.recognition_quick_index_page does not exist")
    assert await store.get(table.page) == (None, "INDEX_UNAVAILABLE")
    for _ in range(5):
        assert await store.get(table.page) == (None, "INDEX_UNAVAILABLE")
    assert len(table.calls) == 1, "one attempt, then five minutes of silence"
    table.fail = None
    clock.now += qi.FAILURE_BACKOFF_SECONDS + 1
    index, why = await store.get(table.page)
    assert why is None and index.rows == 5


@pytest.mark.asyncio
async def test_a_failed_refresh_keeps_the_copy_it_has():
    clock = Clock()
    index, table, store = await built(random_rows(10), clock=clock)
    table.fail = RuntimeError("connection lost")
    clock.now += qi.REFRESH_SECONDS + 1
    await store.get(table.page); await store._task
    assert store.index is index
    assert (await store.get(table.page))[0] is index


# --- 5. The endpoint ---------------------------------------------------------

def card(n, name, number, *, image="https://images.example/card.png", current=True, provider="CardTrader",
         system="ONE_PIECE_CARD_GAME", language="English", set_id="OP01", set_name="Romance Dawn"):
    return {"id": UUID(int=n), "provider": provider, "system_code": system, "language": language,
            "provider_id": f"ref-{n}", "set_id": set_id, "set_name": set_name, "name": name,
            "card_number": number, "rarity": "Rare", "finish": None, "image_url": image, "current": current}


def stored(monkeypatch, rows, cards, *, hints=(), catalogue_row=None):
    """The stored index (pages + card lookup) and the verified rows behind one fake connection."""
    table = Table(rows)
    calls = {"cards": [], "hints": 0, "owner": 0, "catalogue": 0, "table": table}

    class Conn:
        async def fetch(self, sql, *args):
            if sql == qi.PAGE_SQL:
                return await table.page(*args)
            assert sql == qi.CARDS_SQL
            calls["cards"].append(list(args[0]))
            return [item for item in cards if item["id"] in args[0]]

        async def fetchrow(self, sql, *args):
            assert "from tcg.catalogue_products p" in sql
            calls["catalogue"] += 1
            return catalogue_row

    @asynccontextmanager
    async def connection(pool, user_id, request_id, **options):
        yield Conn()

    async def lookup(connection, hashes, **kwargs):
        calls["hints"] += 1
        return list(hints)

    async def owner(connection):
        calls["owner"] += 1
        return {"id": UUID(int=101), "role": "OWNER"}

    monkeypatch.setattr(recognition, "user_connection", connection)
    monkeypatch.setattr(recognition, "discover_reference_candidate_hints", lookup)
    monkeypatch.setattr(recognition, "_owner", owner)
    # The fixture's settings predate this package; production's Settings has these (defaults).
    fixture_settings = recognition.get_settings()
    monkeypatch.setattr(recognition, "get_settings", lambda: SimpleNamespace(**{
        "recognition_quick_index_enabled": True, "recognition_quick_index_max_rows": 100_000,
        **vars(fixture_settings)}))
    return calls


def photo_hashes(image):
    return decode_image_data_url(image, max_bytes=12_000_000).hashes


async def quick(store, image):
    return await recognition.recognition_quick_match(_quick_request(store, image), scanner_user())


@pytest.mark.asyncio
async def test_quick_match_offers_the_card_from_the_stored_index_with_picture_name_number_and_set(scanner, monkeypatch):  # noqa: F811
    image = photo()
    hashes = photo_hashes(image)
    rows = [row(1, hashes, number="OP01-016"), row(2, [flip(hashes[0], 70, 2)], number="OP01-017"),
            row(3, [flip(hashes[0], 90, 3)], number="OP01-018"), row(4, [flip(hashes[0], 110, 4)], number="OP01-019"),
            *[row(n, [random.Random(n).getrandbits(256)]) for n in range(10, 40)]]
    calls = stored(monkeypatch, rows, [card(1, "Nami", "OP01-016"), card(2, "Sanji", "OP01-017"),
                                       card(3, "Usopp", "OP01-018")])
    data = await quick(scanner.store, image)
    match = data["quick_match"]
    assert data["reason"] == "STRONG_UNIQUE_REFERENCE_MATCH" and data["final"] is False
    assert match["source"] == "STORED_PICTURE_INDEX" and match["runner_up_scope"] == "FULL_STORED_INDEX"
    assert match["candidate_snapshot"] == {
        "game": "One Piece", "name": "Nami", "set_name": "Romance Dawn", "card_number": "OP01-016",
        "rarity": "Rare", "language": "English", "image_url": "https://images.example/card.png", "product_type": "CARD"}
    assert match["image_url"] == "https://images.example/card.png" and match["similarity"] == 1.0
    assert [(item["name"], item["card_number"]) for item in match["runners_up"]] == [
        ("Sanji", "OP01-017"), ("Usopp", "OP01-018")], "at most two runners-up"
    # Display only: provisional, not a catalogue row, nothing to select or add.
    assert match["state"] == "QUICK_MATCH_CHECKING" and match["confirmed"] is False
    assert match["certainty"] == "QUICK_GUESS" and match["catalogue_id"] is None
    assert match["reference"] == {"provider": "CardTrader", "provider_id": "ref-1",
                                  "system_code": "ONE_PIECE_CARD_GAME", "language": "English"}
    # The bound, per request: one primary-key lookup of at most three cards...
    assert calls["cards"] == [[UUID(int=1), UUID(int=2), UUID(int=3)]]
    assert calls["hints"] == 0 and calls["catalogue"] == 0 and scanner.vision_calls == 0
    # ...and a second photo reads no fingerprint page at all.
    pages = len(calls["table"].calls)
    await quick(scanner.store, photo(shade=30))
    assert len(calls["table"].calls) == pages


@pytest.mark.asyncio
async def test_quick_match_offers_nothing_when_two_different_cards_share_the_picture(scanner, monkeypatch):  # noqa: F811
    image = photo()
    hashes = photo_hashes(image)
    calls = stored(monkeypatch, [row(1, hashes, number="OP01-016"), row(2, hashes, number="OP05-119")], [],
                   hints=[{"catalogue_id": UUID(int=9), "similarity": 0.99, "trust_level": "VERIFIED"}])
    assert await quick(scanner.store, image) == {"quick_match": None, "reason": "NOT_UNIQUE", "final": False}
    assert calls["cards"] == [] and calls["hints"] == 0, "the narrower verified window is not asked to overrule it"


@pytest.mark.asyncio
async def test_a_weak_stored_match_falls_back_to_the_verified_rows_exactly_as_before(scanner, monkeypatch):  # noqa: F811
    image = photo()
    verified = UUID(int=555)
    calls = stored(monkeypatch, random_rows(40), [],
                   hints=[{"catalogue_id": verified, "similarity": 0.98, "trust_level": "VERIFIED", "system_code": "POKEMON"}],
                   catalogue_row={"game": "Pokemon", "name": "Pikachu", "set_name": "Base", "card_number": "58/102",
                                  "variant": None, "rarity": "Common", "language": "English"})
    match = (await quick(scanner.store, image))["quick_match"]
    assert match["catalogue_id"] == str(verified) and match["source"] == "VERIFIED_REFERENCES"
    assert match["runner_up_scope"] == "RECENT_REFERENCE_WINDOW_ALL_GAMES"
    assert calls["hints"] == 1 and calls["catalogue"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("shown", [
    card(1, "Nami", "OP01-016", current=False),                       # the card's picture changed since
    card(1, "Pikachu", "1", provider="TCGdex", system="POKEMON_TCG",  # TCG Pocket: digital only
         set_id="A1", set_name="Genetic Apex"),
    None,                                                             # the row is gone
])
async def test_a_stale_digital_or_missing_reference_row_is_never_shown(scanner, monkeypatch, shown):  # noqa: F811
    from app.reference_applicability import POCKET_RELEASES
    if shown and shown["provider"] == "TCGdex":
        shown = {**shown, "set_id": next(iter(POCKET_RELEASES)), "set_name": next(iter(POCKET_RELEASES.values()))}
    image = photo()
    stored(monkeypatch, [row(1, photo_hashes(image), number="OP01-016")], [shown] if shown else [])
    assert await quick(scanner.store, image) == {
        "quick_match": None, "reason": "NO_REFERENCE_MATCH", "final": False}, \
        "no stored guess; the verified rows (none here) answer as before"


@pytest.mark.asyncio
async def test_with_the_stored_index_switched_off_no_page_is_read(scanner, monkeypatch):  # noqa: F811
    image = photo()
    calls = stored(monkeypatch, [row(1, photo_hashes(image), number="OP01-016")], [card(1, "Nami", "OP01-016")])
    defaults = recognition.get_settings()
    monkeypatch.setattr(recognition, "get_settings", lambda: SimpleNamespace(
        **{**vars(defaults), "recognition_quick_index_enabled": False}))
    assert (await quick(scanner.store, image))["reason"] == "NO_REFERENCE_MATCH"
    assert calls["table"].calls == [] and calls["hints"] == 1


@pytest.mark.asyncio
async def test_a_database_without_the_migration_still_answers_from_the_verified_rows(scanner, monkeypatch):  # noqa: F811
    calls = stored(monkeypatch, [], [], hints=[{"catalogue_id": UUID(int=5), "similarity": 0.99,
                                               "trust_level": "VERIFIED", "system_code": "POKEMON"}],
                   catalogue_row={"game": "Pokemon", "name": "Mew", "set_name": "x", "card_number": "1",
                                  "variant": None, "rarity": None, "language": "English"})
    calls["table"].fail = RuntimeError("undefined function")
    first = await quick(scanner.store, photo())
    second = await quick(scanner.store, photo(shade=40))
    assert first["quick_match"]["catalogue_id"] == str(UUID(int=5)) and second["quick_match"] is not None
    assert len(calls["table"].calls) == 1


# --- 6. The record: did the guess agree with the final first candidate --------

GUESS = {"offered": True, "reason": "STRONG_UNIQUE_REFERENCE_MATCH", "source": "STORED_PICTURE_INDEX",
         "similarity": 0.97, "runner_up_similarity": 0.7, "scope": "FULL_STORED_INDEX", "index_rows": 47_000,
         "guess": {"catalogue_id": None, "provider": "CardTrader", "provider_id": "ref-1",
                   "system_code": "ONE_PIECE_CARD_GAME", "language": "English", "card_number": "OP01-016"}}


def final(provider_id="ref-1", number="OP01-016", *, provider="cardtrader", system="ONE_PIECE_CARD_GAME",
          language="English", catalogue_id=None):
    return {"catalogue_id": catalogue_id, "provider": provider, "provider_id": provider_id, "system_code": system,
            "provider_language": language, "candidate_snapshot": {"card_number": number, "language": language}}


@pytest.mark.parametrize("first,same_card,same_printing", [
    (final(), True, True),                                              # the very row
    (final("ref-77", "OP01-016", language="Japanese"), True, False),    # same card, another printing
    (final(None, "op01-016", provider=None, catalogue_id=UUID(int=4)), True, None),  # catalogue row: printing unknown
    (final("ref-9", "OP01-017"), False, False),                         # another card
    (final("ref-1", "16", provider="TCGdex", system="POKEMON_TCG"), False, False),   # another game
    (None, False, False),                                               # the full reading found nothing
])
def test_the_record_says_whether_the_guess_was_the_first_candidate(first, same_card, same_printing):
    record = qi.guess_agreement(GUESS, first)
    assert record["served"] is True and record["offered"] is True
    assert (record["same_card"], record["same_printing"]) == (same_card, same_printing)
    assert record["similarity"] == 0.97 and record["index_rows"] == 47_000


def test_the_record_distinguishes_no_guess_from_not_known():
    assert qi.guess_agreement(None, final()) == {"served": None}, "another worker or an old client: unknown"
    nothing = qi.guess_agreement(qi.guess_record(reason="NOT_UNIQUE", source="STORED_PICTURE_INDEX",
                                                 found={"similarity": 0.99, "runner_up_similarity": 0.99,
                                                        "scope": "FULL_STORED_INDEX", "rows": 9}), final())
    assert nothing == {"served": True, "offered": False, "reason": "NOT_UNIQUE", "source": "STORED_PICTURE_INDEX",
                       "similarity": 0.99, "runner_up_similarity": 0.99, "scope": "FULL_STORED_INDEX", "index_rows": 9}
    verified = qi.guess_agreement(
        qi.guess_record(reason="x", source="VERIFIED_REFERENCES",
                        match={"catalogue_id": UUID(int=4), "similarity": 0.98, "system_code": "POKEMON_TCG",
                               "candidate_snapshot": {"card_number": "58/102", "language": "English"}}),
        final(None, "58/102", provider=None, system="POKEMON_TCG", catalogue_id=UUID(int=4)))
    assert verified["same_card"] is True and verified["same_printing"] is True


def test_remembered_guesses_are_per_user_bounded_and_expire(monkeypatch):
    now = {"t": 100.0}
    monkeypatch.setattr(qi.time, "monotonic", lambda: now["t"])
    qi.remember_guess(("user-a", "photo"), {"offered": False, "reason": "x", "source": None})
    assert qi.recall_guess(("user-a", "photo"))["reason"] == "x"
    assert qi.recall_guess(("user-b", "photo")) is None
    for n in range(qi.GUESS_MAX_ENTRIES + 10):
        qi.remember_guess(("user", n), {"offered": False})
    assert len(qi._GUESSES) == qi.GUESS_MAX_ENTRIES and qi.recall_guess(("user-a", "photo")) is None
    now["t"] += qi.GUESS_TTL_SECONDS + 1
    assert qi.recall_guess(("user", qi.GUESS_MAX_ENTRIES + 9)) is None


@pytest.mark.asyncio
async def test_a_scan_records_the_instant_guess_and_decides_exactly_as_without_one(scanner):  # noqa: F811
    image = photo()
    plain = await scanner.run(image)
    assert plain["run"]["provider_evidence"]["instant_guess"] == {"served": None}
    first = next(item for item in plain["candidates"] if not item["hard_rejected"])
    scanner.store.runs.clear(); scanner.store.candidates.clear()

    # A guess for another card was shown for this photo: the scan says so and changes nothing else.
    qi.remember_guess((UUID(int=11), decode_image_data_url(image, max_bytes=12_000_000).sha256), GUESS)
    guessed = await scanner.run(image)
    record = guessed["run"]["provider_evidence"]["instant_guess"]
    assert record["served"] is True and record["same_card"] is False and record["same_printing"] is False
    assert record["final_first"]["card_number"] == first["candidate_snapshot"].get("card_number")
    strip = lambda result: ({k: v for k, v in result["run"].items() if k not in {"id", "idempotency_key", "provider_evidence"}},  # noqa: E731
                            [(c["candidate_key"], c["score"], c["hard_rejected"]) for c in result["candidates"]])
    assert strip(guessed) == strip(plain)
    assert scanner.vision_calls == 2


# --- 7. The migration --------------------------------------------------------

def test_the_migration_is_additive_bounded_and_granted_to_the_api_only():
    sql = re.sub(r"--[^\n]*", "", MIGRATION).casefold()
    assert sql.strip().startswith("begin;") and sql.strip().endswith("commit;")
    for forbidden in ("drop ", "truncate", "delete ", "alter table", "disable row level security", "update tcg."):
        assert forbidden not in sql, forbidden
    # One index whose leading columns are the page function's filter and order.
    assert "on tcg.recognition_provider_reference_fingerprints( fingerprint_version,updated_at,id )" \
        in re.sub(r"\s+", " ", sql)
    page = sql[sql.index("function tcg.recognition_quick_index_page"):sql.index("function tcg.recognition_quick_index_cards")]
    assert f"limit least(greatest(coalesce(p_limit,{qi.PAGE_ROWS}),1),{qi.PAGE_ROWS})" in page
    assert "(rf.updated_at,rf.id) > (" in page and "order by rf.updated_at,rf.id" in page
    assert f"rf.fingerprint_version='{qi.FINGERPRINT_VERSION}'" in page
    cards = sql[sql.index("function tcg.recognition_quick_index_cards"):]
    assert "[1:8]" in cards and qi.DETAIL_MAX_IDS <= 8 and "rf.id=wanted.id" in cards
    assert sql.count("security definer") == 2 and sql.count("set search_path=pg_catalog") == 2
    # Only the ordered index scan is left to the planner (proved on PostgreSQL in
    # tests/recognition_quick_index_postgres.py: zero sequential scans).
    assert "set enable_seqscan=off" in page and "set enable_bitmapscan=off" in page and "set enable_seqscan=off" in cards
    assert sql.count("from public,anon,authenticated,service_role") == 2 and sql.count("to tcg_api") == 2


def test_the_module_reads_only_our_own_reference_data():
    source = (ROOT / "backend/app/recognition_quick_index.py").read_text().casefold()
    code = re.sub(r'""".*?"""', "", source, flags=re.S)
    assert "cardsight" not in code and "label_source" not in code
    assert code.count("tcg.") == 2, "exactly the two bounded functions"
