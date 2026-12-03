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
  consulted and whether a suggestion was shown (``provider_evidence.assist``).
* **Label provenance** of the seller's final answer is decided here
  (``decide_provenance``) and stored on ``tcg.recognition_feedback``; training
  and evaluation follow recognition_label_policy.py.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import time
from dataclasses import dataclass, field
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
BASE_VARIANTS = {"", "normal", "base", "standard", "regular", "non-foil", "nonfoil", "none"}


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
    image.thumbnail((CROP_MAX_SIDE, CROP_MAX_SIDE))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=88)  # no exif/icc passed: none written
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
        return await client.identify(cropped, mime, config)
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
    return {"name": get("name"), "number": get("card_number", "base_card_id", "number"),
            "language": get("language", "provider_language"),
            "variant": " ".join(filter(None, [get("variant"), get("art_treatment"), get("finish")])).strip()}


def _is_base(variant: str) -> bool:
    return variant.strip().casefold() in BASE_VARIANTS


def _parallel_agrees(card: CardSightCard, variant: str) -> bool:
    name = card.parallel_name.casefold()
    return bool(name) and (name in variant.casefold() or variant.casefold() in name) and bool(variant.strip())


def _matches(card: CardSightCard, language: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        fields = _fields(row)
        if not numbers_agree(card.number, fields["number"]):
            continue
        if _name_similarity(card.name, fields["name"]) < NAME_AGREEMENT:
            continue
        row_language = fields["language"]
        if language and row_language and row_language not in {language, "Unknown"}:
            continue
        out.append(row)
    return _narrow(card, out)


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


def _one_printing(card: CardSightCard, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Exactly one printing, never substituting one parallel for another."""
    if len(rows) == 1:
        variant = _fields(rows[0])["variant"]
        if card.parallel_name and not _is_base(variant) and not _parallel_agrees(card, variant):
            return None
        if card.parallel_name and _is_base(variant) and card.parallel_confidence == "High":
            return None  # CardSight is sure of a parallel; ours is the base card
        return rows[0]
    if not rows:
        return None
    if card.parallel_name:
        agreeing = [row for row in rows if _parallel_agrees(card, _fields(row)["variant"])]
        return agreeing[0] if len(agreeing) == 1 else None
    bases = [row for row in rows if _is_base(_fields(row)["variant"])]
    return bases[0] if len(bases) == 1 else None


def map_to_candidates(card: CardSightCard, observation: Any,
                      candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The one of our own (viable, shown) candidates CardSight's card is, or None."""
    viable = [c for c in candidates if not c.get("hard_rejected")
              and (c.get("catalogue_id") or c.get("source_kind") == "PROVIDER")]
    return _one_printing(card, _matches(card, _language(card, observation), viable))


async def map_to_reference(connection, card: CardSightCard, observation: Any,
                           lookup: Callable[..., Awaitable[list[dict[str, Any]]]] | None = None
                           ) -> dict[str, Any] | None:
    """One reference-library printing (the existing lookup), or None."""
    if lookup is None:
        from .reference_library import reference_candidates as lookup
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
    return _one_printing(card, _matches(card, language, rows))


async def build_suggestion(outcome: CardSightOutcome | None, observation: Any,
                           candidates: list[dict[str, Any]], *, owner_id: Any,
                           connection_factory: Callable[[], Any] | None = None,
                           config: CardSightConfig | None = None,
                           lookup: Callable[..., Awaitable[list[dict[str, Any]]]] | None = None,
                           clock: Callable[[], float] = time.monotonic) -> tuple[Suggestion | None, dict[str, Any] | None]:
    """(short-lived suggestion, long-term marker). Never raises.

    The marker is all the scan row keeps: that CardSight was consulted and
    whether a suggestion was shown. Never what it said.
    """
    if outcome is None:
        return None, None
    marker = {"provider": PROVIDER, "consulted": outcome.status not in {"SKIPPED"}, "suggestion_shown": False}
    if outcome.status != "OK" or outcome.card is None:
        return None, marker
    config = config or CardSightConfig.from_env()
    card = outcome.card
    try:
        expires = clock() + config.suggestion_ttl_seconds
        match = map_to_candidates(card, observation, candidates)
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
            return None, marker
        async with connection_factory() as connection:
            reference = await map_to_reference(connection, card, observation, lookup)
        if reference is None:
            return None, marker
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
        return None, marker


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

