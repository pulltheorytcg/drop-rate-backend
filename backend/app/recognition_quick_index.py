"""Instant guess from the whole stored picture index (package 24-D, part 1).

The quick match used to compare a photo with the newest 10,000 VERIFIED
reference rows only. The stored picture index
(``tcg.recognition_provider_reference_fingerprints``) now holds tens of
thousands of reference pictures across games and languages, so the quick
match searches all of it.

Why an in-process copy and not a query per photo: the comparison is a Hamming
distance between 256-bit fingerprints, which no ordinary database index can
answer, so a query per photo would read the whole table every time. Instead
each API process keeps one compact copy of the fingerprints:

* built lazily, by the first quick match after a start, in keyset pages of
  ``PAGE_ROWS`` read through an index on (fingerprint_version, updated_at, id)
  (``tcg.recognition_quick_index_page``);
* refreshed on a version stamp, the (updated_at, id) of the newest row seen:
  at most once every ``REFRESH_SECONDS`` one page query asks for rows after the
  stamp, so new and changed fingerprints arrive without a rebuild;
* memory-bounded: at most ``max_rows`` cards (setting) and ``MAX_HASHES_PER_ROW``
  fingerprints of 32 bytes each, plus 56 bytes of bookkeeping per card. With
  the default 100,000 cards and the usual 8 fingerprints that is about 31 MB;
  the hard ceiling is 57 MB. A table larger than the cap is searched in part
  and the answer says so (``STORED_INDEX_PARTIAL``);
* per process: several workers each build their own copy and none depends on
  another. A worker without a copy yet answers "warming" and the scan goes on.

A warm quick match therefore runs **no** fingerprint query at all, and exactly
one primary-key lookup of at most ``DETAIL_MAX_IDS`` cards for the name, number,
set and picture it shows.

Nothing here decides a card's identity. The guess is display-only: never
selectable, never added, replaced by the full reading. Only our own reference
data is read; nothing here sees, stores or measures an outside helper's answer.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import numpy as np

from .recognition_games import SYSTEM_BY_GAME, collector_key
from .reference_applicability import is_digital_pocket
from .recognition_reference_index import FINGERPRINT_VERSION

logger = logging.getLogger(__name__)

HASH_BITS = 256
HASH_BYTES = 32
MAX_HASHES_PER_ROW = 16            # the table's own check constraint
PAGE_ROWS = 2_000                  # one page query never returns more
REFRESH_SECONDS = 60.0             # at most one stamp check a minute
REFRESH_MAX_PAGES = 10             # a refresh reads at most 20,000 changed rows
# A batch of the index job commits rows whose updated_at is a little older
# than rows another connection already committed; re-reading this window on
# every refresh means none is missed. Rows already held are skipped by version.
REFRESH_OVERLAP = timedelta(minutes=10)
BUILD_WAIT_SECONDS = 2.0           # how long one request waits for the first build
FAILURE_BACKOFF_SECONDS = 300.0    # e.g. the migration is not applied yet
DETAIL_MAX_IDS = 3                 # the guess and up to two runners-up
RUNNERS_UP = 2
DEFAULT_MAX_ROWS = 100_000
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
ZERO_ID = UUID(int=0)

SOURCE_STORED_INDEX = "STORED_PICTURE_INDEX"
SOURCE_VERIFIED = "VERIFIED_REFERENCES"
SCOPE_FULL = "FULL_STORED_INDEX"
SCOPE_PARTIAL = "STORED_INDEX_PARTIAL"

PAGE_SQL = "select * from tcg.recognition_quick_index_page($1,$2,$3)"
CARDS_SQL = "select * from tcg.recognition_quick_index_cards($1::uuid[])"

FetchPage = Callable[[datetime, UUID, int], Awaitable[Sequence[Mapping[str, Any]]]]


def memory_bound_bytes(max_rows: int, hashes_per_row: int = MAX_HASHES_PER_ROW) -> int:
    """Upper bound of what one process holds for ``max_rows`` cards."""
    per_row = hashes_per_row * HASH_BYTES + 32 + 8 + 4 + 4 + 8   # hashes, id, group, version, count, offset
    return max(0, int(max_rows)) * per_row


def card_group(system_code: object, card_number: object, row_id: str) -> int:
    """Rows that are the same card (another language, provider or parallel
    under one collector number) share a group and never count as each other's
    runner-up; a card without a number is its own group."""
    number = collector_key(str(card_number or "").split("/")[0])
    key = f"{system_code}|{number}" if number else f"row|{row_id}"
    return int.from_bytes(hashlib.blake2b(key.encode(), digest_size=8).digest(), "big")


def _hash_bytes(values: Any) -> bytes:
    parts: list[bytes] = []
    for value in values or ():
        raw = getattr(value, "bytes", value)        # asyncpg.BitString or bytes
        if isinstance(raw, int):
            raw = raw.to_bytes(HASH_BYTES, "big")
        if isinstance(raw, (bytes, bytearray)) and len(raw) == HASH_BYTES:
            parts.append(bytes(raw))
    return b"".join(parts[:MAX_HASHES_PER_ROW])


def compact(rows: Sequence[Mapping[str, Any]]) -> dict[bytes, tuple[int, int, bytes]]:
    """Page rows as {row id: (card group, row version, fingerprints)}; rows without fingerprints are dropped."""
    out: dict[bytes, tuple[int, int, bytes]] = {}
    for row in rows:
        key = UUID(str(row["id"])).hex.encode()
        data = _hash_bytes(row.get("source_hashes"))
        if data:
            out[key] = (card_group(row.get("system_code"), row.get("card_number"), key.decode()),
                        int(row.get("version") or 1), data)
    return out


def _words(buffer: bytes) -> np.ndarray:
    """Fingerprints as four rows of 64-bit words (one column per fingerprint):
    each word row is contiguous, which makes the search about five times faster."""
    return np.ascontiguousarray(np.frombuffer(buffer, dtype=np.uint64).reshape(-1, 4).T)


class QuickIndex:
    """One immutable copy of the stored fingerprints."""

    __slots__ = ("hashes", "starts", "counts", "ids", "groups", "versions", "stamp", "truncated")

    def __init__(self, hashes, counts, ids, groups, versions, stamp, truncated):
        self.hashes = hashes                          # uint64 [4, H]
        self.counts = counts                          # int32  [N] fingerprints per card
        self.starts = (np.cumsum(counts) - counts).astype(np.int64)
        self.ids = ids                                # S32    [N] row id, hex
        self.groups = groups                          # uint64 [N]
        self.versions = versions                      # int32  [N]
        self.stamp = stamp                            # (updated_at, id) of the newest row seen
        self.truncated = truncated

    @property
    def rows(self) -> int:
        return int(self.ids.shape[0])

    @property
    def nbytes(self) -> int:
        return int(self.hashes.nbytes + self.counts.nbytes + self.starts.nbytes + self.ids.nbytes
                   + self.groups.nbytes + self.versions.nbytes)

    @classmethod
    def empty(cls) -> "QuickIndex":
        return cls(np.zeros((4, 0), np.uint64), np.zeros(0, np.int32), np.zeros(0, "S32"),
                   np.zeros(0, np.uint64), np.zeros(0, np.int32), (EPOCH, ZERO_ID), False)

    def merged(self, fresh: Mapping[bytes, tuple[int, int, bytes]], *, max_rows: int, stamp) -> "QuickIndex":
        """A new copy with the compacted rows added or replaced (never more than ``max_rows``)."""
        if self.rows and fresh:
            known = dict(zip(self.ids.tolist(), self.versions.tolist()))
            fresh = {key: item for key, item in fresh.items() if known.get(key) != item[1]}
        if not fresh:
            return QuickIndex(self.hashes, self.counts, self.ids, self.groups, self.versions, stamp, self.truncated)
        keep = ~np.isin(self.ids, np.array(list(fresh), dtype="S32")) if self.rows else np.zeros(0, bool)
        room = max(0, int(max_rows) - int(keep.sum()))
        truncated = self.truncated or len(fresh) > room
        added = list(fresh.items())[:room]
        hashes = np.ascontiguousarray(np.concatenate([
            self.hashes[:, np.repeat(keep, self.counts)],
            _words(b"".join(item[1][2] for item in added)) if added else np.zeros((4, 0), np.uint64),
        ], axis=1))
        return QuickIndex(
            hashes,
            np.concatenate([self.counts[keep], np.array([len(item[1][2]) // HASH_BYTES for item in added], np.int32)]),
            np.concatenate([self.ids[keep], np.array([item[0] for item in added], dtype="S32")]),
            np.concatenate([self.groups[keep], np.array([item[1][0] for item in added], np.uint64)]),
            np.concatenate([self.versions[keep], np.array([item[1][1] for item in added], np.int32)]),
            stamp, truncated,
        )

    def search(self, source_hashes: Sequence[int]) -> dict[str, Any] | None:
        """Exact nearest pictures: the best card, the best card of another
        group (the runner-up the margin is measured against) and the next
        cards to show. Same measure as ``recognition_images.hash_similarity``."""
        if not self.rows or not source_hashes:
            return None
        query = _words(b"".join(int(value).to_bytes(HASH_BYTES, "big") for value in source_hashes)).T
        total = self.hashes.shape[1]
        scratch, bits = np.empty(total, np.uint64), np.empty(total, np.uint8)
        distance, best = np.empty(total, np.uint16), np.full(total, HASH_BITS, np.uint16)
        for words in query:
            distance[:] = 0
            for column in range(4):
                np.bitwise_xor(self.hashes[column], words[column], out=scratch)
                np.bitwise_count(scratch, out=bits)
                np.add(distance, bits, out=distance)
            np.minimum(best, distance, out=best)
        per_card = np.minimum.reduceat(best, self.starts)
        # The 64 nearest, in a stable order (distance, then row id) so equal
        # pictures rank the same every time.
        nearest = np.argpartition(per_card, min(63, self.rows - 1))[:64]
        nearest = nearest[np.lexsort((self.ids[nearest], per_card[nearest]))]
        top = int(nearest[0])
        other = self.groups != self.groups[top]
        runner_distance = int(per_card[other].min()) if bool(other.any()) else None
        shown, seen = [], {int(self.groups[top])}
        for position in nearest[1:].tolist():
            group = int(self.groups[position])
            if group in seen:
                continue
            seen.add(group)
            shown.append((self.ids[position].decode(), similarity_of(int(per_card[position]))))
            if len(shown) >= RUNNERS_UP:
                break
        return {
            "id": self.ids[top].decode(),
            "similarity": similarity_of(int(per_card[top])),
            "runner_up_similarity": None if runner_distance is None else similarity_of(runner_distance),
            "runners_up": shown,
            "rows": self.rows,
            "scope": SCOPE_PARTIAL if self.truncated else SCOPE_FULL,
        }


def similarity_of(hamming: int) -> float:
    return round(1.0 - hamming / HASH_BITS, 5)


def decide(found: Mapping[str, Any] | None, *, min_similarity: float, min_margin: float) -> str:
    """The same three answers as ``recognition_speed.quick_match_from_hints``."""
    if found is None:
        return "NO_REFERENCE_MATCH"
    if float(found["similarity"]) < min_similarity:
        return "TOP_MATCH_TOO_WEAK"
    if float(found["similarity"]) - float(found["runner_up_similarity"] or 0.0) < min_margin:
        return "NOT_UNIQUE"
    return "STRONG_UNIQUE_REFERENCE_MATCH"


class QuickIndexStore:
    """The process's copy and the single task that builds or refreshes it."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.index: QuickIndex | None = None
        self.checked_at = 0.0
        self.failed_until = 0.0
        self.page_queries = 0
        self._task: asyncio.Task | None = None

    def reset(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self.index, self._task = None, None
        self.checked_at = self.failed_until = 0.0
        self.page_queries = 0

    def _running(self) -> asyncio.Task | None:
        task = self._task
        if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
            return None
        return task

    async def _load(self, fetch_page: FetchPage, max_rows: int) -> None:
        current = self.index
        if current is None:
            index, cursor, pages = QuickIndex.empty(), (EPOCH, ZERO_ID), math.ceil(max(1, max_rows) / PAGE_ROWS) + 1
        else:
            index, cursor, pages = current, (current.stamp[0] - REFRESH_OVERLAP, ZERO_ID), REFRESH_MAX_PAGES
        stamp, truncated = index.stamp, False
        fresh: dict[bytes, tuple[int, int, bytes]] = {}
        for _ in range(pages):
            self.page_queries += 1
            rows = list(await fetch_page(cursor[0], cursor[1], PAGE_ROWS))
            if rows:
                cursor = (rows[-1]["updated_at"], UUID(str(rows[-1]["id"])))
                stamp = max(stamp, cursor)
                fresh.update(compact(rows))
            if len(rows) < PAGE_ROWS:
                break
            if current is None and len(fresh) >= max_rows:
                truncated = True      # more rows exist than this process may hold
                break
        index = index.merged(fresh, max_rows=max_rows, stamp=stamp)
        if truncated and not index.truncated:
            index = QuickIndex(index.hashes, index.counts, index.ids, index.groups, index.versions, stamp, True)
        self.index = index
        self.checked_at = self.clock()

    async def _guarded(self, fetch_page: FetchPage, max_rows: int) -> None:
        try:
            await self._load(fetch_page, max_rows)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the guess is optional; the scan goes on
            self.failed_until = self.clock() + FAILURE_BACKOFF_SECONDS
            self.checked_at = self.clock()
            logger.warning("RECOGNITION_QUICK_INDEX_UNAVAILABLE type=%s sqlstate=%s",
                           type(exc).__name__, getattr(exc, "sqlstate", None))

    async def get(self, fetch_page: FetchPage, *, max_rows: int = DEFAULT_MAX_ROWS,
                  wait_seconds: float = BUILD_WAIT_SECONDS) -> tuple[QuickIndex | None, str | None]:
        """The current copy, or (None, why). Never raises."""
        now = self.clock()
        task = self._running()
        if self.index is not None:
            if task is None and now - self.checked_at >= REFRESH_SECONDS and now >= self.failed_until:
                self.checked_at = now
                self._task = asyncio.ensure_future(self._guarded(fetch_page, max_rows))
            return self.index, None
        if task is None:
            if now < self.failed_until:
                return None, "INDEX_UNAVAILABLE"
            task = self._task = asyncio.ensure_future(self._guarded(fetch_page, max_rows))
        done, _ = await asyncio.wait({task}, timeout=max(0.0, wait_seconds))
        if not done:
            return None, "INDEX_WARMING"
        return (self.index, None) if self.index is not None else (None, "INDEX_UNAVAILABLE")


STORE = QuickIndexStore()


# --- What the seller was shown, kept until the full reading ends ---------------
# The quick-match request and the full scan of one photo are separate requests.
# The guess is remembered here (per signed-in user and photo, in this process,
# for a few minutes) so the scan can record whether it agreed with the final
# first candidate. With several workers the scan may land on another process:
# it then records that it does not know, never a made-up answer.
GUESS_TTL_SECONDS = 600.0
GUESS_MAX_ENTRIES = 512
_GUESSES: OrderedDict[tuple, tuple[float, dict[str, Any]]] = OrderedDict()


def reset_guesses() -> None:
    _GUESSES.clear()


def remember_guess(key: tuple, record: Mapping[str, Any]) -> None:
    _GUESSES[key] = (time.monotonic() + GUESS_TTL_SECONDS, dict(record))
    _GUESSES.move_to_end(key)
    while len(_GUESSES) > GUESS_MAX_ENTRIES:
        _GUESSES.popitem(last=False)


def recall_guess(key: tuple) -> dict[str, Any] | None:
    entry = _GUESSES.get(key)
    if entry is None:
        return None
    if entry[0] <= time.monotonic():
        _GUESSES.pop(key, None)
        return None
    return dict(entry[1])


def guess_record(*, reason: str, source: str | None, match: Mapping[str, Any] | None = None,
                 found: Mapping[str, Any] | None = None) -> dict[str, Any]:
    record: dict[str, Any] = {"offered": match is not None, "reason": reason, "source": source}
    if found is not None:
        record.update(similarity=found.get("similarity"), runner_up_similarity=found.get("runner_up_similarity"),
                      scope=found.get("scope"), index_rows=found.get("rows"))
    if match is not None:
        snapshot = match.get("candidate_snapshot") or {}
        reference = match.get("reference") or {}
        record.update(similarity=match.get("similarity"), runner_up_similarity=match.get("runner_up_similarity"))
        record["guess"] = {
            "catalogue_id": str(match["catalogue_id"]) if match.get("catalogue_id") else None,
            "provider": reference.get("provider"), "provider_id": reference.get("provider_id"),
            "system_code": match.get("system_code"), "language": snapshot.get("language"),
            "card_number": snapshot.get("card_number"),
        }
    return record


def guess_agreement(record: Mapping[str, Any] | None, first: Mapping[str, Any] | None) -> dict[str, Any]:
    """What goes into a run's provider_evidence: was a guess shown, and did
    the final first candidate turn out to be that card (our own data only)."""
    if record is None:
        return {"served": None}
    out: dict[str, Any] = {"served": True, **{key: value for key, value in record.items() if key != "guess"}}
    guess = record.get("guess")
    if not guess:
        return out
    out["guess"] = dict(guess)
    if first is None:
        out.update(final_first=None, same_card=False, same_printing=False)
        return out
    snapshot = first.get("candidate_snapshot") or {}
    number = snapshot.get("card_number") or snapshot.get("base_card_id")
    final = {
        "catalogue_id": str(first["catalogue_id"]) if first.get("catalogue_id") else None,
        "provider": first.get("provider"), "provider_id": first.get("provider_id"),
        "system_code": first.get("system_code"),
        "language": first.get("provider_language") or snapshot.get("language"),
        "card_number": number,
    }
    out["final_first"] = final

    def number_key(value: object) -> str:
        return collector_key(str(value or "").split("/")[0])

    same_catalogue = bool(guess.get("catalogue_id")) and guess.get("catalogue_id") == final["catalogue_id"]
    same_reference = (bool(guess.get("provider_id")) and guess.get("provider_id") == final["provider_id"]
                      and str(guess.get("provider") or "").casefold() == str(final["provider"] or "").casefold())
    same_number = (bool(number_key(guess.get("card_number")))
                   and number_key(guess.get("card_number")) == number_key(number)
                   and guess.get("system_code") == final["system_code"])
    out["same_card"] = bool(same_catalogue or same_reference or same_number)
    # Exact printing is only claimed where both sides name the same row.
    if guess.get("catalogue_id") and final["catalogue_id"]:
        out["same_printing"] = same_catalogue
    elif guess.get("provider_id") and final["provider_id"]:
        out["same_printing"] = same_reference
    else:
        out["same_printing"] = None
    return out


GAME_BY_SYSTEM = {system: game for game, system in SYSTEM_BY_GAME.items()}


def _shown(card: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "game": GAME_BY_SYSTEM.get(str(card.get("system_code") or "")), "name": card.get("name"),
        "set_name": card.get("set_name"), "card_number": card.get("card_number"),
        "rarity": card.get("rarity"), "language": card.get("language"),
        "image_url": card.get("image_url"), "product_type": "CARD",
    }


def _usable(card: Mapping[str, Any] | None) -> bool:
    return bool(card) and bool(card.get("current")) and not is_digital_pocket(
        card.get("provider"), card.get("system_code"), card.get("language"),
        card.get("set_id"), card.get("set_name"))


async def stored_guess(db: Callable[[], Any], background_db: Callable[[], Any], source_hashes: Sequence[int], *,
                       min_similarity: float, min_margin: float, max_rows: int = DEFAULT_MAX_ROWS,
                       store: QuickIndexStore | None = None) -> dict[str, Any]:
    """The instant guess from the stored index: {"match", "reason", "found"}.

    ``db`` is this photo's limited connection factory (one short lookup of the
    shown cards); ``background_db`` is used by the build or refresh task, which
    may outlive the request. A missing or warming copy is a reason, never an
    error.
    """
    store = store or STORE

    async def fetch_page(after_updated_at: datetime, after_id: UUID, limit: int):
        async with background_db() as connection:
            return await connection.fetch(PAGE_SQL, after_updated_at, after_id, min(int(limit), PAGE_ROWS))

    index, why = await store.get(fetch_page, max_rows=max_rows)
    if index is None:
        return {"match": None, "reason": why, "found": None}
    found = await asyncio.to_thread(index.search, tuple(source_hashes))
    reason = decide(found, min_similarity=min_similarity, min_margin=min_margin)
    if reason != "STRONG_UNIQUE_REFERENCE_MATCH":
        return {"match": None, "reason": reason, "found": found}
    try:
        async with db() as connection:
            cards = await read_cards(connection, [found["id"], *(item[0] for item in found["runners_up"])])
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - optional; the scan goes on
        logger.warning("RECOGNITION_QUICK_INDEX_CARDS_FAILED type=%s", type(exc).__name__)
        return {"match": None, "reason": "INDEX_UNAVAILABLE", "found": found}
    top = cards.get(found["id"])
    if not _usable(top):
        return {"match": None, "reason": "REFERENCE_ROW_UNAVAILABLE", "found": found}
    match = {
        "source": SOURCE_STORED_INDEX,
        "catalogue_id": None,
        "reference": {"provider": top["provider"], "provider_id": top["provider_id"],
                      "system_code": top["system_code"], "language": top["language"]},
        "similarity": found["similarity"],
        "runner_up_similarity": found["runner_up_similarity"],
        "system_code": top["system_code"],
        "certainty": "QUICK_GUESS",
        "runner_up_scope": found["scope"],
        "image_url": top.get("image_url"),
        "candidate_snapshot": _shown(top),
        "runners_up": [
            {**_shown(cards[row_id]), "similarity": similarity}
            for row_id, similarity in found["runners_up"] if _usable(cards.get(row_id))
        ],
    }
    return {"match": match, "reason": reason, "found": found}


async def read_cards(connection, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Name, number, set and picture of at most DETAIL_MAX_IDS index rows (primary-key lookup)."""
    wanted = [UUID(value) for value in list(ids)[:DETAIL_MAX_IDS]]
    if not wanted:
        return {}
    rows = await connection.fetch(CARDS_SQL, wanted)
    return {UUID(str(row["id"])).hex: dict(row) for row in rows}


__all__ = [
    "FINGERPRINT_VERSION", "QuickIndex", "QuickIndexStore", "STORE", "PAGE_SQL", "CARDS_SQL", "PAGE_ROWS",
    "decide", "guess_agreement", "guess_record", "memory_bound_bytes", "read_cards", "recall_guess",
    "remember_guess", "reset_guesses", "stored_guess",
]
