"""CardSight as a live stopgap suggestion in the card scanner (owner decision 3 Dec 2026).

Read docs/CARDSIGHT_STOPGAP_20261203.md first. In short:

* **Off unless switched on.** ``TCG_CARDSIGHT_ENABLED=true`` and
  ``TCG_CARDSIGHT_API_KEY`` set, and migration 20261203090000 applied (label
  provenance must be recordable, ``provenance_ready``). Otherwise the scan is
  exactly as before: nothing is sent, nothing extra is stored or returned.
* **Only covered games** (``TCG_CARDSIGHT_GAMES``, default Pokemon, One Piece,
  Magic) and only card scans. Called after our AI reading has named the game,
  alongside our own evidence lookups.
* **Only the cropped card** is sent: the photo is re-encoded (all metadata,
  including location, dropped), cut to the card's shape in the centre of the
  frame and scaled down. No seller, owner, user or scan identifier is sent.
* **Mapped onto our catalogue.** CardSight's best card is matched to our own
  suggestions (same collector number, set total if both have one, name,
  language, and parallel), else to one reference-library printing with the
  existing lookup (``reference_library.reference_candidates``). Ambiguous or
  missing: no CardSight suggestion; our own suggestions as always.
* **Never auto-confirms.** It is shown first in the seller's review with its
  own label; the seller still chooses. Every existing review rule stays.
* **Short-lived only.** What is needed to show the suggestion (which of our
  candidates or which reference printing, and CardSight's confidence word)
  lives in this process's memory for at most ``TCG_CARDSIGHT_SUGGESTION_TTL_
  SECONDS`` (default 2 h, never more than 24 h), purged by a scheduled loop.
  CardSight's raw answer is dropped as soon as it is mapped. Nothing CardSight
  said is written to the database: not to recognition_candidates, not to
  provider_evidence, not to logs. The scan row only records that CardSight was
  consulted, whether a suggestion was shown and, when not, OUR reason code for
  not showing it (``provider_evidence.assist``, ``DROP_REASONS``). The reason
  code is also logged with the scan id. Never CardSight's name, number, set,
  parallel or confidence word.
* **Drop reasons are for debugging one scan, never for measuring CardSight.**
  CardSight's terms forbid using its results to train, test or measure a
  model, so there is no report, dashboard or count of these codes, and the
  ``assist`` marker is stripped from every training/evaluation copy
  (``recognition_label_policy.export_provider_evidence``).
* **Label provenance** of the seller's final answer is decided here
  (``decide_provenance``) and stored on ``tcg.recognition_feedback``; training
  and evaluation follow recognition_label_policy.py.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import time
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any, Awaitable, Callable
from uuid import UUID

from PIL import Image, ImageOps

from .cardsight import (
    EVENT_ALLOWANCE_EXHAUSTED,
    EVENT_OVERAGE_STARTED,
    EVENT_USAGE_UNKNOWN,
    EVENT_BREAKER_OPEN,
    PROVIDER,
    CardSightCard,
    CardSightConfig,
    CardSightOutcome,
    shared_client,
)
from .recognition_engine import _name_similarity
from .recognition_games import SYSTEM_BY_GAME, collector_key
from .recognition_label_policy import (
    CARDSIGHT_ACCEPTED,
    CARDSIGHT_CORRECTED_BY_SEARCH,
    CARDSIGHT_UNRESOLVED,
    OUR_MODEL_SUGGESTION,
    OUR_REJECTION,
    OUR_SEARCH,
)

log = logging.getLogger(__name__)

CARD_OBJECT_TYPES = frozenset({"CARD", "GRADED_CARD"})
LANGUAGE_BY_ISO = {"en": "English", "ja": "Japanese", "jp": "Japanese", "zh": "Chinese", "ko": "Korean",
                   "fr": "French", "de": "German", "it": "Italian", "es": "Spanish", "pt": "Portuguese"}
NAME_AGREEMENT = 0.85
CROP_MAX_SIDE = 1024
CARD_ASPECT = 63 / 88          # width / height of a standard trading card
CROP_MARGIN = 1.06             # a little room around the card
PURGE_LOOP_SECONDS = 600
PROVENANCE_CHECK_SECONDS = 600
PROVENANCE_RETRY_SECONDS = 60
BASE_VARIANTS = {"", "normal", "base", "standard", "regular", "non-foil", "nonfoil", "non foil", "none",
                 "base art"}
# Plain finish words. Our catalogue marks most ordinary One Piece and Pokemon
# holo cards "Foil" (One Piece) or "Holofoil" (Pokemon) (live data, 3 Dec 2026),
# so in those games they name the ordinary printing, not a parallel. Not in
# Magic, where the foil and non-foil printings share one collector number.
# "Reverse Holofoil" is never ordinary: reverse holo is its own Pokemon printing.
FOIL_WORDS = {"foil", "holofoil", "holo", "holo foil", "holographic", "holo rare"}
FOIL_IS_ORDINARY_GAMES = {"Pokemon", "One Piece"}
# A provider id (or variant) ending in _p1 / _r1 is a parallel or reprint printing
# (Bandai Official, Punk Records), whatever its text says.
PARALLEL_ID = re.compile(r"_[pr]\d+$", re.IGNORECASE)

# Why a CardSight answer was not shown (provider_evidence.assist.drop_reason).
# OUR codes only; never CardSight's content. Not for counting (see the docstring).
NO_CARD = "NO_CARD"                  # CardSight identified no card
LOW_CONFIDENCE = "LOW_CONFIDENCE"    # below our minimum confidence
INCOMPLETE = "INCOMPLETE"            # its card had no number or no name
NOT_ASKED = "NOT_ASKED"              # we did not send it (breaker, allowance, pacing, crop)
FAILED = "FAILED"                    # the call failed or ran past the scan's wait
NO_NUMBER_MATCH = "NO_NUMBER_MATCH"  # none of our printings has that collector number
NAME_MISMATCH = "NAME_MISMATCH"      # same number, but our names are not alike enough
LANGUAGE = "LANGUAGE"                # same number and name, other language only
PARALLEL = "PARALLEL"                # printing type disagrees (never substitute a parallel)
AMBIGUOUS = "AMBIGUOUS"              # more than one of our printings fits
NOT_COVERED = "NOT_COVERED"          # our reference library returned nothing for it
MAPPING_ERROR = "MAPPING_ERROR"      # our mapping raised
DROP_REASONS = frozenset({NO_CARD, LOW_CONFIDENCE, INCOMPLETE, NOT_ASKED, FAILED, NO_NUMBER_MATCH,
                          NAME_MISMATCH, LANGUAGE, PARALLEL, AMBIGUOUS, NOT_COVERED, MAPPING_ERROR})


# ---------------------------------------------------------------- capability
_provenance_capability: dict[str, Any] = {"value": None, "checked_at": 0.0}
_monotonic = time.monotonic

PROVENANCE_COLUMNS_SQL = """
select count(*) = 4 from information_schema.columns
where table_schema='tcg' and table_name='recognition_feedback'
  and column_name in ('label_provenance','assist_provider','engine_top_catalogue_id','engine_top_candidate_id')
"""


async def provenance_ready(connection) -> bool:
    """Whether migration 20261203090000 is applied (cached; fails closed).

    Positive answers are kept PROVENANCE_CHECK_SECONDS, negative ones
    PROVENANCE_RETRY_SECONDS, so applying the migration takes effect without a
    redeploy. Runs in a savepoint so a refused read cannot abort the caller.
    """
    now = _monotonic()
    cached = _provenance_capability["value"]
    ttl = PROVENANCE_CHECK_SECONDS if cached else PROVENANCE_RETRY_SECONDS
    if cached is not None and now - _provenance_capability["checked_at"] < ttl:
        return bool(cached)
    try:
        async with connection.transaction():
            value = bool(await connection.fetchval(PROVENANCE_COLUMNS_SQL))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - fail closed
        log.warning("RECOGNITION_PROVENANCE_CHECK_FAILED type=%s", type(exc).__name__)
        value = False
    _provenance_capability.update(value=value, checked_at=now)
    return value


def reset_provenance_capability(value: bool | None = None) -> None:
    """Tests only."""
    _provenance_capability.update(value=value, checked_at=_monotonic() if value is not None else 0.0)


# ---------------------------------------------------------------- the image
def cardsight_max_side() -> int:
    """TCG_CARDSIGHT_IMAGE_MAX_SIDE (default 1024, today's size). Raise only once CardSight
    confirms its API takes larger images; they may train on what we send."""
    try:
        from .settings import get_settings

        return int(getattr(get_settings(), "cardsight_image_max_side", CROP_MAX_SIDE))
    except Exception:  # noqa: BLE001 - settings unavailable (tests): today's size
        return CROP_MAX_SIDE


def crop_card_image(data: bytes) -> tuple[bytes, str]:
    """The card only: re-encoded JPEG, no metadata, centre card-shaped crop, <= 1024 px.

    The scanner frames one card in the middle of the photo; there is no card
    detector yet, so the crop is the largest card-shaped box in the centre with
    a small margin. Re-encoding drops EXIF (camera, time, location).
    """
    image = Image.open(io.BytesIO(data))
    image.load()
    image = ImageOps.exif_transpose(image)
    image = image.convert("RGB")
    width, height = image.size
    box_h = min(height, width / CARD_ASPECT)
    box_w = box_h * CARD_ASPECT
    box_w, box_h = min(width, box_w * CROP_MARGIN), min(height, box_h * CROP_MARGIN)
    left, top = (width - box_w) / 2, (height - box_h) / 2
    image = image.crop((round(left), round(top), round(left + box_w), round(top + box_h)))
    side = cardsight_max_side()
    image.thumbnail((side, side))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=88 if side <= CROP_MAX_SIDE else 92)  # no exif/icc passed: none written
    return out.getvalue(), "image/jpeg"


# ---------------------------------------------------------------- short-lived suggestions
@dataclass
class Suggestion:
    """What the review needs to show CardSight's suggestion. Memory only."""
    owner_id: str
    expires_at: float
    confidence: str
    candidate_key: str | None = None            # one of our own candidates
    catalogue_id: str | None = None
    provider_key: tuple[str, str, str, str] | None = None   # provider, system, language, provider_id
    reference: dict[str, Any] | None = None     # a reference printing to offer (display fields)


@dataclass
class SuggestionCache:
    clock: Callable[[], float] = time.monotonic
    max_entries: int = 5000
    entries: dict[str, Suggestion] = field(default_factory=dict)

    def put(self, run_id: Any, suggestion: Suggestion) -> None:
        self.purge()
        if len(self.entries) >= self.max_entries:
            oldest = min(self.entries, key=lambda key: self.entries[key].expires_at)
            self.entries.pop(oldest, None)
        self.entries[str(run_id)] = suggestion

    def get(self, run_id: Any, owner_id: Any) -> Suggestion | None:
        entry = self.entries.get(str(run_id))
        if entry is None:
            return None
        if entry.expires_at <= self.clock():
            self.entries.pop(str(run_id), None)
            return None
        if entry.owner_id != str(owner_id):
            return None
        return entry

    def purge(self) -> int:
        now = self.clock()
        expired = [key for key, entry in self.entries.items() if entry.expires_at <= now]
        for key in expired:
            self.entries.pop(key, None)
        return len(expired)


SUGGESTIONS = SuggestionCache()


async def run_suggestion_purge_loop(cache: SuggestionCache | None = None,
                                    interval: float = PURGE_LOOP_SECONDS) -> None:
    """Scheduled purge of expired CardSight suggestions (well inside 24 hours)."""
    cache = cache or SUGGESTIONS
    while True:
        try:
            removed = cache.purge()
            if removed:
                log.info("CARDSIGHT_SUGGESTIONS_PURGED count=%s", removed)
        except Exception as exc:  # noqa: BLE001 - background loop must keep running
            log.error("CARDSIGHT_SUGGESTIONS_PURGE_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(interval)


# ---------------------------------------------------------------- calling CardSight
def covered(observation: Any, config: CardSightConfig) -> bool:
    return (str(getattr(observation, "object_type", "")) in CARD_OBJECT_TYPES
            and str(getattr(observation, "game", "")) in config.games
            and SYSTEM_BY_GAME.get(str(getattr(observation, "game", ""))) is not None)


async def identify_for_scan(image_bytes: bytes, observation: Any, *, pool: Any = None,
                            actor_user_id: Any = None) -> CardSightOutcome | None:
    """Ask CardSight about this scan's card, or None when it must not be asked.

    Never raises (except cancellation): any problem is a FAILED/SKIPPED outcome.
    """
    config = CardSightConfig.from_env()
    if not config.active or not covered(observation, config):
        return None
    client = shared_client()
    if pool is not None and client.on_event is None:
        client.on_event = alert_callback(pool, actor_user_id)
    try:
        cropped, mime = await asyncio.to_thread(crop_card_image, image_bytes)
    except Exception as exc:  # noqa: BLE001
        log.warning("CARDSIGHT_CROP_FAILED type=%s", type(exc).__name__)
        return CardSightOutcome("SKIPPED", "CROP_FAILED")
    try:
        return await client.identify(cropped, mime, config, game=str(getattr(observation, "game", "") or ""))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - CardSight must never fail a scan
        log.error("CARDSIGHT_UNEXPECTED type=%s", type(exc).__name__)
        return CardSightOutcome("FAILED", "UNEXPECTED")


_LATE: set[asyncio.Task] = set()


def start_identify(image_bytes: bytes, observation: Any, *, pool: Any = None) -> asyncio.Task:
    """Start the CardSight call as its own task (kept referenced until it ends)."""
    task = asyncio.get_running_loop().create_task(identify_for_scan(image_bytes, observation, pool=pool))
    _LATE.add(task)
    task.add_done_callback(_LATE.discard)
    return task


async def await_identify(task: asyncio.Task | None, budget_seconds: float) -> CardSightOutcome | None:
    """The CardSight answer if it is ready within the budget; else cancel it. Never raises."""
    if task is None:
        return None
    try:
        return await asyncio.wait_for(asyncio.shield(task), max(budget_seconds, 0.0))
    except asyncio.TimeoutError:
        # Stop waiting, but let the call finish on its own (bounded by the
        # client's timeouts) so a slow CardSight still counts towards the
        # circuit breaker. Its answer is then simply dropped.
        log.warning("CARDSIGHT_IDENTIFY_FAILED reason=SCAN_BUDGET")
        return CardSightOutcome("FAILED", "SCAN_BUDGET")
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.error("CARDSIGHT_UNEXPECTED type=%s", type(exc).__name__)
        return CardSightOutcome("FAILED", "UNEXPECTED")


# ---------------------------------------------------------------- mapping
def _language(card: CardSightCard, observation: Any) -> str:
    language = LANGUAGE_BY_ISO.get(card.language_iso[:2]) if card.language_iso else None
    if language:
        return language
    observed = str(getattr(observation, "language", "") or "")
    return observed if observed and observed != "Unknown" else ""


def _number_parts(value: Any) -> tuple[str, str]:
    key = collector_key(value)
    parts = key.split(":/:", 1)
    return parts[0], (parts[1] if len(parts) > 1 else "")


def numbers_agree(left: Any, right: Any) -> bool:
    """Same collector number; when both carry a set total, the same set total."""
    l_num, l_total = _number_parts(left)
    r_num, r_total = _number_parts(right)
    if not l_num or l_num != r_num:
        return False
    return not l_total or not r_total or l_total == r_total


def _snapshot(candidate: dict[str, Any]) -> dict[str, Any]:
    snapshot = candidate.get("candidate_snapshot") or {}
    return snapshot if isinstance(snapshot, dict) else {}


def _fields(candidate: dict[str, Any]) -> dict[str, str]:
    snap = _snapshot(candidate)
    get = lambda *keys: next((str(v) for k in keys for v in (snap.get(k), candidate.get(k)) if v), "")  # noqa: E731
    parts = [part for part in (get("variant"), get("art_treatment"), get("finish")) if part.strip()]
    return {"name": get("name"), "number": get("card_number", "base_card_id", "number"),
            "language": get("language", "provider_language"),
            "variant": " ".join(parts).strip(), "parts": parts,
            "provider_id": str(candidate.get("provider_id") or snap.get("provider_id") or "")}


def _ordinary_words(game: str) -> set[str]:
    return BASE_VARIANTS | (FOIL_WORDS if game in FOIL_IS_ORDINARY_GAMES else set())


def _is_base(variant: Any, game: str = "", provider_id: str = "") -> bool:
    """Our printing is the ordinary one: every printing word is a plain one, no parallel id."""
    parts = variant if isinstance(variant, list) else [str(variant or "")]
    if PARALLEL_ID.search(provider_id or "") or any(PARALLEL_ID.search(str(p).strip()) for p in parts):
        return False
    ordinary = _ordinary_words(game)
    return all(_plain(part) in ordinary for part in parts)


def _row_is_base(row: dict[str, Any], game: str) -> bool:
    fields = _fields(row)
    return _is_base(fields["parts"], game, fields["provider_id"])


def card_parallel(card: CardSightCard, game: str = "") -> str:
    """The specific parallel CardSight names, or "" when it names none or only a plain finish."""
    name = _plain(card.parallel_name)
    return "" if name in _ordinary_words(game) else name


def _parallel_agrees(card: CardSightCard, variant: str, game: str = "") -> bool:
    name, ours = card_parallel(card, game), _plain(variant)
    return bool(name) and bool(ours) and (name in ours or ours in name)


def _match_rows(card: CardSightCard, language: str,
                rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None]:
    """Rows that agree on number, name and language, and OUR reason when none do."""
    numbered = [row for row in rows if numbers_agree(card.number, _fields(row)["number"])]
    if not numbered:
        return [], NO_NUMBER_MATCH
    named = [row for row in numbered if _name_similarity(card.name, _fields(row)["name"]) >= NAME_AGREEMENT]
    if not named:
        return [], NAME_MISMATCH
    out = [row for row in named
           if not (language and _fields(row)["language"]
                   and _fields(row)["language"] not in {language, "Unknown"})]
    if not out:
        return [], LANGUAGE
    return _narrow(card, out), None


def _matches(card: CardSightCard, language: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return _match_rows(card, language, rows)[0]


def _plain(value: Any) -> str:
    return " ".join(str(value or "").casefold().replace("’", "'").split())


def _narrow(card: CardSightCard, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """When several printings pass, keep the ones CardSight names more exactly.

    A fuzzy name pass lets "Charizard" (Legendary Treasures 19/113) through for
    CardSight's "Charizard V" #19 (Darkness Ablaze 19/189); two survivors made
    the mapping give up. Prefer an exact name, then CardSight's release or set
    name. Each step only narrows when it keeps at least one row, so it can never
    turn an ambiguous answer into a guess: if more than one printing remains,
    ``_one_printing`` still refuses.
    """
    if len(rows) <= 1:
        return rows
    exact = [row for row in rows if _plain(_fields(row)["name"]) == _plain(card.name)]
    if exact:
        rows = exact
    if len(rows) > 1:
        wanted = {_plain(card.release_name), _plain(card.set_name)} - {""}
        same_set = [row for row in rows if _plain(row.get("set_name")) in wanted]
        if same_set:
            rows = same_set
    return rows


def _pick_printing(card: CardSightCard, rows: list[dict[str, Any]],
                   game: str = "") -> tuple[dict[str, Any] | None, str | None]:
    """Exactly one printing, never substituting one parallel for another; else OUR reason.

    A plain finish word from CardSight ("Foil", "Holo", "Normal"; in Magic only
    "Normal"/"Non-foil") means the ordinary printing, as does no parallel at
    all. Any other parallel name must agree with our printing's own words.
    """
    if not rows:
        return None, NO_NUMBER_MATCH
    parallel = card_parallel(card, game)
    said_ordinary = bool(_plain(card.parallel_name)) and not parallel
    if len(rows) == 1:
        row = rows[0]
        base, variant = _row_is_base(row, game), _fields(row)["variant"]
        if parallel and not base and not _parallel_agrees(card, variant, game):
            return None, PARALLEL
        if parallel and base and card.parallel_confidence == "High":
            return None, PARALLEL  # CardSight is sure of a parallel; ours is the base card
        if said_ordinary and not base:
            return None, PARALLEL  # CardSight names the ordinary printing; ours is a parallel
        return row, None
    if parallel:
        agreeing = [row for row in rows if _parallel_agrees(card, _fields(row)["variant"], game)]
        if len(agreeing) == 1:
            return agreeing[0], None
        return None, (AMBIGUOUS if agreeing else PARALLEL)
    bases = [row for row in rows if _row_is_base(row, game)]
    if len(bases) == 1:
        return bases[0], None
    return None, (AMBIGUOUS if bases else PARALLEL)


def _one_printing(card: CardSightCard, rows: list[dict[str, Any]], game: str = "") -> dict[str, Any] | None:
    return _pick_printing(card, rows, game)[0]


def _game(observation: Any) -> str:
    return str(getattr(observation, "game", "") or "")


def _viable(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [c for c in candidates if not c.get("hard_rejected")
            and (c.get("catalogue_id") or c.get("source_kind") == "PROVIDER")]


# Games whose collector numbers carry a set code (OP10-046, EB01-003, ST01-001,
# PRB01-001). A bare "046" alone is never a match there.
_PREFIXED_NUMBER_GAMES = frozenset({"One Piece"})
_SET_CODE_IN_TEXT = re.compile(r"(?<![A-Z0-9])(OP|EB|ST|PRB)\s*-?\s*(\d{1,2})(?![0-9])")


def comparable_card(card: CardSightCard, observation: Any) -> CardSightCard:
    """CardSight's card with OUR number spelling; never a looser match.

    One Piece: a digits-only number ("046") becomes "OP10-046" only when
    CardSight's own set/release text names exactly one set code ("OP10",
    "OP-10", "[OP-10]"). Without a code it stays as it is (no match). Name,
    language and parallel checks are unchanged.
    """
    number = card.number.strip()
    if _game(observation) in _PREFIXED_NUMBER_GAMES and re.fullmatch(r"\d{1,3}", number):
        codes = {(a, int(b)) for a, b in _SET_CODE_IN_TEXT.findall(f"{card.set_name} {card.release_name}".upper())}
        if len(codes) == 1:
            (prefix, set_number), = codes
            number = f"{prefix}{set_number:02d}-{int(number):03d}"
    return card if number == card.number else replace(card, number=number)


def map_candidates_with_reason(card: CardSightCard, observation: Any, candidates: list[dict[str, Any]]
                               ) -> tuple[dict[str, Any] | None, str | None]:
    card = comparable_card(card, observation)
    rows, reason = _match_rows(card, _language(card, observation), _viable(candidates))
    if reason:
        return None, reason
    return _pick_printing(card, rows, _game(observation))


def map_to_candidates(card: CardSightCard, observation: Any,
                      candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The one of our own (viable, shown) candidates CardSight's card is, or None."""
    return map_candidates_with_reason(card, observation, candidates)[0]


async def map_to_reference(connection, card: CardSightCard, observation: Any,
                           lookup: Callable[..., Awaitable[list[dict[str, Any]]]] | None = None
                           ) -> dict[str, Any] | None:
    """One reference-library printing (the existing lookup), or None."""
    return (await map_reference_with_reason(connection, card, observation, lookup))[0]


async def map_reference_with_reason(connection, card: CardSightCard, observation: Any,
                                    lookup: Callable[..., Awaitable[list[dict[str, Any]]]] | None = None
                                    ) -> tuple[dict[str, Any] | None, str | None]:
    if lookup is None:
        from .reference_library import reference_candidates as lookup
    card = comparable_card(card, observation)
    language = _language(card, observation)
    query = SimpleNamespace(game=getattr(observation, "game", ""), card_number=card.number,
                            name_guess=card.name, language=language or "Unknown",
                            # CardSight's set_name can be a sub-list such as
                            # "Checklist"; its release_name is the expansion.
                            set_name_guess=card.release_name or card.set_name)
    rows = await lookup(connection, query)
    from .reference_applicability import is_digital_pocket
    rows = [dict(row) for row in rows if not is_digital_pocket(
        row.get("provider"), row.get("system_code"), row.get("language"), row.get("set_id"), row.get("set_name"))]
    if not rows:
        return None, NOT_COVERED
    matched, reason = _match_rows(card, language, rows)
    if reason:
        return None, reason
    return _pick_printing(card, matched, _game(observation))


_OUTCOME_REASONS = {"NO_CARD": NO_CARD, "LOW_CONFIDENCE": LOW_CONFIDENCE, "FAILED": FAILED, "SKIPPED": NOT_ASKED}


def outcome_drop_reason(outcome: CardSightOutcome) -> str:
    if outcome.status == "NO_CARD" and outcome.reason == "INCOMPLETE_CARD":
        return INCOMPLETE
    if outcome.status == "OK":
        return NO_CARD  # OK without a card cannot happen; never shown
    return _OUTCOME_REASONS.get(outcome.status, FAILED)


# Our client's own outcome words (cardsight.py), kept on the marker so a scan
# shows *which* failure it was (3 Dec 2026: a FAILED suggestion left no trace).
OUTCOME_DETAILS = frozenset({
    "INVALID_RESPONSE", "PROVIDER_DECLINED", "NO_DETECTIONS", "NO_IDENTIFIED_CARD", "INCOMPLETE_CARD",
    "BELOW_MIN_CONFIDENCE", "SCAN_BUDGET", "UNEXPECTED", "TIMEOUT", "NETWORK", "INVALID_JSON",
    "RATE_LIMITED", "UNAUTHORIZED", "BREAKER_OPEN", "CROP_FAILED", "IMAGE_NOT_SENDABLE",
    "INCLUDED_CALLS_USED", "PACING", "USAGE_UNKNOWN"})
_HTTP_DETAIL = re.compile(r"(?:HTTP|ALLOWANCE)_\d{3}")


def outcome_detail(outcome: CardSightOutcome | None) -> str | None:
    reason = str(getattr(outcome, "reason", "") or "")
    return reason if reason in OUTCOME_DETAILS or _HTTP_DETAIL.fullmatch(reason) else None


def _dropped(marker: dict[str, Any], reason: str, run_id: Any,
             candidates_reason: str | None = None, detail: str | None = None) -> dict[str, Any]:
    """Record OUR reason code (a fixed word) on the marker and in the log, with the scan id."""
    reason = reason if reason in DROP_REASONS else MAPPING_ERROR
    marker["drop_reason"] = reason
    if candidates_reason in DROP_REASONS and candidates_reason != reason:
        marker["candidates_drop_reason"] = candidates_reason
    if detail:
        marker["outcome_detail"] = detail
    # Warning level so it reaches the hosted log (info lines are not kept).
    log.warning("CARDSIGHT_SUGGESTION_NOT_SHOWN run_id=%s reason=%s candidates_reason=%s detail=%s",
                run_id, reason, marker.get("candidates_drop_reason", reason), detail or "NONE")
    return marker


async def build_suggestion(outcome: CardSightOutcome | None, observation: Any,
                           candidates: list[dict[str, Any]], *, owner_id: Any,
                           connection_factory: Callable[[], Any] | None = None,
                           config: CardSightConfig | None = None,
                           lookup: Callable[..., Awaitable[list[dict[str, Any]]]] | None = None,
                           clock: Callable[[], float] = time.monotonic,
                           run_id: Any = None) -> tuple[Suggestion | None, dict[str, Any] | None]:
    """(short-lived suggestion, long-term marker). Never raises.

    The marker is all the scan row keeps: that CardSight was consulted, whether
    a suggestion was shown and, if not, OUR reason code (``DROP_REASONS``).
    Never what CardSight said.
    """
    if outcome is None:
        return None, None
    marker = {"provider": PROVIDER, "consulted": outcome.status not in {"SKIPPED"}, "suggestion_shown": False}
    if outcome.status != "OK" or outcome.card is None:
        return None, _dropped(marker, outcome_drop_reason(outcome), run_id,
                              detail=outcome_detail(outcome))
    config = config or CardSightConfig.from_env()
    card = outcome.card
    candidates_reason: str | None = None
    try:
        expires = clock() + config.suggestion_ttl_seconds
        match, candidates_reason = map_candidates_with_reason(card, observation, candidates)
        if match is not None:
            suggestion = Suggestion(
                owner_id=str(owner_id), expires_at=expires, confidence=card.confidence,
                candidate_key=str(match.get("candidate_key") or "") or None,
                catalogue_id=str(match["catalogue_id"]) if match.get("catalogue_id") else None,
                provider_key=(str(match.get("provider")), str(match.get("system_code")),
                              str(match.get("provider_language") or ""), str(match.get("provider_id")))
                if match.get("provider") and match.get("provider_id") else None)
            marker["suggestion_shown"] = True
            return suggestion, marker
        if connection_factory is None:
            return None, _dropped(marker, candidates_reason or NO_NUMBER_MATCH, run_id)
        async with connection_factory() as connection:
            reference, reference_reason = await map_reference_with_reason(connection, card, observation, lookup)
        if reference is None:
            return None, _dropped(marker, reference_reason or NO_NUMBER_MATCH, run_id, candidates_reason)
        provider_key = (str(reference["provider"]), str(reference["system_code"]),
                        str(reference["language"]), str(reference["provider_id"]))
        # Our own reference row, offered with the existing reference-selection step.
        display = {"name": reference.get("name"), "set_name": reference.get("set_name"),
                   "card_number": reference.get("base_card_id"), "language": reference.get("language"),
                   "rarity": reference.get("rarity"), "finish": reference.get("finish"),
                   "game": getattr(observation, "game", None), "product_type": "CARD"}
        suggestion = Suggestion(owner_id=str(owner_id), expires_at=expires, confidence=card.confidence,
                                provider_key=provider_key,
                                reference={"snapshot": display, "image_url": reference.get("image_url")})
        marker["suggestion_shown"] = True
        return suggestion, marker
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - mapping failure = no suggestion
        log.warning("CARDSIGHT_MAPPING_FAILED type=%s", type(exc).__name__)
        marker["suggestion_shown"] = False
        return None, _dropped(marker, MAPPING_ERROR, run_id, candidates_reason)


def review_payload(suggestion: Suggestion | None, candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The seller-facing suggestion: our own candidate (by id) or our reference row."""
    if suggestion is None:
        return None
    base = {"provider": PROVIDER, "label": "Suggested by CardSight", "confidence": suggestion.confidence,
            "auto_confirmed": False}
    if suggestion.candidate_key:
        for candidate in candidates:
            if str(candidate.get("candidate_key")) == suggestion.candidate_key and not candidate.get("hard_rejected"):
                return {**base, "candidate_id": str(candidate.get("id"))}
        return None
    if suggestion.reference and suggestion.provider_key:
        provider, system_code, language, provider_id = suggestion.provider_key
        return {**base, "candidate": {
            "id": None, "source_kind": "PROVIDER", "catalogue_id": None, "provider": provider,
            "provider_id": provider_id, "provider_language": language, "system_code": system_code,
            "hard_rejected": False, "rank": 0, "image_url": suggestion.reference.get("image_url"),
            "candidate_snapshot": suggestion.reference.get("snapshot") or {},
            "reference_selection": {"provider": provider, "system_code": system_code,
                                    "language": language, "provider_id": provider_id},
            "assist_provider": PROVIDER}}
    return None


# ---------------------------------------------------------------- provenance
ASSIST_MATCH_SQL = """
select exists(
    select 1 from tcg.catalogue_product_profiles pr
    where pr.catalogue_id=$1 and pr.attributes->>'source'='HUMAN_SELECTED_REFERENCE'
      and pr.attributes->>'provider'=$2 and pr.attributes->>'provider_id'=$5
) or exists(
    select 1 from tcg.provider_catalogue_mappings m
    where m.catalogue_id=$1 and m.source_provider=$2 and m.system_code=$3
      and m.provider_language=$4 and m.provider_id=$5
      and m.provider_entity_type='CARD_PRINTING' and m.match_status='VERIFIED'
)
"""


def assist_marker(provider_evidence: Any) -> dict[str, Any] | None:
    if isinstance(provider_evidence, str):
        try:
            provider_evidence = json.loads(provider_evidence)
        except ValueError:
            return None
    assist = provider_evidence.get("assist") if isinstance(provider_evidence, dict) else None
    return assist if isinstance(assist, dict) and assist.get("provider") == PROVIDER else None


async def selected_is_suggestion(connection, suggestion: Suggestion, selected_catalogue_id: Any) -> bool:
    if selected_catalogue_id is None:
        return False
    if suggestion.catalogue_id and str(selected_catalogue_id) == suggestion.catalogue_id:
        return True
    if suggestion.provider_key:
        provider, system_code, language, provider_id = suggestion.provider_key
        return bool(await connection.fetchval(ASSIST_MATCH_SQL, selected_catalogue_id, provider,
                                              system_code, language, provider_id))
    return False


async def decide_provenance(connection, *, run_id: Any, owner_id: Any, outcome: str,
                            selected_catalogue_id: Any, provider_evidence: Any,
                            cache: SuggestionCache | None = None) -> tuple[str, str | None]:
    """(label_provenance, assist_provider) for a seller's answer. Fails closed."""
    cache = cache or SUGGESTIONS
    marker = assist_marker(provider_evidence)
    assist_provider = PROVIDER if marker and marker.get("consulted") else None
    if outcome == "REJECTED_ALL":
        return OUR_REJECTION, assist_provider
    ours = OUR_SEARCH if outcome == "CORRECTED_BY_SEARCH" else OUR_MODEL_SUGGESTION
    if not marker or not marker.get("suggestion_shown"):
        return ours, assist_provider
    suggestion = cache.get(run_id, owner_id)
    if suggestion is None:
        return CARDSIGHT_UNRESOLVED, PROVIDER
    try:
        accepted = await selected_is_suggestion(connection, suggestion, selected_catalogue_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - cannot tell: fail closed
        log.warning("CARDSIGHT_PROVENANCE_CHECK_FAILED type=%s", type(exc).__name__)
        return CARDSIGHT_UNRESOLVED, PROVIDER
    if accepted:
        return CARDSIGHT_ACCEPTED, PROVIDER
    if outcome == "CORRECTED_BY_SEARCH":
        return CARDSIGHT_CORRECTED_BY_SEARCH, PROVIDER
    return OUR_MODEL_SUGGESTION, PROVIDER


# ---------------------------------------------------------------- founder alerts
_ALERTS = {
    EVENT_BREAKER_OPEN: (
        "MEDIUM", "CardSight is not answering: scans use our own scanner",
        "Several CardSight calls in a row failed, so the scanner stopped asking it for a few minutes "
        "and tries again on its own. Sellers see our own suggestions meanwhile; nothing is lost.",
        "Nothing to do unless this stays open. Check CardSight's status page and the API key in Railway "
        "(TCG_CARDSIGHT_API_KEY). Set TCG_CARDSIGHT_ENABLED=false to stop using it."),
    EVENT_ALLOWANCE_EXHAUSTED: (
        "HIGH", "CardSight's included calls are used up: scans use our own scanner",
        "Either this month's included CardSight calls are used (and paid overage is switched off), or "
        "CardSight refused further identifications. The scanner no longer asks it and uses our own "
        "suggestions only until the allowance is back on the 1st.",
        "Leave it until the 1st, move to a bigger CardSight plan, or allow paid overage with "
        "TCG_CARDSIGHT_ALLOW_OVERAGE=true (each extra call is charged)."),
    EVENT_OVERAGE_STARTED: (
        "HIGH", "CardSight paid overage has started",
        "This month's included CardSight calls are used and paid overage is allowed, so every further "
        "scan of a covered game is now a charged call.",
        "Switch overage off (TCG_CARDSIGHT_ALLOW_OVERAGE=false) or move to a bigger plan if this is not wanted."),
    EVENT_USAGE_UNKNOWN: (
        "MEDIUM", "CardSight usage cannot be read: CardSight paused",
        "The scanner could not read how many CardSight calls are used this month. With paid overage off it "
        "does not call CardSight blind, so scans use our own scanner until usage can be read again.",
        "Check the CardSight dashboard and the founder CardSight health check."),
}


def _alert_text(code: str) -> tuple[str, str, str, str] | None:
    if code in _ALERTS:
        return _ALERTS[code]
    if code.startswith("CARDSIGHT_ALLOWANCE_") and code.rsplit("_", 1)[1].isdigit():
        percent = int(code.rsplit("_", 1)[1])
        return ("HIGH" if percent >= 95 else "MEDIUM",
                f"CardSight: {percent}% of this month's included calls are used",
                f"At least {percent}% of the CardSight plan's included calls for this month are used. "
                "When they run out the scanner falls back to our own suggestions (paid overage is off "
                "unless TCG_CARDSIGHT_ALLOW_OVERAGE=true).",
                "Decide whether to move to a bigger CardSight plan or let it run out; it resets on the 1st.")
    return None


def _dedupe(code: str) -> str:
    return f"{code.lower()}:cardsight"


def alert_callback(pool: Any, actor_user_id: Any = None):
    """Raise (active=True) or resolve the founder Action Required item. Fire and forget."""

    def callback(code: str, active: bool, metadata: dict[str, Any]):
        try:
            asyncio.get_running_loop().create_task(_write_alert(pool, code, active, metadata, actor_user_id))
        except RuntimeError:
            pass
        return None

    return callback


async def _write_alert(pool: Any, code: str, active: bool, metadata: dict[str, Any], actor_user_id: Any) -> None:
    from .action_required import resolve_action_required, upsert_action_required
    from .channel_alerts import _admin_owner
    from .db import user_connection
    from .settings import get_settings

    try:
        actor = actor_user_id or getattr(get_settings(), "catalogue_maintenance_actor_user_id", None)
        if not actor or _alert_text(code) is None:
            log.error("CARDSIGHT_ALERT_NOT_WRITTEN code=%s reason=no_system_admin", code)
            return
        actor = UUID(str(actor))
        async with user_connection(pool, actor, f"cardsight-alert:{code}") as connection:
            owner_id = await _admin_owner(connection)
            if owner_id is None:
                log.error("CARDSIGHT_ALERT_NOT_WRITTEN code=%s reason=actor_not_admin", code)
                return
            if active:
                severity, title, detail, action = _alert_text(code)
                await upsert_action_required(
                    connection, owner_id=owner_id, category="AUTOMATION", code=code, entity_type="OWNER",
                    entity_id=owner_id, dedupe_key=_dedupe(code), title=title, detail=detail,
                    recommended_action=action, severity=severity,
                    metadata={"provider": PROVIDER, **{k: v for k, v in metadata.items()
                                                       if isinstance(v, (int, str, type(None)))}})
            else:
                await resolve_action_required(connection, owner_id=owner_id, dedupe_key=_dedupe(code),
                                              actor_user_id=actor)
        log.warning("CARDSIGHT_ALERT code=%s state=%s", code, "OPEN" if active else "RESOLVED")
    except Exception as exc:  # noqa: BLE001 - alerting must never break a scan
        log.error("CARDSIGHT_ALERT_FAILED code=%s type=%s", code, type(exc).__name__)

