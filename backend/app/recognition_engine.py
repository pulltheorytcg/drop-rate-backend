from __future__ import annotations

import asyncio
import json
import re
from difflib import SequenceMatcher
from typing import Any, Mapping

from .cardtrader_client import CardTraderApiError, CardTraderClient
from .cardtrader_recognition import discover_one_piece_cardtrader_candidates
from .language import clean_language
from .punk_records_client import PunkRecordsClient, PunkRecordsError
from .recognition_images import hash_similarity, reference_download_label, reference_image_hashes
from .recognition_vision import RecognitionObservation
from .recognition_games import SYSTEM_BY_GAME, collector_key, exact_allowed, partial_number_credit
from .tcgdex_client import TcgDexApiError, TcgDexClient
from .html_text import decode_entities


WEIGHTS = {
    "game": 0.05,
    "card_number": 0.30,
    "language": 0.10,
    "name": 0.13,
    "set": 0.05,
    "rarity": 0.04,
    "card_type": 0.08,
    "provider": 0.25,
    # Prior human-verified scans are deliberately a small extra signal.
    # They may improve ranking but can never clear hard identity gates.
    "learning": 0.04,
}

PRINTING_WEIGHTS = {
    "promotion": 0.20,
    "art": 0.15,
    "finish": 0.10,
    "visual": 0.45,
    "provider_print": 0.10,
}


def _norm(value: object) -> str:
    # "Kid &amp; Killer" must equal "Kid & Killer" (3 Dec 2026, fix 5).
    return " ".join(decode_entities(str(value or "")).strip().casefold().split())


def _compact(value: object) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _ratio(left: object, right: object) -> float:
    a = _norm(left)
    b = _norm(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def _name_core(value: object) -> str:
    text = _norm(value)
    text = re.sub(
        r"\((?:parallel|alternate art|alt art|manga|sp|reprint|\d+)\)",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\b(?:parallel|alternate art|alt art|manga|reprint)\b", " ", text)
    text = "".join(
        character if character.isalnum() else " "
        for character in text
    )
    return " ".join(text.split())


def _name_aliases(value: object) -> list[str]:
    """Return base/full/parenthetical aliases so bilingual names compare safely."""
    raw = " ".join(decode_entities(str(value or "")).strip().split())
    if not raw:
        return []
    aliases = [raw]
    base = re.sub(r"\([^()]*\)", " ", raw).strip()
    if base:
        aliases.append(base)
    aliases.extend(
        item.strip()
        for item in re.findall(r"\(([^()]*)\)", raw)
        if item.strip()
    )
    normalized = [_name_core(item) for item in aliases if _name_core(item)]
    return list(dict.fromkeys(normalized))


def _name_similarity(left: object, right: object) -> float:
    left_aliases = _name_aliases(left)
    right_aliases = _name_aliases(right)
    if not left_aliases or not right_aliases:
        return 0.0
    return max(
        _ratio(a, b)
        for a in left_aliases
        for b in right_aliases
    )


# 3 Dec 2026 scan review (docs/RECOGNITION_SCAN_ACCURACY_20261203.md): a printed
# name read at >= 0.90 confidence that has almost nothing in common with a
# candidate's name rules that candidate out. 25 of 92 answered Pokemon scans
# were suggested as a different Pokemon that only shared the misread number.
NAME_CONFLICT_MIN_CONFIDENCE = 0.90
NAME_CONFLICT_MAX_SIMILARITY = 0.50
# A collector number whose set total alone differs ("064/094" read for a
# printed "064/084") is accepted for review only with a matching name.
SET_TOTAL_TOLERANCE_MIN_NAME = 0.90
SET_TOTAL_NUMBER_CREDIT = 0.75
_FRACTION = re.compile(r"\s*0*(\d+)\s*/\s*0*(\d+)\s*")


# Marketplace catalogues list the same card as the game's own card list but
# their rows cannot be confirmed from a scan (no reference-library entry). On
# an exact score tie the game's own row is offered first.
MARKET_LISTING_PROVIDERS = frozenset({"cardtrader"})
_ORDINARY_ART = {"", "base", "standard", "regular", "normal", "none", "base art"}


def _is_market_listing(item: Mapping[str, Any]) -> int:
    return int(str(item.get("provider") or "").strip().casefold() in MARKET_LISTING_PROVIDERS)


def _display_tiebreak(observation: RecognitionObservation, item: Mapping[str, Any]) -> tuple[int, int]:
    """Exact-tie order for provider rows: (market listing, unobserved special art).

    It never changes a score or a gate; a person still chooses. When the photo
    shows no special treatment, a base row is listed before its parallel.
    """
    market = _is_market_listing(item)
    observed_special = _norm(observation.art_treatment_text) not in _ORDINARY_ART
    special = int(not observed_special and _norm(item.get("art_treatment")) not in _ORDINARY_ART)
    return market, special


def _latin(value: str) -> bool:
    letters = [character for character in value if character.isalpha()]
    return bool(letters) and all(character.isascii() for character in letters)


def _observed_names(observation: RecognitionObservation) -> list[str]:
    names = [observation.name_guess]
    english = getattr(observation, "name_english_guess", "") or ""
    if english and float(getattr(observation, "name_english_confidence", 0.0) or 0.0) >= 0.85:
        names.append(english)
    return [name for name in names if str(name or "").strip()]


def _name_agreement(observation: RecognitionObservation, *candidate_names: object) -> float | None:
    """Best name similarity between comparable spellings; None when nothing compares.

    Only names in the same script are compared (a Japanese reading is never
    judged against an English catalogue name). Containment counts as agreement
    ("Sabo" and "Sabo - OP04-083 (Reprint)", "DON!!" and "DON!! Card").
    """
    best: float | None = None
    for observed in _observed_names(observation):
        for candidate in candidate_names:
            text = str(candidate or "").strip()
            if not text or _latin(str(observed)) != _latin(text):
                continue
            similarity = _name_similarity(observed, text)
            left = set(_name_core(observed).split())
            right = set(_name_core(text).split())
            if left and right and (left <= right or right <= left):
                similarity = max(similarity, 1.0)
            best = similarity if best is None else max(best, similarity)
    return best


def _confident_name_conflict(observation: RecognitionObservation, *candidate_names: object) -> bool:
    if float(observation.name_confidence or 0.0) < NAME_CONFLICT_MIN_CONFIDENCE:
        return False
    agreement = _name_agreement(observation, *candidate_names)
    return agreement is not None and agreement < NAME_CONFLICT_MAX_SIMILARITY


def _set_total_only_mismatch(observed: object, candidate: object) -> bool:
    """Same collector number, different printed set total ("064/094" vs "064/84")."""
    left = _FRACTION.fullmatch(str(observed or ""))
    right = _FRACTION.fullmatch(str(candidate or ""))
    return bool(
        left and right
        and int(left.group(1)) == int(right.group(1))
        and int(left.group(2)) != int(right.group(2))
    )


def _bare_numerator_match(observed: object, candidate: object) -> bool:
    """A printed "58/102" against a catalogue number kept without its set total ("58").

    Video review 6 Dec 2026: Base Set Pikachu is stored as "58", so the read "58/102"
    never offered it and a McDonald's Pikachu was saved instead.
    """
    left = _FRACTION.fullmatch(str(observed or "").strip())
    right = str(candidate or "").strip()
    return bool(left and right.isdecimal() and int(right) == int(left.group(1)))


def catalogue_number_key(value: object) -> str:
    """Number key the catalogue lookup compares in SQL (see CATALOGUE_NUMBER_KEY_SQL).

    Leading zeros are dropped from every digit run and the "/" is kept, so a
    printed "050/084" finds a catalogue "050/84", while "1/2" no longer equals
    "12" as it did when every separator was removed.
    """
    text = re.sub(r"(^|[^0-9])0+([0-9])", r"\1\2", str(value or "").upper())
    return re.sub(r"[^A-Z0-9/]", "", text)


CATALOGUE_NUMBER_KEY_SQL = (
    "regexp_replace(regexp_replace(upper(coalesce(p.card_number,'')),"
    "'(^|[^0-9])0+([0-9])','\\1\\2','g'),'[^A-Z0-9/]','','g')"
)


def _round1_marker_present(observation: RecognitionObservation) -> bool:
    evidence = " ".join(
        [
            observation.art_treatment_text,
            *observation.visible_markers,
            *observation.ocr_lines,
        ]
    )
    compact = re.sub(r"[^a-z0-9]", "", evidence.casefold())
    return "round1" in compact or "roundone" in compact


def _candidate_promotion(candidate: Mapping[str, Any]) -> tuple[str | None, list[str]]:
    attributes = candidate.get("printing_attributes")
    if not isinstance(attributes, Mapping):
        attributes = {}
    key = str(attributes.get("promotion_key") or "").strip() or None
    aliases = [
        str(value).strip()
        for value in (attributes.get("promotion_aliases") or [])
        if str(value).strip()
    ]
    name = str(attributes.get("promotion_name") or "").strip()
    if name:
        aliases.append(name)
    if key:
        aliases.append(key)

    legacy_context = " ".join(
        str(candidate.get(field) or "")
        for field in ("name", "set_name", "variant")
    )
    legacy_compact = re.sub(r"[^a-z0-9]", "", legacy_context.casefold())
    if not key and ("round1" in legacy_compact or "roundone" in legacy_compact):
        key = "ROUND1_2026"
        aliases.extend(["ROUND1", "ROUND1 Promotion Pack"])

    return key, list(dict.fromkeys(aliases))


def _observed_promotion_marker(observation: RecognitionObservation) -> str | None:
    evidence = " ".join(
        [
            observation.art_treatment_text,
            *observation.visible_markers,
            *observation.ocr_lines,
        ]
    )
    compact = re.sub(r"[^a-z0-9]", "", evidence.casefold())
    if "round1" in compact or "roundone" in compact:
        return "ROUND1_2026"
    return None


def _promotion_match(
    observation: RecognitionObservation,
    candidate: Mapping[str, Any],
) -> tuple[float, bool, str | None]:
    observed = _observed_promotion_marker(observation)
    key, aliases = _candidate_promotion(candidate)
    if not observed:
        return 0.0, False, key
    if key == observed:
        return 1.0, True, key
    observed_compact = re.sub(r"[^a-z0-9]", "", observed.casefold())
    for alias in aliases:
        compact = re.sub(r"[^a-z0-9]", "", alias.casefold())
        if compact and (
            compact == observed_compact
            or ("round1" in compact and observed == "ROUND1_2026")
        ):
            return 1.0, True, key
    return 0.0, True, key


def _round1_candidate(candidate: Mapping[str, Any]) -> bool:
    promotion_key, aliases = _candidate_promotion(candidate)
    if promotion_key == "ROUND1_2026":
        return True
    context = " ".join(
        [
            *(str(candidate.get(key) or "") for key in ("name", "set_name", "variant")),
            *aliases,
        ]
    )
    compact = re.sub(r"[^a-z0-9]", "", context.casefold())
    return "round1" in compact or "roundone" in compact


def _promo_marker_recovery_item(
    observation: RecognitionObservation,
    candidate: Mapping[str, Any],
    provider_evidence: list[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Recover gameplay identity from a visible ROUND1 marker plus independent stats.

    This never grants exact-printing approval: a conflicting OCR number remains an
    explicit review gate. It only prevents a moderate-confidence tiny-number OCR
    mistake from deleting an otherwise strongly identified collaboration promo.
    """
    if (
        observation.card_number_confidence > 0.85
        or not _round1_marker_present(observation)
        or not _round1_candidate(candidate)
    ):
        return None

    candidate_number = collector_key(candidate.get("card_number"))
    if not candidate_number:
        return None

    eligible: list[Mapping[str, Any]] = []
    for item in provider_evidence:
        if collector_key(item.get("base_card_id")) != candidate_number:
            continue
        if _name_similarity(observation.name_guess, item.get("name")) < 0.95:
            continue
        if (
            observation.cost is None
            or item.get("cost") is None
            or observation.cost_confidence < 0.95
            or int(observation.cost) != int(item.get("cost"))
        ):
            continue
        if (
            observation.power is None
            or item.get("power") is None
            or observation.power_confidence < 0.95
            or int(observation.power) != int(item.get("power"))
        ):
            continue
        if (
            not observation.card_type_text
            or not item.get("card_type")
            or observation.card_type_confidence < 0.90
            or _best_alias_match(
                observation.card_type_text,
                [str(item.get("card_type") or "")],
            ) < 0.95
        ):
            continue
        eligible.append(item)

    if not eligible:
        return None

    eligible.sort(
        key=lambda item: (
            -float(item.get("retrieval_score") or 0.0),
            str(item.get("provider_id") or ""),
        )
    )
    return eligible[0]


def _alias(value: object) -> str:
    text = _norm(value)
    aliases = {
        "holo": "holofoil",
        "foil": "holofoil",
        "reverse holo": "reverse holofoil",
        "reverse foil": "reverse holofoil",
        "regular": "normal",
        "base": "normal",
        "alt art": "alternate art",
        "alt-art": "alternate art",
        "super parallel": "manga",
        "secret rare": "sec",
        "secretrare": "sec",
        "super rare": "sr",
        "superrare": "sr",
        "uncommon": "uc",
        "common": "c",
        "rare": "r",
        "leader": "leader",
        "don": "don!!",
    }
    return aliases.get(text, text)


def _taxonomy(candidate: Mapping[str, Any], dimension: str) -> list[str]:
    values: list[str] = []
    raw = candidate.get("taxonomy")
    if not isinstance(raw, list):
        return values
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("dimension_code") or "") != dimension:
            continue
        for key in ("value_code", "display_name"):
            value = str(item.get(key) or "").strip()
            if value and value != "UNKNOWN":
                values.append(value)
    return list(dict.fromkeys(values))


def _candidate_art(candidate: Mapping[str, Any]) -> list[str]:
    values = _taxonomy(candidate, "ART_TREATMENT")
    name = _norm(candidate.get("name"))
    provider_id = _norm(candidate.get("provider_asset_id"))
    if "manga" in name or "super parallel" in name:
        values.extend(["Manga", "Super Parallel"])
    if "alternate art" in name or "alt art" in name:
        values.append("Alternate Art")
    if "parallel" in name:
        values.append("Parallel")
    if provider_id and re.search(r"_p\d+$", provider_id):
        values.append("Parallel")
    if not values and not any(
        marker in name for marker in ("parallel", "alternate art", "alt art", "manga")
    ):
        values.append("Base")
    return list(dict.fromkeys(values))


def _candidate_finish(candidate: Mapping[str, Any]) -> list[str]:
    values = _taxonomy(candidate, "FINISH")
    variant = str(candidate.get("variant") or "").strip()
    if variant:
        values.append(variant)
    return list(dict.fromkeys(values))


def _candidate_rarity(candidate: Mapping[str, Any]) -> list[str]:
    values = _taxonomy(candidate, "RARITY")
    rarity = str(candidate.get("rarity") or "").strip()
    if rarity:
        values.append(rarity)
    return list(dict.fromkeys(values))


def _candidate_type(candidate: Mapping[str, Any]) -> list[str]:
    return _taxonomy(candidate, "CARD_TYPE")


def _best_alias_match(observed: object, values: list[str]) -> float:
    wanted = _alias(observed)
    if not wanted or not values:
        return 0.0
    scores = []
    for value in values:
        candidate = _alias(value)
        if candidate == wanted:
            scores.append(1.0)
        else:
            scores.append(_ratio(wanted, candidate))
    return max(scores, default=0.0)


def _candidate_language(candidate: Mapping[str, Any]) -> str | None:
    direct = clean_language(candidate.get("language"))
    if direct:
        return direct
    languages = candidate.get("inventory_languages")
    if isinstance(languages, list):
        cleaned = {
            clean_language(value)
            for value in languages
            if clean_language(value)
        }
        if len(cleaned) == 1:
            return next(iter(cleaned))
    return clean_language(candidate.get("media_language"))


def _provider_keys(provider_evidence: list[Mapping[str, Any]]) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for item in provider_evidence:
        provider = str(item.get("provider") or "").strip()
        provider_id = str(item.get("provider_id") or "").strip()
        if provider and provider_id:
            keys.add((provider.casefold(), provider_id.casefold()))
    return keys


def _candidate_provider_keys(candidate: Mapping[str, Any]) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    provider = str(candidate.get("source_provider") or "").strip()
    provider_id = str(candidate.get("provider_asset_id") or "").strip()
    if provider and provider_id:
        keys.add((provider.casefold(), provider_id.casefold()))
    mappings = candidate.get("provider_mappings")
    if isinstance(mappings, list):
        for item in mappings:
            if not isinstance(item, Mapping):
                continue
            p = str(item.get("source_provider") or "").strip()
            pid = str(item.get("provider_id") or "").strip()
            if p and pid and str(item.get("match_status") or "") != "REJECTED":
                keys.add((p.casefold(), pid.casefold()))
    linked = _human_selected_provider_key(candidate)
    if linked:
        keys.add(linked)
    return keys


def _human_selected_provider(candidate: Mapping[str, Any]) -> tuple[str, str] | None:
    """The reference printing a seller confirmed this catalogue card from.

    tcg.select_recognition_reference creates the card with its profile naming
    the provider printing, but no provider_catalogue_mappings row (74 such
    cards on 3 Dec 2026, none linked). Without this link the next scan of the
    same card offered the reference row again as "not linked to the catalogue".
    It identifies the card for review only: it is never exact-printing
    evidence (see _candidate_verified_provider_keys).
    """
    link = candidate.get("human_selected_provider")
    if isinstance(link, str):
        try:
            link = json.loads(link)
        except ValueError:
            return None
    if not isinstance(link, Mapping):
        return None
    provider = str(link.get("provider") or "").strip()
    provider_id = str(link.get("provider_id") or "").strip()
    if not provider or not provider_id:
        return None
    return provider, provider_id


def _human_selected_provider_key(candidate: Mapping[str, Any]) -> tuple[str, str] | None:
    link = _human_selected_provider(candidate)
    return (link[0].casefold(), link[1].casefold()) if link else None


def _candidate_verified_provider_keys(candidate: Mapping[str, Any]) -> set[tuple[str, str]]:
    """Provider IDs trusted specifically for exact-printing evidence."""
    keys: set[tuple[str, str]] = set()

    if str(candidate.get("reference_image_approval_status") or "") == "APPROVED":
        provider = str(candidate.get("source_provider") or "").strip()
        provider_id = str(candidate.get("provider_asset_id") or "").strip()
        if provider and provider_id:
            keys.add((provider.casefold(), provider_id.casefold()))

    mappings = candidate.get("provider_mappings")
    if isinstance(mappings, list):
        for item in mappings:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("match_status") or "") != "VERIFIED":
                continue
            p = str(item.get("source_provider") or "").strip()
            pid = str(item.get("provider_id") or "").strip()
            if p and pid:
                keys.add((p.casefold(), pid.casefold()))
    return keys


def _text_similarity(left: object, right: object) -> float:
    def normalize(value: object) -> str:
        text = str(value or "").casefold()
        text = re.sub(r"<br\s*/?>", " ", text)
        text = re.sub(r"<[^>]+>", " ", text)
        text = "".join(
            character if character.isalnum() else " "
            for character in text
        )
        return " ".join(text.split())

    a = normalize(left)
    b = normalize(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    a_tokens = set(a.split())
    b_tokens = set(b.split())
    union = a_tokens | b_tokens
    jaccard = (len(a_tokens & b_tokens) / len(union)) if union else 0.0
    sequence = SequenceMatcher(None, a, b).ratio()
    return round(max(sequence, (0.65 * jaccard) + (0.35 * sequence)), 5)


def _set_match(observed: list[str], provider: list[str]) -> float:
    left = {_name_core(value) for value in observed if _name_core(value)}
    right = {_name_core(value) for value in provider if _name_core(value)}
    if not left or not right:
        return 0.0
    if left <= right or right <= left:
        return 1.0
    return len(left & right) / len(left | right)


def _provider_identity_fingerprint(
    observation: RecognitionObservation,
    item: Mapping[str, Any],
) -> dict[str, Any]:
    weighted = 0.0
    available = 0.0
    non_number_weighted = 0.0
    non_number_available = 0.0
    matches: dict[str, float] = {}

    def add(
        name: str,
        score: float,
        confidence: float,
        weight: float,
        *,
        non_number: bool = True,
    ) -> None:
        nonlocal weighted, available, non_number_weighted, non_number_available
        confidence = max(0.0, min(1.0, confidence))
        if confidence <= 0:
            return
        bounded = max(0.0, min(1.0, score))
        effective = weight * confidence
        available += effective
        weighted += effective * bounded
        if non_number:
            non_number_available += effective
            non_number_weighted += effective * bounded
        matches[name] = round(bounded, 5)

    if observation.name_guess:
        add(
            "name",
            _name_similarity(observation.name_guess, item.get("name")),
            observation.name_confidence,
            0.16,
        )
    if observation.card_number:
        if collector_key(observation.card_number) == collector_key(item.get("base_card_id")):
            number_score = 1.0
        elif _set_total_only_mismatch(observation.card_number, item.get("base_card_id")):
            # "064/094" read for a printed "064/84": the number itself agrees.
            number_score = SET_TOTAL_NUMBER_CREDIT
        else:
            # "FB05-0" (digits lost) still names the set: a same-prefix
            # printing keeps part credit, another set's printing gets none.
            number_score = partial_number_credit(observation.card_number, item.get("base_card_id")) or 0.0
        add(
            "card_number",
            number_score,
            observation.card_number_confidence,
            0.28,
            non_number=False,
        )
    if observation.cost is not None and item.get("cost") is not None:
        add(
            "cost",
            1.0 if int(observation.cost) == int(item["cost"]) else 0.0,
            observation.cost_confidence,
            0.08,
        )
    if observation.power is not None and item.get("power") is not None:
        add(
            "power",
            1.0 if int(observation.power) == int(item["power"]) else 0.0,
            observation.power_confidence,
            0.13,
        )
    if observation.card_type_text and item.get("card_type"):
        add(
            "card_type",
            _best_alias_match(observation.card_type_text, [str(item.get("card_type") or "")]),
            observation.card_type_confidence,
            0.09,
        )
    if observation.colors and item.get("colors"):
        add(
            "colors",
            _set_match(observation.colors, list(item.get("colors") or [])),
            observation.colors_confidence,
            0.10,
        )
    if observation.attributes and item.get("attributes"):
        add(
            "attributes",
            _set_match(observation.attributes, list(item.get("attributes") or [])),
            observation.attributes_confidence,
            0.07,
        )
    if observation.traits and item.get("types"):
        add(
            "traits",
            _set_match(observation.traits, list(item.get("types") or [])),
            observation.traits_confidence,
            0.09,
        )
    if observation.effect_text and item.get("effect"):
        add(
            "effect",
            _text_similarity(observation.effect_text, item.get("effect")),
            observation.effect_confidence,
            0.23,
        )
    if observation.rarity_text and item.get("rarity"):
        add(
            "rarity",
            _best_alias_match(observation.rarity_text, [str(item.get("rarity") or "")]),
            observation.rarity_confidence,
            0.05,
        )

    score = weighted / available if available > 0 else 0.0
    non_number_score = (
        non_number_weighted / non_number_available
        if non_number_available > 0
        else 0.0
    )
    return {
        "identity_score": round(score, 5),
        "identity_evidence_weight": round(available, 5),
        "non_number_identity_score": round(non_number_score, 5),
        "non_number_evidence_weight": round(non_number_available, 5),
        "identity_matches": matches,
    }


def _provider_identity_for_candidate(
    candidate: Mapping[str, Any],
    provider_evidence: list[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    candidate_number = collector_key(candidate.get("card_number"))
    if not candidate_number:
        return None

    eligible = []
    for item in provider_evidence:
        if item.get("retrieval_only"):
            continue
        if collector_key(item.get("base_card_id")) != candidate_number:
            continue
        score = float(item.get("identity_score") or 0.0)
        weight = float(item.get("identity_evidence_weight") or 0.0)
        non_number_score = float(item.get("non_number_identity_score") or 0.0)
        non_number_weight = float(item.get("non_number_evidence_weight") or 0.0)
        if not (
            (score >= 0.88 and weight >= 0.42)
            or (non_number_score >= 0.90 and non_number_weight >= 0.45)
        ):
            continue
        eligible.append(item)
    if not eligible:
        return None

    eligible.sort(
        key=lambda item: (
            -max(
                float(item.get("identity_score") or 0.0),
                float(item.get("non_number_identity_score") or 0.0),
            ),
            -float(item.get("non_number_evidence_weight") or 0.0),
            -float(item.get("visual_similarity") or 0.0),
            str(item.get("provider_id") or ""),
        )
    )
    return eligible[0]


def _provider_support(
    candidate: Mapping[str, Any],
    provider_evidence: list[Mapping[str, Any]],
) -> tuple[float, Mapping[str, Any] | None]:
    acceptance_evidence = [
        item for item in provider_evidence
        if not item.get("retrieval_only")
    ]
    exact = _provider_keys(acceptance_evidence) & _candidate_provider_keys(candidate)
    if exact:
        for item in acceptance_evidence:
            key = (
                str(item.get("provider") or "").casefold(),
                str(item.get("provider_id") or "").casefold(),
            )
            if key in exact:
                return 1.0, item
        return 1.0, None

    identity_item = _provider_identity_for_candidate(candidate, acceptance_evidence)
    candidate_art = _candidate_art(candidate)
    best = 0.0
    best_item: Mapping[str, Any] | None = None

    for item in acceptance_evidence:
        if collector_key(item.get("base_card_id")) != collector_key(candidate.get("card_number")):
            continue
        identity_score = float(item.get("identity_score") or 0.0)
        identity_weight = float(item.get("identity_evidence_weight") or 0.0)
        non_number_score = float(item.get("non_number_identity_score") or 0.0)
        non_number_weight = float(item.get("non_number_evidence_weight") or 0.0)
        identity_strength = max(identity_score, non_number_score)
        if not (
            (identity_score >= 0.88 and identity_weight >= 0.42)
            or (non_number_score >= 0.90 and non_number_weight >= 0.45)
        ):
            continue

        provider_art = str(item.get("art_treatment") or "")
        art = _best_alias_match(provider_art, candidate_art)
        visual = item.get("visual_similarity")
        if provider_art and art < 0.90:
            continue

        if visual is not None:
            support = (
                0.58 * float(visual)
                + 0.27 * identity_strength
                + 0.15 * art
            )
        else:
            support = 0.78 * identity_strength + 0.22 * art

        if support > best:
            best = support
            best_item = item

    if best_item is not None:
        return round(best, 5), best_item

    if identity_item is not None:
        return round(
            max(
                float(identity_item.get("identity_score") or 0.0),
                float(identity_item.get("non_number_identity_score") or 0.0),
            ) * 0.80,
            5,
        ), identity_item

    return 0.0, None


def score_candidate(
    observation: RecognitionObservation,
    candidate: Mapping[str, Any],
    *,
    provider_evidence: list[Mapping[str, Any]] | None = None,
    visual_similarity: float | None = None,
) -> dict[str, Any]:
    # Broad checklists retrieve unseen cards but cannot certify a local printing.
    provider_evidence = [item for item in (provider_evidence or [])
                         if not item.get('library_reference')]
    signals: dict[str, Any] = {}
    hard_rejections: list[str] = []

    identity_contribution = 0.0
    identity_available = 0.0
    printing_contribution = 0.0
    printing_available = 0.0

    def add_identity(weight_key: str, match: float, confidence: float = 1.0) -> None:
        nonlocal identity_contribution, identity_available
        confidence = max(0.0, min(1.0, confidence))
        if confidence <= 0:
            return
        bounded = max(0.0, min(1.0, match))
        weight = WEIGHTS[weight_key]
        effective = weight * confidence
        identity_available += effective
        identity_contribution += effective * bounded

    def add_printing(weight_key: str, match: float, confidence: float = 1.0) -> None:
        nonlocal printing_contribution, printing_available
        confidence = max(0.0, min(1.0, confidence))
        if confidence <= 0:
            return
        bounded = max(0.0, min(1.0, match))
        weight = PRINTING_WEIGHTS[weight_key]
        effective = weight * confidence
        printing_available += effective
        printing_contribution += effective * bounded

    expected_system = SYSTEM_BY_GAME.get(observation.game)
    game_match = (
        expected_system is not None
        and candidate.get("system_code") == expected_system
    )
    signals["game"] = {
        "match": 1.0 if game_match else 0.0,
        "confidence": observation.game_confidence,
        "source": "vision",
    }
    if observation.game != "Unknown":
        add_identity("game", 1.0 if game_match else 0.0, observation.game_confidence)
        if not game_match:
            hard_rejections.append("game mismatch")

    identity_item = _provider_identity_for_candidate(candidate, provider_evidence)
    promo_recovery_item = _promo_marker_recovery_item(
        observation,
        candidate,
        provider_evidence,
    )
    metadata_item = identity_item or promo_recovery_item
    recovered_number = (
        str(metadata_item.get("base_card_id") or "")
        if metadata_item
        else ""
    )
    overall_provider_identity = (
        float(identity_item.get("identity_score") or 0.0)
        if identity_item
        else 0.0
    )
    non_number_provider_identity = (
        float(identity_item.get("non_number_identity_score") or 0.0)
        if identity_item
        else 0.0
    )
    non_number_provider_weight = (
        float(identity_item.get("non_number_evidence_weight") or 0.0)
        if identity_item
        else 0.0
    )
    provider_override = bool(
        identity_item
        and recovered_number
        and non_number_provider_identity >= 0.90
        and non_number_provider_weight >= 0.45
    )
    promo_marker_override = bool(
        promo_recovery_item
        and recovered_number
        and _round1_marker_present(observation)
        and _round1_candidate(candidate)
    )

    observed_number = collector_key(observation.card_number)
    candidate_number = collector_key(candidate.get("card_number"))
    number_match = bool(
        observed_number
        and candidate_number
        and observed_number == candidate_number
    )
    early_provider_name = str(metadata_item.get("name") or "") if metadata_item else ""
    name_agreement = _name_agreement(observation, candidate.get("name"), early_provider_name)
    set_total_tolerated = bool(
        not number_match
        and float(observation.name_confidence or 0.0) >= NAME_CONFLICT_MIN_CONFIDENCE
        and name_agreement is not None
        and name_agreement >= SET_TOTAL_TOLERANCE_MIN_NAME
        and _set_total_only_mismatch(observation.card_number, candidate.get("card_number"))
    )
    number_source: str | None = None
    number_confidence = observation.card_number_confidence
    ocr_conflict = False

    if number_match:
        number_source = "vision"
        add_identity("card_number", 1.0, observation.card_number_confidence)
    elif observed_number:
        if provider_override and collector_key(recovered_number) == candidate_number:
            number_match = True
            number_source = "provider_override"
            number_confidence = non_number_provider_identity
            ocr_conflict = True
            add_identity(
                "card_number",
                non_number_provider_identity,
                max(0.90, non_number_provider_identity),
            )
        elif promo_marker_override and collector_key(recovered_number) == candidate_number:
            number_match = True
            number_source = "promo_marker_recovery"
            number_confidence = 0.92
            ocr_conflict = True
            add_identity("card_number", 0.92, 0.92)
        elif _bare_numerator_match(observation.card_number, candidate.get("card_number")):
            # The catalogue keeps this card's number without its set total: offered for review,
            # never exact (the name and the picture decide between sets sharing that number).
            number_match = True
            number_source = "catalogue_number_without_total"
            number_confidence = min(observation.card_number_confidence, 0.80)
            ocr_conflict = True
            add_identity("card_number", SET_TOTAL_NUMBER_CREDIT, observation.card_number_confidence)
        elif set_total_tolerated:
            # The set total alone disagrees and the printed name agrees: offer
            # the card for review (never exact: OCR conflict, number unresolved).
            number_match = True
            number_source = "set_total_conflict"
            number_confidence = min(observation.card_number_confidence, 0.80)
            ocr_conflict = True
            add_identity(
                "card_number",
                SET_TOTAL_NUMBER_CREDIT,
                observation.card_number_confidence,
            )
        elif (partial_credit := partial_number_credit(observation.card_number, candidate.get("card_number"))) is not None:
            # A partial read ("FB05-0") with the same set prefix: a choice for
            # review, never a resolved number (not an exact-match source).
            number_source = "partial_number"
            number_confidence = min(observation.card_number_confidence, 0.50)
            add_identity("card_number", partial_credit, observation.card_number_confidence)
        else:
            add_identity("card_number", 0.0, observation.card_number_confidence)
            hard_rejections.append("collector number mismatch")
    elif provider_override and collector_key(recovered_number) == candidate_number:
        number_match = True
        number_source = "provider_fingerprint"
        number_confidence = non_number_provider_identity
        add_identity(
            "card_number",
            non_number_provider_identity,
            max(0.90, non_number_provider_identity),
        )
    elif provider_evidence:
        strongest_provider_identity = max(
            (
                max(
                    float(item.get("identity_score") or 0.0),
                    float(item.get("non_number_identity_score") or 0.0),
                )
                for item in provider_evidence
            ),
            default=0.0,
        )
        if strongest_provider_identity >= 0.90:
            add_identity("card_number", 0.0, strongest_provider_identity)

    signals["card_number"] = {
        "match": 1.0 if number_match else (
            partial_number_credit(observation.card_number, candidate.get("card_number")) or 0.0
            if number_source == "partial_number" else 0.0),
        "confidence": round(number_confidence, 5),
        "observed": observation.card_number,
        "candidate": candidate.get("card_number"),
        "recovered": recovered_number or None,
        "source": number_source,
        "ocr_conflict": ocr_conflict,
    }

    signals["promo_marker"] = {
        "match": 1.0 if promo_marker_override else 0.0,
        "available": _round1_marker_present(observation),
        "candidate": _round1_candidate(candidate),
        "source": "visible_marker",
        "provider_id": (
            promo_recovery_item.get("provider_id")
            if promo_recovery_item
            else None
        ),
    }

    observed_language = clean_language(observation.language)
    candidate_language = _candidate_language(candidate)
    if candidate_language is None and metadata_item is not None:
        candidate_language = clean_language(metadata_item.get("language"))
    language_match = bool(
        observed_language
        and candidate_language
        and observed_language == candidate_language
    )
    signals["language"] = {
        "match": 1.0 if language_match else 0.0,
        "confidence": observation.language_confidence,
        "observed": observed_language,
        "candidate": candidate_language,
        "source": (
            "provider"
            if _candidate_language(candidate) is None and candidate_language
            else "catalogue"
        ),
    }
    if observed_language and candidate_language:
        add_identity(
            "language",
            1.0 if language_match else 0.0,
            observation.language_confidence,
        )
        if not language_match:
            hard_rejections.append("language mismatch")

    provider_name = str(metadata_item.get("name") or "") if metadata_item else ""
    local_name_match = _name_similarity(
        observation.name_guess,
        candidate.get("name"),
    )
    provider_name_match = _name_similarity(
        observation.name_guess,
        provider_name,
    )
    name_match = max(local_name_match, provider_name_match)
    signals["name"] = {
        "match": round(name_match, 5),
        "confidence": observation.name_confidence,
        "source": (
            "provider"
            if provider_name_match > local_name_match
            else "catalogue"
        ),
        "candidate": candidate.get("name"),
        "provider_value": provider_name or None,
    }
    if observation.name_guess and (candidate.get("name") or provider_name):
        add_identity("name", name_match, observation.name_confidence)
    if _confident_name_conflict(observation, candidate.get("name"), provider_name):
        # Collector numbers repeat between sets; a clearly different printed
        # name is a different card, however well the number agrees.
        hard_rejections.append("name mismatch")

    set_match = _ratio(observation.set_name_guess, candidate.get("set_name"))
    set_source = "vision"
    if not observation.set_name_guess and identity_item and candidate.get("set_name"):
        set_match = 1.0
        set_source = "catalogue_after_identity"
    signals["set"] = {
        "match": round(set_match, 5),
        "confidence": (
            observation.set_name_confidence
            if observation.set_name_guess
            else (non_number_provider_identity if identity_item else 0.0)
        ),
        "source": set_source,
        "candidate": candidate.get("set_name"),
    }
    if observation.set_name_guess and candidate.get("set_name"):
        add_identity("set", set_match, observation.set_name_confidence)

    rarity_values = _candidate_rarity(candidate)
    provider_rarity = str(metadata_item.get("rarity") or "") if metadata_item else ""
    rarity_match = _best_alias_match(observation.rarity_text, rarity_values)
    rarity_source = "vision"
    if not observation.rarity_text and provider_rarity and rarity_values:
        rarity_match = _best_alias_match(provider_rarity, rarity_values)
        rarity_source = "provider_after_identity"
    signals["rarity"] = {
        "match": round(rarity_match, 5),
        "confidence": (
            observation.rarity_confidence
            if observation.rarity_text
            else (non_number_provider_identity if identity_item else 0.0)
        ),
        "source": rarity_source,
        "candidate_values": rarity_values,
        "provider_value": provider_rarity or None,
    }
    if observation.rarity_text and rarity_values:
        add_identity("rarity", rarity_match, observation.rarity_confidence)

    type_values = _candidate_type(candidate)
    provider_type = str(metadata_item.get("card_type") or "") if metadata_item else ""
    if not type_values and provider_type:
        type_values = [provider_type]
    type_match = _best_alias_match(observation.card_type_text, type_values)
    type_source = "vision"
    if not observation.card_type_text and provider_type:
        type_match = 1.0
        type_source = "provider_after_identity"
    signals["card_type"] = {
        "match": round(type_match, 5),
        "confidence": (
            observation.card_type_confidence
            if observation.card_type_text
            else (non_number_provider_identity if identity_item else 0.0)
        ),
        "source": type_source,
        "candidate_values": type_values,
    }
    if observation.card_type_text and type_values:
        add_identity("card_type", type_match, observation.card_type_confidence)

    provider_support, provider_item = _provider_support(candidate, provider_evidence)
    provider_identity_strength = 0.0
    if provider_item is not None:
        provider_identity_strength = max(
            float(provider_item.get("identity_score") or 0.0),
            float(provider_item.get("non_number_identity_score") or 0.0),
        )

    signals["provider"] = {
        "match": round(provider_support, 5),
        "provider": provider_item.get("provider") if provider_item else None,
        "provider_id": provider_item.get("provider_id") if provider_item else None,
        "base_card_id": provider_item.get("base_card_id") if provider_item else None,
        "art_treatment": provider_item.get("art_treatment") if provider_item else None,
        "image_url": provider_item.get("image_url") if provider_item else None,
        "identity_score": (
            provider_item.get("identity_score") if provider_item else None
        ),
        "non_number_identity_score": (
            provider_item.get("non_number_identity_score") if provider_item else None
        ),
        "identity_evidence_weight": (
            provider_item.get("identity_evidence_weight") if provider_item else None
        ),
        "non_number_evidence_weight": (
            provider_item.get("non_number_evidence_weight") if provider_item else None
        ),
        "source": "provider",
    }
    if provider_evidence:
        add_identity(
            "provider",
            provider_identity_strength if provider_item else 0.0,
            1.0,
        )

    learning_similarity_raw = candidate.get("learning_visual_similarity")
    learning_count = int(candidate.get("learning_example_count") or 0)
    learning_similarity = (
        max(0.0, min(1.0, float(learning_similarity_raw)))
        if learning_similarity_raw is not None
        else 0.0
    )
    learning_identity_eligible = learning_count >= 1 and learning_similarity >= 0.90
    signals["learning"] = {
        "match": round(learning_similarity, 5),
        "available": learning_count > 0,
        "example_count": learning_count,
        "eligible_for_identity": learning_identity_eligible,
        "source": "human_verified_scans",
    }
    if learning_identity_eligible:
        # Confidence rises slowly with repeated verified examples and stays bounded.
        learning_confidence = min(1.0, 0.75 + 0.05 * min(learning_count, 5))
        add_identity("learning", learning_similarity, learning_confidence)

    promotion_match, promotion_observed, promotion_key = _promotion_match(
        observation,
        candidate,
    )
    signals["promotion"] = {
        "match": round(promotion_match, 5),
        "available": promotion_observed,
        "observed": _observed_promotion_marker(observation),
        "candidate": promotion_key,
        "source": "visible_marker",
    }
    if promotion_observed:
        add_printing(
            "promotion",
            promotion_match,
            max(observation.art_treatment_confidence, 0.90),
        )

    art_values = _candidate_art(candidate)
    provider_art = str(provider_item.get("art_treatment") or "") if provider_item else ""
    art_match = _best_alias_match(observation.art_treatment_text, art_values)
    art_source = "vision"
    if not observation.art_treatment_text and provider_art and art_values:
        art_match = _best_alias_match(provider_art, art_values)
        art_source = "provider"
    signals["art"] = {
        "match": round(art_match, 5),
        "confidence": (
            observation.art_treatment_confidence
            if observation.art_treatment_text
            else (provider_identity_strength if provider_art else 0.0)
        ),
        "candidate_values": art_values,
        "source": art_source,
    }
    if observation.art_treatment_text and art_values:
        add_printing("art", art_match, observation.art_treatment_confidence)

    finish_values = _candidate_finish(candidate)
    finish_match = _best_alias_match(observation.finish_text, finish_values)
    signals["finish"] = {
        "match": round(finish_match, 5),
        "confidence": observation.finish_confidence,
        "candidate_values": finish_values,
        "source": "vision",
    }
    if observation.finish_text and finish_values:
        add_printing("finish", finish_match, observation.finish_confidence)

    exact_provider_print = False
    if provider_item is not None:
        provider_key = (
            str(provider_item.get("provider") or "").casefold(),
            str(provider_item.get("provider_id") or "").casefold(),
        )
        exact_provider_print = provider_key in _candidate_verified_provider_keys(candidate)
        if exact_provider_print:
            add_printing("provider_print", 1.0)

    signals["provider_print"] = {
        "match": 1.0 if exact_provider_print else 0.0,
        "available": provider_item is not None,
        "source": "provider_mapping",
    }

    provider_visual_raw = (
        float(provider_item.get("visual_similarity"))
        if provider_item and provider_item.get("visual_similarity") is not None
        else None
    )
    # Provider imagery may prove an exact printing only when the provider row maps
    # to this exact catalogue printing. A same-card/base-art image is not enough.
    provider_visual = provider_visual_raw if exact_provider_print else None

    reference_index_raw = candidate.get("reference_index_similarity")
    reference_index_similarity = (
        max(0.0, min(1.0, float(reference_index_raw)))
        if reference_index_raw is not None
        else None
    )
    reference_index_trust = str(candidate.get("reference_index_trust") or "")
    signals["visual_retrieval"] = {
        "match": round(float(reference_index_similarity or 0.0), 5),
        "available": reference_index_similarity is not None,
        "trust": reference_index_trust or None,
        "media_asset_id": (
            str(candidate.get("reference_index_media_asset_id"))
            if candidate.get("reference_index_media_asset_id") is not None
            else None
        ),
        "fingerprint_version": candidate.get("reference_index_fingerprint_version"),
        "source": "persistent_reference_index",
    }

    reference_image_approved = (
        str(candidate.get("reference_image_approval_status") or "") == "APPROVED"
    )
    catalogue_visual = (
        float(visual_similarity)
        if visual_similarity is not None and reference_image_approved
        else None
    )
    persistent_verified_visual = (
        reference_index_similarity
        if reference_index_trust == "VERIFIED"
        else None
    )

    # One prior verified scan can help identity ranking. Exact-printing visual
    # evidence is stricter: require repeated examples and very high similarity.
    learning_printing_visual = (
        learning_similarity
        if learning_count >= 2 and learning_similarity >= 0.94
        else None
    )
    eligible_visuals = [
        ("approved_reference_image", catalogue_visual),
        ("verified_reference_index", persistent_verified_visual),
        ("exact_provider_image", provider_visual),
        ("human_verified_scans", learning_printing_visual),
    ]
    usable_visuals = [
        (source, value)
        for source, value in eligible_visuals
        if value is not None
    ]
    if usable_visuals:
        visual_source, effective_visual = max(
            usable_visuals,
            key=lambda item: float(item[1]),
        )
        visual = max(0.0, min(1.0, float(effective_visual)))
        visual_available = True
    else:
        visual_source = "unverified_or_unavailable"
        visual = 0.0
        visual_available = False

    provisional_visual = max(
        [
            float(value)
            for value in (
                visual_similarity,
                provider_visual_raw,
                reference_index_similarity,
            )
            if value is not None
        ],
        default=0.0,
    )
    signals["visual"] = {
        "match": round(visual, 5),
        "available": visual_available,
        "source": visual_source,
        "provisional_match": round(provisional_visual, 5),
    }
    if visual_available:
        add_printing("visual", visual)

    identity_score = (
        identity_contribution / identity_available
        if identity_available > 0
        else 0.0
    )
    printing_score = (
        printing_contribution / printing_available
        if printing_available > 0
        else 0.0
    )

    signals["identity_confidence"] = {
        "match": round(identity_score, 5),
        "evidence_weight": round(identity_available, 5),
    }
    signals["printing_confidence"] = {
        "match": round(printing_score, 5),
        "evidence_weight": round(printing_available, 5),
    }

    return {
        "score": round(max(0.0, min(1.0, identity_score)), 5),
        "printing_score": round(max(0.0, min(1.0, printing_score)), 5),
        "evidence_weight": round(identity_available, 5),
        "printing_evidence_weight": round(printing_available, 5),
        "ocr_card_number_conflict": ocr_conflict,
        "hard_rejected": bool(hard_rejections),
        "rejection_reasons": hard_rejections,
        "signals": signals,
    }


async def load_catalogue_candidates(
    connection,
    observation: RecognitionObservation,
    *,
    provider_evidence: list[Mapping[str, Any]] | None = None,
    learning_catalogue_ids: list[Any] | None = None,
    reference_catalogue_ids: list[Any] | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    system_code = SYSTEM_BY_GAME.get(observation.game)
    if not system_code:
        return []

    number = catalogue_number_key(observation.card_number)
    normalized_name = _compact(_name_core(observation.name_guess))
    provider_numbers = sorted(
        {
            catalogue_number_key(item.get("base_card_id"))
            for item in (provider_evidence or [])
            if collector_key(item.get("base_card_id"))
            and (
                float(item.get("identity_score") or 0.0) >= 0.82
                or float(item.get("non_number_identity_score") or 0.0) >= 0.88
                or (
                    item.get("visual_similarity_source") == "provider_reference_index"
                    and float(item.get("visual_similarity") or 0.0) >= 0.82
                )
            )
        }
    )

    params: list[Any] = [system_code]
    filters = ["pr.system_code=$1", "p.product_type='CARD'"]
    identity_filters: list[str] = []

    if number:
        params.append(number)
        identity_filters.append(f"{CATALOGUE_NUMBER_KEY_SQL}=${len(params)}")
        if "/" in number and number.split("/", 1)[0].isdecimal():
            # The same card kept without its set total ("58" for "58/102"); see _bare_numerator_match.
            params.append(number.split("/", 1)[0])
            identity_filters.append(f"{CATALOGUE_NUMBER_KEY_SQL}=${len(params)}")
    if normalized_name:
        params.append(normalized_name)
        identity_filters.append(
            "upper(regexp_replace(coalesce(p.name,''), '[^A-Za-z0-9]', '', 'g')) "
            f"like '%' || ${len(params)} || '%'"
        )
    if provider_numbers:
        params.append(provider_numbers)
        identity_filters.append(f"{CATALOGUE_NUMBER_KEY_SQL} = any(${len(params)}::text[])")
    if learning_catalogue_ids:
        params.append(list(dict.fromkeys(learning_catalogue_ids)))
        identity_filters.append(
            f"p.id = any(${len(params)}::uuid[])"
        )
    if reference_catalogue_ids:
        params.append(list(dict.fromkeys(reference_catalogue_ids)))
        identity_filters.append(
            f"p.id = any(${len(params)}::uuid[])"
        )
    if not identity_filters:
        return []

    filters.append("(" + " or ".join(identity_filters) + ")")
    params.append(limit)

    rows = await connection.fetch(
        f"""
        select
            p.id as catalogue_id,p.game,p.name,p.set_name,p.card_number,
            p.variant,p.rarity,p.language,pr.system_code,pr.identity_status,
            cp.printing_key,cp.identity_status as printing_identity_status,
            coalesce(cp.attributes,'{{}}'::jsonb) as printing_attributes,
            coalesce(t.taxonomy,'[]'::jsonb) as taxonomy,
            coalesce(pm.provider_mappings,'[]'::jsonb) as provider_mappings,
            case when pr.attributes->>'source'='HUMAN_SELECTED_REFERENCE' then jsonb_build_object(
                'provider',pr.attributes->>'provider',
                'provider_id',pr.attributes->>'provider_id',
                'language',pr.attributes->>'provider_language'
            ) end as human_selected_provider,
            m.public_source_url as reference_image_url,
            m.media_asset_id as reference_media_asset_id,
            m.approval_status as reference_image_approval_status,
            m.source_provider,m.provider_asset_id,m.media_language,
            coalesce(inv.languages,'[]'::jsonb) as inventory_languages,
            inv.max_known_value_minor,inv.has_graded_copy
        from tcg.catalogue_products p
        join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
        left join tcg.card_printings cp on cp.catalogue_id=p.id
        left join lateral (
            select jsonb_agg(
                jsonb_build_object(
                    'dimension_code',a.dimension_code,
                    'value_code',a.value_code,
                    'display_name',v.display_name,
                    'verification_status',a.verification_status,
                    'source_kind',a.source_kind
                )
                order by a.dimension_code,a.is_primary desc,a.value_code
            ) as taxonomy
            from tcg.catalogue_taxonomy_assignments a
            join tcg.taxonomy_values v
              on v.system_code=a.system_code
             and v.scope_kind=a.scope_kind
             and v.dimension_code=a.dimension_code
             and v.value_code=a.value_code
            where a.catalogue_id=p.id
        ) t on true
        left join lateral (
            select jsonb_agg(
                jsonb_build_object(
                    'source_provider',x.source_provider,
                    'provider_id',x.provider_id,
                    'provider_variant_key',x.provider_variant_key,
                    'provider_language',x.provider_language,
                    'match_status',x.match_status,
                    'verification_basis',x.verification_basis,
                    'confidence',x.confidence
                )
                order by
                  case x.match_status when 'VERIFIED' then 0 when 'REVIEW' then 1 else 2 end,
                  x.source_provider,x.provider_id
            ) as provider_mappings
            from tcg.provider_catalogue_mappings x
            where x.catalogue_id=p.id
              and x.match_status <> 'REJECTED'
        ) pm on true
        left join lateral (
            select
                ma.id as media_asset_id,ma.public_source_url,
                ma.approval_status,ma.source_provider,ma.provider_asset_id,
                ma.media_language
            from tcg.media_assets ma
            where ma.catalogue_id=p.id
              and ma.scope='CANONICAL_CARD'
              and ma.side='FRONT'
              and ma.source_status='ACTIVE'
              and ma.rights_status='VERIFIED'
              and ma.public_source_url is not null
            order by
                case ma.approval_status when 'APPROVED' then 0 else 1 end,
                ma.created_at desc
            limit 1
        ) m on true
        left join lateral (
            select
                to_jsonb(array_agg(distinct i.language)
                    filter (where i.language is not null)) as languages,
                max(greatest(
                    coalesce(i.market_value_minor,0),
                    coalesce(i.recommended_retail_minor,0),
                    coalesce(i.store_price_minor,0)
                )) as max_known_value_minor,
                bool_or(i.grading_company is not null and i.grade is not null)
                    as has_graded_copy
            from tcg.inventory_items i
            where i.catalogue_id=p.id
              and i.status in ('DRAFT','INSPECTION','APPROVED','RESERVED')
        ) inv on true
        where {" and ".join(filters)}
        order by p.name,p.set_name,p.variant,p.id
        limit ${len(params)}
        """,
        *params,
    )
    return [dict(row) for row in rows]


TCGDEX_VARIANT_CONCURRENCY = 3


def _pokemon_variant_from_observation(observation: RecognitionObservation) -> list[str]:
    finish = _alias(observation.finish_text)
    if finish == "reverse holofoil":
        return ["Reverse Holofoil"]
    if finish == "holofoil":
        return ["Holofoil"]
    if finish == "normal":
        return ["Normal"]
    return ["Normal", "Holofoil", "Reverse Holofoil"]


async def discover_provider_evidence(
    observation: RecognitionObservation,
    *,
    tcgdex: TcgDexClient | None = None,
    punk: PunkRecordsClient | None = None,
    cardtrader: CardTraderClient | None = None,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    if (
        observation.game == "Pokemon"
        and observation.language in {"English", "Japanese"}
        and observation.card_number
        and observation.set_name_guess
    ):
        client = tcgdex or TcgDexClient()
        seen: set[tuple[str, str]] = set()
        # Task 17c: the finishes are looked up together (bounded), then read
        # back in the same order as before, so the evidence is identical.
        lookup_slots = asyncio.Semaphore(TCGDEX_VARIANT_CONCURRENCY)

        async def _resolve_variant(variant: str):
            async with lookup_slots:
                try:
                    return await client.resolve_card(
                        language=observation.language,
                        set_name=observation.set_name_guess,
                        card_number=observation.card_number,
                        variant=variant,
                    ), None
                except TcgDexApiError as exc:
                    return None, exc

        variants = _pokemon_variant_from_observation(observation)
        outcomes = await asyncio.gather(*(_resolve_variant(variant) for variant in variants))
        for variant, (result, exc) in zip(variants, outcomes):
            if exc is not None:
                errors.append(
                    {
                        "provider": "TCGdex",
                        "reason": exc.detail,
                        "retryable": exc.retryable,
                    }
                )
                continue
            if not result.get("resolved"):
                continue
            key = (
                str(result.get("provider_id") or ""),
                str(result.get("finish_key") or variant),
            )
            if key in seen:
                continue
            seen.add(key)
            # Both languages use the same provider evidence contract. TCGdex
            # has one artwork per card, shared by several physical finishes.
            item = dict(result)
            item.update({
                "name": result.get("provider_name"),
                "rarity": result.get("provider_rarity"),
                "card_type": result.get("provider_category"),
                "language": observation.language,
                "base_card_id": result.get("card_number") or observation.card_number,
                "set_name": result.get("set_name") or observation.set_name_guess,
                "finish": result.get("finish_key"),
                "shared_finish_artwork": True,
            })
            item.update(_provider_identity_fingerprint(observation, item))
            items.append(item)

    elif (
        observation.game == "One Piece"
        and observation.language in {"English", "Japanese"}
        and (observation.card_number or observation.name_guess)
    ):
        provider_number = observation.card_number or None
        if (
            observation.card_number_confidence < 0.55
            or (
                observation.card_number_confidence < 0.85
                and _round1_marker_present(observation)
            )
        ):
            # Keep the uncertain OCR value in the evidence model, but do not let
            # it bias provider shortlists away from stronger visual/gameplay clues.
            provider_number = None

        async def _punk_candidates() -> list[dict[str, Any]]:
            client = punk or PunkRecordsClient()
            try:
                return await client.find_candidates(
                    language=observation.language,
                    card_number=provider_number,
                    name=observation.name_guess or None,
                    cost=observation.cost,
                    power=observation.power,
                    card_type=observation.card_type_text or None,
                    colors=observation.colors,
                    limit=24,
                )
            except PunkRecordsError as exc:
                errors.append(
                    {
                        "provider": "Punk Records",
                        "reason": exc.detail,
                        "retryable": exc.retryable,
                    }
                )
                return []

        async def _cardtrader_candidates() -> list[dict[str, Any]]:
            if cardtrader is None:
                return []
            try:
                return await discover_one_piece_cardtrader_candidates(
                    observation,
                    cardtrader,
                )
            except CardTraderApiError as exc:
                errors.append(
                    {
                        "provider": "CardTrader",
                        "reason": exc.detail,
                        "retryable": exc.retryable,
                    }
                )
                return []

        punk_items, cardtrader_items = await asyncio.gather(
            _punk_candidates(),
            _cardtrader_candidates(),
        )
        items.extend(punk_items)
        items.extend(cardtrader_items)

        enriched: list[dict[str, Any]] = []
        for item in items:
            identity = _provider_identity_fingerprint(observation, item)
            item.update(identity)
            enriched.append(item)
        enriched.sort(
            key=lambda item: (
                -max(
                    float(item.get("identity_score") or 0.0),
                    float(item.get("non_number_identity_score") or 0.0),
                    float(item.get("retrieval_score") or 0.0),
                ),
                -float(item.get("non_number_evidence_weight") or 0.0),
                str(item.get("provider") or ""),
                str(item.get("provider_id") or ""),
            )
        )
        items = enriched[:24]

    return {"items": items, "errors": errors}


def _likeliest_first(items: list[dict[str, Any]], score_key: str) -> list[dict[str, Any]]:
    """Order items by their current score, best first (stable for ties)."""
    return sorted(items, key=lambda item: -float(item.get(score_key) or 0.0))


async def attach_visual_evidence(
    source_hashes: tuple[int, ...],
    candidates: list[dict[str, Any]],
    *,
    max_candidates: int = 8,
) -> None:
    semaphore = asyncio.Semaphore(4)
    remote_candidates: list[dict[str, Any]] = []

    for candidate in candidates:
        indexed_similarity = candidate.get("reference_index_similarity")
        indexed_asset = candidate.get("reference_index_media_asset_id")
        selected_asset = candidate.get("reference_media_asset_id")
        if (
            indexed_similarity is not None
            and indexed_asset is not None
            and selected_asset is not None
            and str(indexed_asset) == str(selected_asset)
        ):
            candidate["visual_similarity"] = float(indexed_similarity)
            candidate["visual_similarity_source"] = "persistent_reference_index"
            continue
        remote_candidates.append(candidate)

    async def one(candidate: dict[str, Any]) -> None:
        url = str(candidate.get("reference_image_url") or "").strip()
        if not url:
            candidate["visual_similarity"] = None
            candidate["visual_similarity_source"] = None
            return
        async with semaphore:
            with reference_download_label(f"catalogue:{candidate.get('catalogue_id')}"):
                reference = await reference_image_hashes(url)
        candidate["visual_similarity"] = (
            hash_similarity(source_hashes, reference) if reference else None
        )
        candidate["visual_similarity_source"] = "remote_reference_image"

    # The same candidates as before; the likeliest are downloaded first, so a
    # scan's download budget (recognition_images.ReferenceDownloadBudget)
    # skips the least likely ones, never the best.
    await asyncio.gather(*[one(candidate) for candidate in _likeliest_first(
        remote_candidates[:max_candidates], "retrieval_score",
    )])
    for candidate in remote_candidates[max_candidates:]:
        candidate["visual_similarity"] = None
        candidate["visual_similarity_source"] = None


# Scan test 4 Dec: a Vegeta FB05-039 read as "FB05-030" (number 0.79, name
# 0.99). FB05-030 is Son Goku, and the right card, one digit away in the same
# set, was never picture-compared. When a clearly read name disagrees with the
# card the read number names, that name's printings in the same set whose
# number is one character away are compared first and offered first. Never an
# automatic answer: the run carries NUMBER_NAME_CONFLICT.
NUMBER_NAME_CONFLICT = "NUMBER_NAME_CONFLICT"
NUMBER_NAME_MIN_NAME_CONFIDENCE = 0.90


def _printed_number(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _number_set(number: str) -> str:
    """The set part of a printed number: before the last hyphen, or after the slash."""
    if "-" in number:
        return number.rsplit("-", 1)[0]
    if "/" in number:
        return number.split("/", 1)[1]
    return ""


def _one_character_apart(left: str, right: str) -> bool:
    if left == right or abs(len(left) - len(right)) > 1:
        return False
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right)) == 1
    shorter, longer = sorted((left, right), key=len)
    return any(longer[:index] + longer[index + 1:] == shorter for index in range(len(longer)))


def _names(observation: RecognitionObservation) -> set[str]:
    return {name.strip().casefold() for name in (observation.name_guess, observation.name_english_guess) if name.strip()}


def _item_names(item: Mapping[str, Any]) -> set[str]:
    """The item's name, and the same name without a bracketed suffix.

    Phone test 6 Dec 2026: the catalogue's "Kaido (Event Pack Vol. 9)" did not count as
    "Kaido", so a false number/name conflict put P-010 Kaido ahead of the read P-040.
    """
    raw = " ".join(str(item.get("name") or "").split())
    bare = " ".join(re.sub(r"\([^()]*\)", " ", raw).split())
    return {name.casefold() for name in (raw, bare) if name}


def _item_number(item: Mapping[str, Any]) -> str:
    return _printed_number(item.get("base_card_id") or item.get("card_number"))


def number_name_conflict(
    observation: RecognitionObservation,
    items: list[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """The same-set printings of the read name one character from the read number.

    Empty unless the name is read clearly, the read number names at least one
    card, and none of those cards carries the read name.
    """
    names, read = _names(observation), _printed_number(observation.card_number)
    if (not names or not read or observation.name_confidence < NUMBER_NAME_MIN_NAME_CONFIDENCE
            or not _number_set(read)):
        return []
    named = lambda item: bool(_item_names(item) & names)
    exact = [item for item in items if _item_number(item) == read]
    if not exact or any(named(item) for item in exact):
        return []
    # Video review 6 Dec 2026: a number read below LOW_NUMBER_CONFIDENCE is not evidence of the
    # set or the digits (BT18-097 Bulma read as BT19-107 at 0.48; FB07-010 Son Goku : DA read as
    # FB06-119 at 0.43), so every printing of the clearly read name is offered first.
    if observation.card_number_confidence < LOW_NUMBER_CONFIDENCE:
        return [item for item in items if named(item) and _item_number(item) and _item_number(item) != read]
    return [item for item in items
            if named(item) and _number_set(_item_number(item)) == _number_set(read)
            and _one_character_apart(_item_number(item), read)]


NUMBER_SLIP_MIN_NAME_CONFIDENCE = 0.95
NUMBER_SLIP_MAX_NUMBER_CONFIDENCE = 0.95
# Below this the read number is a guess: the clearly read name decides what is offered (never taken).
LOW_NUMBER_CONFIDENCE = 0.50


def _unpadded(number: str) -> str:
    """Zero padding dropped on each part (044/080 -> 44/80, OP05-007 -> OP05-7)."""
    return re.sub(r"(?<![A-Z0-9])0+(?=\d)|(?<=[/-])0+(?=\d)", "", number)


def _number_slip(read: str, printed: str) -> bool:
    """Same length and at most two characters different: a misread, not another card's number.

    Phone test 7 Dec 2026 (Mega Zygarde ex, Japanese 046/80): read as 044/080, the right card was refused
    for the number while number-less library rows came first. Padding is ignored before comparing."""
    read, printed = _unpadded(read or ""), _unpadded(printed or "")
    return bool(read and printed and read != printed and len(read) == len(printed)
                and sum(a != b for a, b in zip(read, printed)) <= 2)


LANGUAGE_CONFLICT = "LANGUAGE_CONFLICT"
LANGUAGE_ONLY_MIN_NUMBER_CONFIDENCE = 0.80


def lift_language_only(observation: RecognitionObservation, ranked: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Offer first, for review, the card whose number and name were read but whose language differs.

    Test 6 Dec 2026: Korean Goomy 064/083 and Tauros 067/083 matched the catalogue's Japanese
    printings by number and English name, but "language mismatch" alone hid them; Kaido P-040 (read
    alike by both readers) exists only in Japanese and was pushed out of the list. Such a printing is
    kept and put first, marked language_conflict: never exact, never auto-accepted, the seller decides.
    """
    read, names = collector_key(observation.card_number), _names(observation)
    if not read or not names or observation.card_number_confidence < LANGUAGE_ONLY_MIN_NUMBER_CONFIDENCE:
        return ranked
    def number(item):
        card = item.get("candidate_snapshot") or {}
        return collector_key(card.get("card_number") or card.get("base_card_id"))
    def named(item):
        return bool(_item_names(item.get("candidate_snapshot") or {}) & names)
    if any(not item["hard_rejected"] and number(item) == read and named(item) for item in ranked):
        return ranked                                   # a printing in the read language already agrees
    lifted = [item for item in ranked
              if item["hard_rejected"] and list(item.get("rejection_reasons") or []) == ["language mismatch"]
              and number(item) == read and named(item)]
    for item in lifted:
        item.update(hard_rejected=False, rejection_reasons=[], language_conflict=True)
    if not lifted:
        return ranked
    chosen = {id(item) for item in lifted}
    return lifted + [item for item in ranked if id(item) not in chosen]


CLEAR_NUMBER_CONFIDENCE = 0.95
# A number read at this or more counts when the row also carries the name read at 0.95 or more.
NAMED_NUMBER_CONFIDENCE = 0.30


def prefer_read_number(observation: RecognitionObservation, ranked: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A number read clearly comes first: its printings are shown before cards with other numbers.

    Test 6 Dec 2026 (21:17): Mega Manectric ex 032/063 was read at 0.97, but the picture match put the
    same-name 077/63 first. The printings that carry the read number are marked read_number_match;
    candidate_display_order shows them first. Nothing else changes (never exact by itself).
    """
    read = collector_key(observation.card_number)
    if not read:
        return ranked
    # Phone test 7 Dec 2026 (Kaido P-040 read at 0.40, name at 0.99): number-less library rows of
    # ST04-003 came first. A number read less clearly still counts when the same row also carries the
    # clearly read name: two readings agreeing on one printing.
    names_only = observation.card_number_confidence < CLEAR_NUMBER_CONFIDENCE
    if names_only and (observation.card_number_confidence < NAMED_NUMBER_CONFIDENCE
                       or observation.name_confidence < NUMBER_SLIP_MIN_NAME_CONFIDENCE):
        return ranked
    names = _names(observation)
    def carries(item):
        card = item.get("candidate_snapshot") or {}
        number = card.get("card_number") or card.get("base_card_id")
        if names_only:                      # the exact number and the name, never a bare numerator
            return collector_key(number) == read and bool(_item_names(card) & names)
        return collector_key(number) == read or _bare_numerator_match(observation.card_number, number)
    viable = [item for item in ranked if not item["hard_rejected"]]
    order = sorted(viable, key=lambda item: (-float(item.get("score") or 0)))
    first_match = next((i for i, item in enumerate(order) if carries(item)), None)
    if not first_match:                     # none carries it, or one already comes first: nothing to change
        return ranked
    for item in viable:
        if carries(item):
            item["read_number_match"] = True
    for item in viable:
        if not carries(item):
            item.setdefault("read_number_match", False)
    return ranked


def lift_number_slips(observation: RecognitionObservation, ranked: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Offer, for review, a card whose printed name was read clearly but whose number was misread.

    Scan test 4 Dec (Dragon Ball Masters): "Cell, Hellish Hellraiser" was read at
    0.99 with number BT18-061; the catalogue's BT18-051 Cell was the first
    candidate but was hard-rejected for "collector number mismatch" alone, so the
    scan said no match. Five scans went this way. Such a candidate is now kept as
    a review choice (number unresolved, never exact), unless a candidate already
    agrees with both the read name and the read number.
    """
    names, read = _names(observation), _printed_number(observation.card_number)
    guessed = observation.card_number_confidence < LOW_NUMBER_CONFIDENCE
    name_floor = NUMBER_NAME_MIN_NAME_CONFIDENCE if guessed else NUMBER_SLIP_MIN_NAME_CONFIDENCE
    # A number read at 0.95 or more is trusted (tonight's misreads were read at 0.57 to 0.90).
    if (not names or not read or observation.name_confidence < name_floor
            or observation.card_number_confidence >= NUMBER_SLIP_MAX_NUMBER_CONFIDENCE):
        return ranked
    def named(item):
        return bool(_item_names(item.get("candidate_snapshot") or {}) & names)
    def number(item):
        return _printed_number((item.get("candidate_snapshot") or {}).get("card_number"))
    if any(not item["hard_rejected"] and named(item) and number(item) == read for item in ranked):
        return ranked
    lifted = False
    for item in ranked:
        if (item["hard_rejected"] and list(item.get("rejection_reasons") or []) == ["collector number mismatch"]
                and named(item) and (_number_slip(read, number(item)) or (guessed and number(item)))):
            item.update(hard_rejected=False, rejection_reasons=[], number_name_conflict=True)
            card_signal = (item.get("signals") or {}).get("card_number")
            if isinstance(card_signal, dict):
                card_signal["ocr_conflict"] = True
            lifted = True
    if lifted:
        ranked.sort(key=lambda item: (item["hard_rejected"], -float(item["score"]),
                                      -float(item.get("printing_score") or 0.0), str(item.get("candidate_key") or "")))
    return ranked


def number_name_conflict_order(
    observation: RecognitionObservation,
    candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """Offer the near-number printings of the read name first, when the conflict holds."""
    snapshots = [candidate.get("candidate_snapshot") or {} for candidate in candidates]
    near = {id(snapshot) for snapshot in number_name_conflict(observation, snapshots)}
    if not near:
        return candidates, False
    ordered = sorted(
        enumerate(candidates),
        key=lambda pair: (bool(pair[1].get("hard_rejected")), id(snapshots[pair[0]]) not in near, pair[0]),
    )
    return [candidate for _, candidate in ordered], True


def _provider_visual_shortlist(
    provider_evidence: list[dict[str, Any]],
    *,
    max_candidates: int = 8,
) -> list[dict[str, Any]]:
    """Keep remote image work focused on provider rows that can still affect identity.

    Strong provider fingerprints are enough to recover a card number. Medium rows are
    useful as nearby visual alternatives. Low-relevance same-character rows remain in
    textual evidence but do not spend network time on artwork downloads.
    """
    strong: list[dict[str, Any]] = []
    medium: list[dict[str, Any]] = []
    for item in provider_evidence:
        identity = float(item.get("identity_score") or 0.0)
        non_number = float(item.get("non_number_identity_score") or 0.0)
        if identity >= 0.80 or non_number >= 0.88:
            strong.append(item)
        elif identity >= 0.65 or non_number >= 0.78:
            medium.append(item)

    selected = [*strong, *medium][:max_candidates]
    if selected:
        return selected

    # If provider text evidence is weak across the board, retain a small visual
    # fallback rather than removing image evidence entirely.
    return provider_evidence[: min(max_candidates, 4)]


async def attach_provider_visual_evidence(
    source_hashes: tuple[int, ...],
    provider_evidence: list[dict[str, Any]],
    *,
    max_candidates: int = 8,
    first: list[dict[str, Any]] | None = None,
) -> None:
    semaphore = asyncio.Semaphore(4)
    shortlist = _provider_visual_shortlist(
        provider_evidence,
        max_candidates=max_candidates,
    )
    # Rows that must be compared whatever their text score (number_name_conflict), at most four.
    priority = list((first or [])[:4])
    priority_ids = {id(item) for item in priority}
    selected = [*priority, *[item for item in shortlist if id(item) not in priority_ids]]
    selected_ids = {id(item) for item in selected}

    async def one(item: dict[str, Any]) -> None:
        if (
            item.get("visual_similarity") is not None
            and item.get("visual_similarity_source") == "provider_reference_index"
        ):
            return
        url = str(item.get("image_url") or "").strip()
        if not url:
            item["visual_similarity"] = None
            item["visual_similarity_source"] = None
            return
        async with semaphore:
            with reference_download_label(f"provider:{item.get('provider')}:{item.get('provider_id')}"):
                reference = await reference_image_hashes(url)
        item["visual_similarity"] = (
            hash_similarity(source_hashes, reference) if reference else None
        )
        item["visual_similarity_source"] = (
            "remote_provider_image" if item["visual_similarity"] is not None else None
        )

    await asyncio.gather(*[one(item) for item in [*priority, *_likeliest_first(selected[len(priority):], "identity_score")]])
    for item in provider_evidence:
        if (
            id(item) not in selected_ids
            and item.get("visual_similarity_source") != "provider_reference_index"
        ):
            item["visual_similarity"] = None
            item["visual_similarity_source"] = None



def visual_work_short_circuit_reason(
    observation: RecognitionObservation,
    inventory_context: Mapping[str, Any] | None = None,
) -> str | None:
    """Return only gates that make EXACT_CANDIDATE impossible regardless of image comparison.

    This is intentionally conservative: it never clears or replaces an identity gate.
    It only avoids remote reference-image work after an irreversible human-review gate
    is already present. Candidate/provider text evidence and verified-learning evidence
    still run so reviewers receive a useful shortlist.
    """
    if observation.game_confidence < 0.90:
        return "LOW_GAME_CONFIDENCE"
    if observation.language == "Unknown" or observation.language_confidence < 0.85:
        return "LANGUAGE_UNCERTAIN"
    if observation.image_quality == "POOR":
        return "POOR_IMAGE_QUALITY"
    if observation.counterfeit_concerns:
        return "POTENTIAL_COUNTERFEIT_REVIEW"
    if inventory_context and (
        inventory_context.get("grading_company") or inventory_context.get("grade")
    ):
        return "GRADED_ITEM_REVIEW"
    return None

def _mapped_provider_keys(
    catalogue_candidates: list[Mapping[str, Any]],
) -> set[tuple[str, str]]:
    """Return provider identities already represented by local catalogue printings."""

    keys: set[tuple[str, str]] = set()
    for candidate in catalogue_candidates:
        provider = _norm(candidate.get("source_provider"))
        provider_id = str(candidate.get("provider_asset_id") or "").strip()
        if provider and provider_id:
            keys.add((provider, provider_id))
        link = _human_selected_provider(candidate)
        if link:
            keys.add((_norm(link[0]), link[1]))

        mappings = candidate.get("provider_mappings")
        if not isinstance(mappings, list):
            continue
        for mapping in mappings:
            if not isinstance(mapping, Mapping):
                continue
            if _norm(mapping.get("match_status")) == "rejected":
                continue
            source_provider = _norm(mapping.get("source_provider"))
            mapped_id = str(mapping.get("provider_id") or "").strip()
            if source_provider and mapped_id:
                keys.add((source_provider, mapped_id))
    return keys


def _provider_only_candidates(
    observation: RecognitionObservation,
    provider_evidence: list[Mapping[str, Any]],
    *,
    catalogue_candidates: list[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Rank genuinely unmapped provider alternatives by independent evidence.

    A provider row that is already explicitly mapped to one of the local catalogue
    candidates is not "provider-only" and must not be shown as a duplicate candidate.

    Strong non-number evidence is allowed to keep an external candidate competitive
    when tiny collector-number OCR is wrong. It can force review, but it can never
    become an exact catalogue match until a local catalogue mapping exists.
    """

    output: list[dict[str, Any]] = []
    observed_number = collector_key(observation.card_number)
    observed_language = clean_language(observation.language)
    mapped_keys = _mapped_provider_keys(list(catalogue_candidates or []))

    for item in provider_evidence:
        provider = str(item.get("provider") or "").strip()
        provider_id = str(item.get("provider_id") or "").strip()
        if not provider or not provider_id:
            continue
        if (_norm(provider), provider_id) in mapped_keys:
            continue

        identity_score = max(
            0.0,
            min(1.0, float(item.get("identity_score") or 0.0)),
        )
        non_number_identity_score = max(
            0.0,
            min(1.0, float(item.get("non_number_identity_score") or 0.0)),
        )
        identity_evidence_weight = max(
            0.0,
            min(1.0, float(item.get("identity_evidence_weight") or 0.0)),
        )
        non_number_evidence_weight = max(
            0.0,
            min(1.0, float(item.get("non_number_evidence_weight") or 0.0)),
        )
        retrieval_score = max(
            0.0,
            min(1.0, float(item.get("retrieval_score") or 0.0)),
        )
        visual_raw = item.get("visual_similarity")
        visual_score = (
            max(0.0, min(1.0, float(visual_raw)))
            if visual_raw is not None
            else 0.0
        )

        # Non-number gameplay evidence can challenge bad OCR, but only when it
        # carries enough independent evidence weight. Exact acceptance remains
        # impossible without a local catalogue printing.
        non_number_basis = (
            non_number_identity_score
            if non_number_evidence_weight >= 0.45
            else 0.0
        )
        identity_basis = max(identity_score, non_number_basis)
        score = (
            0.85 * identity_basis
            + 0.10 * retrieval_score
            + 0.05 * visual_score
        )

        base_card_id = collector_key(item.get("base_card_id"))
        item_language = clean_language(item.get("language"))
        number_match = bool(
            observed_number and base_card_id and observed_number == base_card_id
        )
        partial_credit = (
            None if number_match
            else partial_number_credit(observation.card_number, item.get("base_card_id"))
        )
        language_match = bool(
            observed_language and item_language and observed_language == item_language
        )
        rejection_reasons = (
            ["name mismatch"]
            if _confident_name_conflict(observation, item.get("name"))
            else []
        )

        output.append(
            {
                "candidate_key": f"provider:{provider}:{provider_id}:{item.get('finish_key') or ''}",
                "source_kind": "PROVIDER",
                "system_code": SYSTEM_BY_GAME.get(observation.game),
                "catalogue_id": None,
                "provider": provider,
                "provider_id": provider_id,
                "provider_language": item_language,
                "score": round(score, 5),
                "hard_rejected": bool(rejection_reasons),
                "rejection_reasons": rejection_reasons,
                "signals": {
                    "provider": {
                        "match": round(identity_basis, 5),
                        "identity_score": round(identity_score, 5),
                        "non_number_identity_score": round(
                            non_number_identity_score,
                            5,
                        ),
                        "identity_evidence_weight": round(
                            identity_evidence_weight,
                            5,
                        ),
                        "non_number_evidence_weight": round(
                            non_number_evidence_weight,
                            5,
                        ),
                        "source": "provider",
                    },
                    "card_number": {
                        "match": 1.0 if number_match else (partial_credit or 0.0),
                        "confidence": observation.card_number_confidence,
                        "observed": observation.card_number,
                        "candidate": item.get("base_card_id"),
                        "source": "partial_number" if partial_credit is not None else "provider",
                        "ocr_conflict": bool(
                            observed_number
                            and base_card_id
                            and observed_number != base_card_id
                            and partial_credit is None
                        ),
                    },
                    "language": {
                        "match": 1.0 if language_match else 0.0,
                        "confidence": observation.language_confidence,
                        "observed": observed_language,
                        "candidate": item_language,
                        "source": "provider",
                    },
                    "visual": {
                        "match": round(visual_score, 5),
                        "available": visual_raw is not None,
                        "source": "provider_image",
                    },
                },
                "candidate_snapshot": dict(item),
            }
        )

    _defer_market_twins(output)
    output.sort(
        key=lambda item: (
            bool(item["hard_rejected"]),
            -float(item["score"]),
            -float(item["signals"]["language"]["match"]),
            _display_tiebreak(observation, item["candidate_snapshot"]),
            str(item.get("provider_id") or ""),
        )
    )
    return output


MARKET_TWIN_MAX_LEAD = 0.05


def _defer_market_twins(candidates: list[dict[str, Any]]) -> None:
    """List the game's own card row before a marketplace listing of the same card.

    A marketplace row (CardTrader) that leads a non-rejected card-list row
    with the same collector number and name by at most 0.05 is given that
    row's score and listed just after it. 12 of 32 answered One Piece scans
    were suggested as a CardTrader listing the scan could not confirm, while
    the seller kept the Punk Records row with the same number and name.
    Review-only rows: no gate or decision changes.
    """
    canonical = [item for item in candidates
                 if not item["hard_rejected"] and not _is_market_listing(item)]
    for item in candidates:
        if item["hard_rejected"] or not _is_market_listing(item):
            continue
        snapshot = item.get("candidate_snapshot") or {}
        number = collector_key(snapshot.get("base_card_id"))
        if not number:
            continue
        twins = [other for other in canonical
                 if collector_key((other.get("candidate_snapshot") or {}).get("base_card_id")) == number
                 and _name_similarity(snapshot.get("name"), (other.get("candidate_snapshot") or {}).get("name")) >= 0.90
                 and float(other["score"]) >= float(item["score"]) - MARKET_TWIN_MAX_LEAD]
        if not twins:
            continue
        twin = max(twins, key=lambda other: float(other["score"]))
        if float(twin["score"]) < float(item["score"]):
            item["signals"]["provider"]["market_twin"] = {
                "provider": twin.get("provider"), "provider_id": twin.get("provider_id"),
                "original_score": item["score"],
            }
            item["score"] = twin["score"]


def _provider_candidate_equivalent_to_local(
    provider_candidate: Mapping[str, Any],
    local_top: Mapping[str, Any],
) -> bool:
    """Conservatively suppress a duplicate provider row already explained by local evidence."""

    snapshot = provider_candidate.get("candidate_snapshot")
    if not isinstance(snapshot, Mapping):
        return False
    local_snapshot = local_top.get("candidate_snapshot")
    if not isinstance(local_snapshot, Mapping):
        return False

    provider_number = collector_key(snapshot.get("base_card_id"))
    local_number = collector_key(local_snapshot.get("card_number"))
    if not provider_number or provider_number != local_number:
        return False

    local_provider_signal = local_top.get("signals", {}).get("provider", {})
    if (
        not isinstance(local_provider_signal, Mapping)
        or float(local_provider_signal.get("match") or 0.0) < 0.90
    ):
        return False

    provider_language = clean_language(snapshot.get("language"))
    local_language = clean_language(
        local_top.get("signals", {}).get("language", {}).get("candidate")
    )
    if provider_language and local_language and provider_language != local_language:
        return False

    provider_art = str(snapshot.get("art_treatment") or "").strip()
    local_art = _candidate_art(local_snapshot)
    if provider_art and local_art:
        return _best_alias_match(provider_art, local_art) >= 0.90

    # Without treatment evidence we cannot prove that two same-number provider
    # rows are the same physical printing.
    return False


def _strong_unmapped_provider_challenger(
    local_top: Mapping[str, Any],
    provider_candidates: list[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Return a credible unmapped candidate that must prevent silent local selection."""

    local_score = float(local_top.get("score") or 0.0)
    for candidate in provider_candidates:
        if candidate.get("hard_rejected"):
            continue
        if _provider_candidate_equivalent_to_local(candidate, local_top):
            continue
        provider_signal = candidate.get("signals", {}).get("provider", {})
        if not isinstance(provider_signal, Mapping):
            continue
        identity_score = float(provider_signal.get("identity_score") or 0.0)
        non_number_score = float(
            provider_signal.get("non_number_identity_score") or 0.0
        )
        identity_weight = float(
            provider_signal.get("identity_evidence_weight") or 0.0
        )
        non_number_weight = float(
            provider_signal.get("non_number_evidence_weight") or 0.0
        )
        visual_signal = candidate.get("signals", {}).get("visual", {})
        visual_score = (
            float(visual_signal.get("match") or 0.0)
            if isinstance(visual_signal, Mapping)
            else 0.0
        )

        strong_identity = (
            identity_score >= 0.88 and identity_weight >= 0.42
        )
        strong_non_number = (
            non_number_score >= 0.90 and non_number_weight >= 0.45
        )
        strong_visual_support = (
            visual_score >= 0.90
            and max(identity_score, non_number_score) >= 0.82
        )
        if not (strong_identity or strong_non_number or strong_visual_support):
            continue

        candidate_score = float(candidate.get("score") or 0.0)
        # A credible external printing within five percentage points of the
        # local leader is close enough that the catalogue must not silently win.
        if candidate_score >= max(0.78, local_score - 0.05):
            return candidate
    return None

def _set_code_matches(observed: object, candidate_set_id: object) -> bool:
    """Exact printed set code, or the code a longer printed ID starts with."""
    wanted = _norm(observed)
    have = _norm(candidate_set_id)
    if not wanted or not have:
        return False
    return wanted == have or re.split(r"[^a-z0-9]+", wanted)[0] == have


def _reference_printing_candidates(
    observation: RecognitionObservation,
    reference_candidates: list[Mapping[str, Any]],
    provider_evidence: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Score storage-file printings with score_candidate and its hard rejects.

    These are review-only candidates: no local catalogue record exists (or it
    is represented here so its finish is asked, not guessed). The finish is
    deliberately not matched from the photograph.
    """

    output: list[dict[str, Any]] = []
    observed_set_code = str(getattr(observation, "set_code", "") or "").strip()
    set_code_confidence = float(getattr(observation, "set_code_confidence", 0.0) or 0.0)
    for printing in reference_candidates:
        options = [dict(option) for option in printing.get("options") or []]
        if not options:
            continue
        candidate_number = str(printing.get("card_number") or "")
        set_code_match = _set_code_matches(observed_set_code, printing.get("set_id"))
        changes: dict[str, Any] = {}
        if "/" in observation.card_number and "/" not in candidate_number:
            # "045/280": this source stores the collector number without the
            # printed set total. Compare the collector number itself.
            changes["card_number"] = observation.card_number.split("/", 1)[0].strip()
        candidate_set = printing.get("set_name")
        if observed_set_code:
            # A printed set code is stronger set evidence than a set name the
            # card may not print at all. It takes the existing "set" weight.
            candidate_set = printing.get("set_id")
            changes["set_name_guess"] = (
                str(candidate_set or "") if set_code_match else observed_set_code
            )
            changes["set_name_confidence"] = set_code_confidence
        scoring_observation = observation.model_copy(update=changes) if changes else observation
        scored = score_candidate(
            scoring_observation,
            {
                "system_code": printing.get("system_code"),
                "name": printing.get("name"),
                "set_name": candidate_set,
                "card_number": candidate_number,
                "rarity": printing.get("rarity"),
                "language": printing.get("language"),
                # No variant: a finish is asked of the person, never scored.
            },
            provider_evidence=provider_evidence,
            visual_similarity=printing.get("visual_similarity"),
        )
        signals = scored["signals"]
        rejection_reasons = list(scored["rejection_reasons"])
        signals["set_code"] = {
            "match": 1.0 if set_code_match else 0.0,
            "available": bool(observed_set_code),
            "confidence": set_code_confidence,
            "observed": observed_set_code or None,
            "candidate": printing.get("set_id"),
            "source": "vision",
        }
        if observed_set_code and not set_code_match and set_code_confidence >= 0.85:
            # Collector numbers and names repeat between sets (CLAUDE.md §9).
            rejection_reasons.append("set code mismatch")

        needs_choice = [kind for kind in printing.get("needs_choice") or []]
        choices: dict[str, list[dict[str, Any]]] = {}
        if "finish" in needs_choice:
            choices["finish"] = [
                {
                    "value": option.get("finish"),
                    "reference_key": option.get("reference_key"),
                    "catalogue_id": option.get("catalogue_id"),
                }
                for option in options
            ]
        single = options[0] if len(options) == 1 else None
        output.append(
            {
                "candidate_key": str(printing["candidate_key"]),
                "source_kind": "PROVIDER",
                "storage_reference": True,
                "system_code": printing.get("system_code"),
                "catalogue_id": single.get("catalogue_id") if single else None,
                "provider": printing.get("provider"),
                "provider_id": printing.get("provider_id"),
                "provider_language": clean_language(printing.get("language")),
                **scored,
                "hard_rejected": bool(rejection_reasons),
                "rejection_reasons": rejection_reasons,
                "signals": signals,
                "candidate_snapshot": {
                    "source": "STORAGE_CATALOGUE",
                    "game": printing.get("game"),
                    "name": printing.get("name"),
                    "set_name": printing.get("set_name"),
                    "set_id": printing.get("set_id"),
                    "card_number": candidate_number,
                    "rarity": printing.get("rarity"),
                    "language": printing.get("language"),
                    "variant": single.get("finish") if single else None,
                    "finishes": list(printing.get("finishes") or []),
                    "needs_choice": needs_choice,
                    "choices": choices,
                    "reference_key": single.get("reference_key") if single else None,
                    "source_manifest_sha256": printing.get("source_manifest_sha256"),
                    "image_url": printing.get("image_url"),
                    "image_source": printing.get("image_source"),
                    "source_attribution": printing.get("source_attribution"),
                    "identity_review_required": True,
                },
            }
        )

    output.sort(
        key=lambda item: (
            item["hard_rejected"],
            -float(item["score"]),
            -float(item["signals"]["set_code"]["match"]),
            -float(item["signals"]["visual"].get("provisional_match") or 0.0),
            str(item["candidate_key"]),
        )
    )
    return output


def _reference_review_flags(
    observation: RecognitionObservation,
    top: Mapping[str, Any],
    viable: list[Mapping[str, Any]],
) -> tuple[list[str], list[str]]:
    risks = ["STORAGE_REFERENCE_CANDIDATE"]
    reasons = [
        "The strongest match is a reference printing that has not been confirmed into the Drop Rate catalogue. A person must confirm it."
    ]
    if not exact_allowed(observation.game):
        risks.append("GAME_PRINTING_VALIDATION_REQUIRED")
        reasons.append("This game's reference catalogue can suggest identities and sets; exact-printing acceptance requires a validated game-specific evaluation set.")
    if top["candidate_snapshot"].get("needs_choice"):
        risks.append("FINISH_CHOICE_REQUIRED")
        reasons.append("This printing exists in more than one finish. A photograph cannot prove the finish, so it is asked, not guessed.")
    top_number = collector_key(top["candidate_snapshot"].get("card_number"))
    rivals = [
        item for item in viable
        if item is not top
        and collector_key(item["candidate_snapshot"].get("card_number")) == top_number
        and float(item["signals"]["set_code"]["match"]) >= float(top["signals"]["set_code"]["match"])
    ]
    if rivals:
        risks.append("STORAGE_REFERENCE_AMBIGUOUS_PRINTING")
        reasons.append("More than one reference printing shares this collector number and no printed set code separates them.")
    return risks, reasons


def candidate_display_order(item: Mapping[str, Any]) -> tuple:
    """The order a scan stores its candidates in; the scanner offers the first usable one."""

    def storage(signal: str, field: str) -> float:
        # Only storage-file printings use these tiebreaks.
        if not item.get("storage_reference"):
            return 0.0
        return -float(((item.get("signals") or {}).get(signal) or {}).get(field) or 0.0)

    language = ((item.get("signals") or {}).get("language") or {}).get("match")
    return (
        bool(item.get("hard_rejected")),
        # 6 Dec 2026: the number and name read match only a printing in another language: first, for review.
        not item.get("language_conflict"),
        # 6 Dec 2026 (21:17): the printings carrying a clearly read number before other numbers.
        not item.get("read_number_match"),
        -float(item.get("score") or 0),
        storage("set_code", "match"),
        storage("visual", "provisional_match"),
        # On an exact tie, a printing in the photo's own language first: a
        # CardTrader listing ("Unknown" language, not selectable) no longer
        # sits above the same card's reference row (12 One Piece scans).
        -float(language or 0.0),
        _is_market_listing(item),
        str(item.get("candidate_key") or ""),
    )


EXACT_NUMBER_LEADS_CONFIDENCE = 0.90


def exact_number_first(observation: RecognitionObservation, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A clearly read number leads: its printings are offered before other numbers.

    Scan test 4 Dec: a Japanese Luffy read "P-159" at 0.96 was offered P-007
    from the card library first; the catalogue's own P-159 row sat at rank 15.
    Order only (decisions and gates are unchanged); rejected candidates stay last.
    """
    read = collector_key(observation.card_number)
    if not read or observation.card_number_confidence < EXACT_NUMBER_LEADS_CONFIDENCE:
        return candidates
    def number(candidate):
        card = candidate.get("candidate_snapshot") or {}
        return collector_key(card.get("card_number") or card.get("base_card_id"))
    viable = [candidate for candidate in candidates if not candidate.get("hard_rejected")]
    if not viable or number(viable[0]) == read or not any(number(c) == read for c in viable):
        return candidates
    return sorted(candidates, key=lambda c: (bool(c.get("hard_rejected")), number(c) != read))


# 8 Dec 2026 (Fable's rule, behind TCG_RECOGNITION_FAIR_SAME_NUMBER): a row must not gain rank by having fewer
# signals to fail. On a weak read (OP06-119, number confidence 0.28) the catalogue Sanji scored 0.731,
# penalised on name, rarity, finish and visual the photo could not show, while the card library's rows
# (number, language and provider only) scored 0.822 and came first. Rows with the same number and language
# are compared on the signals BOTH carry; missing evidence is neutral for both; a tie goes to the catalogue.
FAIR_COMPARED_SIGNALS = ("name", "set", "rarity", "card_type", "visual", "art", "finish")
FAIR_MARGIN = 0.01


def _fair_key(candidate: Mapping[str, Any]) -> tuple[str, str] | None:
    card = candidate.get("candidate_snapshot") or {}
    signals = candidate.get("signals") or {}
    number = collector_key(card.get("card_number") or card.get("base_card_id")
                           or (signals.get("card_number") or {}).get("candidate"))
    language = clean_language(card.get("language") or candidate.get("provider_language"))
    return (number, language) if number and language else None


def _carried(candidate: Mapping[str, Any], name: str) -> float | None:
    """The row's match on one signal when it really carries that evidence; None when it does not."""
    signal = (candidate.get("signals") or {}).get(name)
    if not isinstance(signal, Mapping):
        return None
    if "available" in signal and not signal.get("available"):
        return None
    if "available" not in signal and not float(signal.get("confidence") or 0.0) > 0:
        return None
    if name == "name" and not signal.get("candidate"):
        return None
    if name in ("rarity", "card_type", "art", "finish") and not signal.get("candidate_values"):
        return None
    try:
        return float(signal.get("match") or 0.0)
    except (TypeError, ValueError):
        return None


def fair_beats(provider_row: Mapping[str, Any], catalogue_row: Mapping[str, Any]) -> bool:
    """The library row is better on a signal both rows carry, and worse on none."""
    better = worse = False
    for name in FAIR_COMPARED_SIGNALS:
        mine, theirs = _carried(provider_row, name), _carried(catalogue_row, name)
        if mine is None or theirs is None:
            continue                                   # missing evidence: neutral for both
        if mine > theirs + FAIR_MARGIN:
            better = True
        elif theirs > mine + FAIR_MARGIN:
            worse = True
    return better and not worse


def _printing_text(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", _norm(value))


def same_printing(provider_row: Mapping[str, Any], catalogue_row: Mapping[str, Any]) -> bool:
    """The library row is the catalogue row's own printing: its mapped provider print (provider_print 1.0),
    or the same set and finish on both rows."""
    mapped = (catalogue_row.get("signals") or {}).get("provider") or {}
    exact = float(((catalogue_row.get("signals") or {}).get("provider_print") or {}).get("match") or 0) >= 1.0
    if (exact and mapped.get("provider_id") and str(mapped.get("provider_id")) == str(provider_row.get("provider_id") or "")
            and str(mapped.get("provider") or "").casefold() == str(provider_row.get("provider") or "").casefold()):
        return True
    mine, theirs = provider_row.get("candidate_snapshot") or {}, catalogue_row.get("candidate_snapshot") or {}
    sets = _printing_text(mine.get("set_name")), _printing_text(theirs.get("set_name"))
    finishes = _printing_text(mine.get("variant") or mine.get("finish")), _printing_text(theirs.get("variant") or theirs.get("finish"))
    return bool(all(sets) and sets[0] == sets[1] and all(finishes) and finishes[0] == finishes[1])


def fair_same_number_order(candidates: list[dict[str, Any]], *, same_printing_only: bool = False) -> list[dict[str, Any]]:
    """Order only (scores, decisions and gates unchanged): each catalogue row moves above the card-library
    rows of the same number and language that sit above it, unless such a row beats it on shared evidence.
    Rejected rows and rows flagged for review (another language, a name conflict) never move.

    ``same_printing_only`` (8 Dec 2026 variant): a catalogue row passes only library rows that are its own
    printing (``same_printing``) and stops below the first one that is another printing, so the rule never
    chooses between printings."""
    out = list(candidates)

    def movable(row: Mapping[str, Any]) -> bool:
        return not (row.get("hard_rejected") or row.get("language_conflict") or row.get("number_name_conflict"))

    for catalogue_row in [row for row in candidates if row.get("source_kind") == "CATALOGUE" and movable(row)]:
        key = _fair_key(catalogue_row)
        if key is None:
            continue
        at = out.index(catalogue_row)
        target = None
        if same_printing_only:
            for index in range(at - 1, -1, -1):
                row = out[index]
                if row.get("source_kind") != "PROVIDER" or _fair_key(row) != key:
                    continue
                if not movable(row) or not same_printing(row, catalogue_row) or fair_beats(row, catalogue_row):
                    break
                target = index
            if target is not None:
                out.insert(target, out.pop(at))
            continue
        for index in range(at):
            row = out[index]
            if row.get("source_kind") != "PROVIDER" or not movable(row) or _fair_key(row) != key:
                continue
            if fair_beats(row, catalogue_row):
                target = None                          # a better library row above: stay below it
                continue
            if target is None:
                target = index
        if target is not None:
            out.insert(target, out.pop(at))
    return out


def resolve_candidates(
    observation: RecognitionObservation,
    catalogue_candidates: list[dict[str, Any]],
    *,
    provider_evidence: list[Mapping[str, Any]] | None = None,
    exact_threshold: float,
    min_margin: float,
    high_value_review_minor: int,
    inventory_context: Mapping[str, Any] | None = None,
    reference_candidates: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    evidence = list(provider_evidence or [])
    reference_ranked = _reference_printing_candidates(
        observation,
        list(reference_candidates or []),
        evidence,
    )
    reference_viable = [item for item in reference_ranked if not item["hard_rejected"]]
    ranked: list[dict[str, Any]] = []
    for candidate in catalogue_candidates:
        scored = score_candidate(
            observation,
            candidate,
            provider_evidence=evidence,
            visual_similarity=candidate.get("visual_similarity"),
        )
        ranked.append(
            {
                "candidate_key": f"catalogue:{candidate['catalogue_id']}",
                "source_kind": "CATALOGUE",
                "system_code": candidate["system_code"],
                "catalogue_id": candidate["catalogue_id"],
                "provider": candidate.get("source_provider"),
                "provider_id": candidate.get("provider_asset_id"),
                "provider_language": candidate.get("media_language"),
                **scored,
                "candidate_snapshot": {
                    "game": candidate.get("game"),
                    "name": candidate.get("name"),
                    "set_name": candidate.get("set_name"),
                    "card_number": candidate.get("card_number"),
                    "variant": candidate.get("variant"),
                    "rarity": candidate.get("rarity"),
                    "language": (
                        scored["signals"]["language"].get("candidate")
                        or _candidate_language(candidate)
                    ),
                    "printing_key": candidate.get("printing_key"),
                    "identity_status": candidate.get("identity_status"),
                    "printing_identity_status": candidate.get("printing_identity_status"),
                    "printing_attributes": candidate.get("printing_attributes") or {},
                    "taxonomy": candidate.get("taxonomy") or [],
                    # Catalogue artwork must represent this exact printing.
                    # Provider identity images are evidence only and must never be
                    # promoted into a catalogue candidate snapshot by fallback.
                    "reference_image_url": candidate.get("reference_image_url"),
                    "reference_media_asset_id": candidate.get("reference_media_asset_id"),
                    "reference_image_approval_status": candidate.get("reference_image_approval_status"),
                    "max_known_value_minor": candidate.get("max_known_value_minor"),
                },
            }
        )

    ranked.sort(
        key=lambda item: (
            item["hard_rejected"],
            -float(item["score"]),
            -float(item.get("printing_score") or 0.0),
            str(item.get("candidate_key") or ""),
        )
    )
    ranked = lift_number_slips(observation, ranked)
    ranked = lift_language_only(observation, ranked)
    ranked = prefer_read_number(observation, ranked)
    viable = [item for item in ranked if not item["hard_rejected"]]
    provider_only = _provider_only_candidates(
        observation,
        evidence,
        catalogue_candidates=catalogue_candidates,
    )

    if not viable and reference_viable:
        # Storage-file printings are review-only: never EXACT_CANDIDATE.
        reference_top = reference_viable[0]
        reference_runner = reference_viable[1] if len(reference_viable) > 1 else None
        risks, reasons = _reference_review_flags(observation, reference_top, reference_viable)
        return {
            "decision": "NEEDS_REVIEW",
            "top": dict(reference_top),
            "runner_up": dict(reference_runner) if reference_runner is not None else None,
            "margin": round(
                float(reference_top["score"])
                - float(reference_runner["score"] if reference_runner else 0.0),
                5,
            ),
            "reasons": reasons,
            "risk_flags": risks,
            "needs_choice": list(reference_top["candidate_snapshot"].get("needs_choice") or []),
            "candidates": ranked + reference_ranked + provider_only,
        }

    if not viable:
        provider_viable = [item for item in provider_only if not item["hard_rejected"]]
        decision = "NO_MATCH" if not provider_viable else "NEEDS_REVIEW"
        reasons = [
            "No local catalogue printing passed the hard identity gates."
        ]
        risks: list[str] = []
        provider_top = provider_viable[0] if provider_viable else None
        provider_runner = provider_viable[1] if len(provider_viable) > 1 else None
        provider_margin = (
            round(
                float(provider_top["score"])
                - float(provider_runner["score"] if provider_runner else 0.0),
                5,
            )
            if provider_top
            else None
        )
        if provider_top:
            risks.append("UNMAPPED_PROVIDER_CANDIDATE")
            reasons.append(
                "The strongest evidence points to a provider printing that is not yet linked to a Drop Rate catalogue record. Human catalogue mapping is required before confirmation."
            )
        return {
            "decision": decision,
            "top": provider_top,
            "runner_up": provider_runner,
            "margin": provider_margin,
            "reasons": reasons,
            "risk_flags": risks,
            "needs_choice": [],
            "candidates": ranked + reference_ranked + provider_only,
        }

    top = viable[0]
    runner = viable[1] if len(viable) > 1 else None
    margin = round(
        float(top["score"]) - float(runner["score"] if runner else 0.0),
        5,
    )

    reasons: list[str] = []
    risks: list[str] = []
    exact = True
    if not exact_allowed(observation.game):
        exact = False
        risks.append("GAME_PRINTING_VALIDATION_REQUIRED")
        reasons.append("This game's reference catalogue can suggest identities and sets; exact-printing acceptance requires a validated game-specific evaluation set.")

    # A high weighted score cannot erase explicit printing contradictions,
    # including when the wrong printing is the only entry in our catalogue.
    finish_signal = top["signals"]["finish"]
    observed_finish = _alias(observation.finish_text)
    candidate_finishes = {_alias(value) for value in finish_signal.get("candidate_values", [])}
    known_finishes = {"normal", "holofoil", "reverse holofoil"}
    if observation.game == "Pokemon" and (observed_finish not in known_finishes or observation.finish_confidence < 0.85):
        exact = False
        risks.append("FINISH_UNRESOLVED")
        reasons.append("Pokémon finish must be checked separately; matching card artwork does not distinguish normal, holo and reverse holo copies.")
    if (observed_finish in known_finishes and observation.finish_confidence >= 0.85
            and candidate_finishes.intersection(known_finishes)
            and observed_finish not in candidate_finishes):
        exact = False
        risks.append("FINISH_CONFLICT")
        reasons.append("The observed finish disagrees with the selected printing; shared artwork cannot resolve this conflict.")
    if (observation.game == "Pokemon" and observation.set_name_guess
            and observation.set_name_confidence >= 0.90
            and float(top["signals"]["set"]["match"]) < 0.65):
        exact = False
        risks.append("SET_CONFLICT")
        reasons.append("The observed Pokémon set disagrees with the catalogue printing; collector numbers can repeat between sets.")
    if (observation.art_treatment_text and observation.art_treatment_confidence >= 0.90
            and top["signals"]["art"].get("candidate_values")
            and float(top["signals"]["art"]["match"]) < 0.50):
        exact = False
        risks.append("ART_TREATMENT_CONFLICT")
        reasons.append("The observed artwork treatment disagrees with the selected printing.")

    if observation.game_confidence < 0.90:
        exact = False
        reasons.append("Game confidence is below the exact-match gate.")

    number_signal = top["signals"]["card_number"]
    provider_signal = top["signals"]["provider"]
    number_source = number_signal.get("source")
    number_confidence = float(number_signal.get("confidence") or 0.0)
    provider_identity_weight = float(
        provider_signal.get("identity_evidence_weight") or 0.0
    )
    number_resolved = (
        float(number_signal.get("match") or 0.0) >= 1.0
        and (
            (number_source == "vision" and number_confidence >= 0.90)
            or (
                number_source in {"provider_fingerprint", "provider_override"}
                and number_confidence >= 0.90
                and provider_identity_weight >= 0.55
            )
            or (
                number_source == "promo_marker_recovery"
                and number_confidence >= 0.90
                and float(top["signals"].get("promo_marker", {}).get("match") or 0.0) >= 1.0
            )
        )
    )
    if not number_resolved:
        exact = False
        reasons.append(
            "Collector/card number is neither confidently readable nor independently recovered from a strong provider fingerprint."
        )
    elif number_source in {"provider_fingerprint", "provider_override"}:
        reasons.append(
            f"Collector/card number {number_signal.get('recovered')} was recovered from independent gameplay/provider evidence."
        )
    elif number_source == "promo_marker_recovery":
        reasons.append(
            f"Collector/card number {number_signal.get('recovered')} was recovered from the visible collaboration marker plus matching independent card stats."
        )

    if bool(top.get("ocr_card_number_conflict")):
        exact = False
        risks.append("OCR_CARD_NUMBER_CONFLICT")
        reasons.append(
            f"OCR read {number_signal.get('observed') or 'an uncertain number'}, but stronger independent evidence resolves this identity as {number_signal.get('recovered') or number_signal.get('candidate')}. Human review is required before exact-printing approval."
        )

    observed_promotion = _observed_promotion_marker(observation)
    if observed_promotion:
        promotion_signal = top["signals"].get("promotion", {})
        if float(promotion_signal.get("match") or 0.0) < 1.0:
            exact = False
            risks.append("PROMOTION_PRINTING_MISMATCH")
            reasons.append(
                "A promotion/collaboration mark is visible, but the top catalogue printing is not tagged as that promotion."
            )
        elif (
            str(top["candidate_snapshot"].get("reference_image_approval_status") or "")
            != "APPROVED"
            and str(top["signals"].get("visual_retrieval", {}).get("trust") or "")
            != "VERIFIED"
        ):
            exact = False
            risks.append("PROMOTION_MEDIA_UNVERIFIED")
            reasons.append(
                "The promotion family is identified, but exact canonical artwork has not yet been verified for this printing."
            )

    if observation.language == "Unknown" or observation.language_confidence < 0.85:
        exact = False
        reasons.append("Language is not confidently established.")
    if top["signals"]["language"]["match"] < 1:
        exact = False
        reasons.append("Top catalogue candidate does not have an exact language match.")

    if float(top.get("evidence_weight") or 0.0) < 0.65:
        exact = False
        risks.append("INSUFFICIENT_INDEPENDENT_EVIDENCE")
        reasons.append("Too little independent evidence is available for an exact-printing decision.")
    if float(top["score"]) < exact_threshold:
        exact = False
        reasons.append("Identity confidence is below the exact-match threshold.")
    if runner is not None and margin < min_margin:
        exact = False
        reasons.append("Top candidate does not lead the runner-up by enough margin.")
    if observation.image_quality == "POOR":
        exact = False
        risks.append("POOR_IMAGE_QUALITY")
        reasons.append("Image quality is too poor for exact-printing resolution.")
    if observation.counterfeit_concerns:
        exact = False
        risks.append("POTENTIAL_COUNTERFEIT_REVIEW")
        reasons.append(
            "Vision reported a possible print/layout inconsistency; human review is required."
        )

    top_value = int(top["candidate_snapshot"].get("max_known_value_minor") or 0)
    if top_value >= high_value_review_minor:
        exact = False
        risks.append("HIGH_VALUE_REVIEW")
        reasons.append("High-value catalogue match requires human review.")

    if inventory_context:
        if inventory_context.get("grading_company") or inventory_context.get("grade"):
            exact = False
            risks.append("GRADED_ITEM_REVIEW")
            reasons.append("Graded inventory requires physical slab verification.")
        current_catalogue_id = str(inventory_context.get("catalogue_id") or "")
        top_catalogue_id = str(top.get("catalogue_id") or "")
        if (
            current_catalogue_id
            and top_catalogue_id
            and current_catalogue_id != top_catalogue_id
        ):
            exact = False
            risks.append("CURRENT_IDENTITY_CONFLICT")
            reasons.append(
                "Recognition disagrees with the inventory item's current catalogue identity."
            )

    same_number_count = sum(
        1
        for item in viable
        if collector_key(item["candidate_snapshot"].get("card_number"))
        == collector_key(top["candidate_snapshot"].get("card_number"))
    )
    if same_number_count > 1:
        art_unique = (
            observation.art_treatment_confidence >= 0.85
            and float(top["signals"]["art"]["match"]) >= 0.95
            and sum(
                1
                for item in viable
                if float(item["signals"]["art"]["match"]) >= 0.95
            ) == 1
        )
        top_visual = float(top["signals"]["visual"]["match"])
        runner_visual = (
            float(runner["signals"]["visual"]["match"]) if runner is not None else 0.0
        )
        visual_unique = (
            top["signals"]["visual"]["available"]
            and top_visual >= 0.90
            and top_visual - runner_visual >= 0.05
        )
        provider_unique = (
            float(top["signals"]["provider"]["match"]) >= 0.90
            and sum(
                1
                for item in viable
                if float(item["signals"]["provider"]["match"]) >= 0.90
            ) == 1
        )
        promotion_unique = (
            float(top["signals"].get("promotion", {}).get("match") or 0.0) >= 1.0
            and sum(
                1
                for item in viable
                if float(item["signals"].get("promotion", {}).get("match") or 0.0) >= 1.0
            ) == 1
        )
        if not (art_unique or visual_unique or provider_unique or promotion_unique):
            exact = False
            risks.append("AMBIGUOUS_PRINTING")
            reasons.append(
                "Multiple printings share the same card number without a unique art/provider/visual discriminator."
            )

    top_card_number = collector_key(top["candidate_snapshot"].get("card_number"))
    same_provider_printings = [
        item
        for item in evidence
        if collector_key(item.get("base_card_id")) == top_card_number
        and (
            (
                float(item.get("identity_score") or 0.0) >= 0.88
                and float(item.get("identity_evidence_weight") or 0.0) >= 0.42
            )
            or (
                float(item.get("non_number_identity_score") or 0.0) >= 0.90
                and float(item.get("non_number_evidence_weight") or 0.0) >= 0.45
            )
        )
    ]
    if len(same_provider_printings) > 1:
        visual_ranked = sorted(
            [
                item for item in same_provider_printings
                if item.get("visual_similarity") is not None
            ],
            key=lambda item: -float(item.get("visual_similarity") or 0.0),
        )
        unique_visual_print = False
        if visual_ranked:
            best_visual = float(visual_ranked[0].get("visual_similarity") or 0.0)
            second_visual = (
                float(visual_ranked[1].get("visual_similarity") or 0.0)
                if len(visual_ranked) > 1
                else 0.0
            )
            best_art = str(visual_ranked[0].get("art_treatment") or "")
            candidate_art = _candidate_art(top["candidate_snapshot"])
            art_compatible = (
                not best_art
                or _best_alias_match(best_art, candidate_art) >= 0.90
            )
            unique_visual_print = (
                best_visual >= 0.90
                and best_visual - second_visual >= 0.05
                and art_compatible
            )

        if not unique_visual_print:
            exact = False
            risks.append("PROVIDER_PRINTING_AMBIGUITY")
            reasons.append(
                "The card identity is recovered, but multiple provider printings share it and the artwork evidence is not strong enough to certify the exact printing."
            )

    provider_matched = [
        item for item in viable if float(item["signals"]["provider"]["match"]) >= 0.90
    ]
    if provider_matched and top not in provider_matched:
        exact = False
        risks.append("PROVIDER_CONFLICT")
        reasons.append("Provider evidence points to a different catalogue candidate.")

    local_top = top
    local_runner = runner
    challenger = _strong_unmapped_provider_challenger(local_top, provider_only)
    display_top: Mapping[str, Any] = local_top
    display_runner: Mapping[str, Any] | None = local_runner
    display_margin = margin

    if challenger is not None:
        exact = False
        risks.append("UNMAPPED_PROVIDER_CHALLENGER")
        reasons.append(
            "A strong provider printing is not linked to the Drop Rate catalogue and competes with the local top candidate. Human catalogue mapping is required before exact confirmation."
        )
        if float(challenger.get("score") or 0.0) > float(local_top.get("score") or 0.0):
            display_top = challenger
            display_runner = local_top
        else:
            display_runner = challenger
        display_margin = round(
            float(display_top.get("score") or 0.0)
            - float(display_runner.get("score") or 0.0)
            if display_runner is not None
            else float(display_top.get("score") or 0.0),
            5,
        )

    needs_choice: list[str] = []
    if reference_viable:
        reference_top = reference_viable[0]
        display_score = float(display_top.get("score") or 0.0)
        reference_score = float(reference_top.get("score") or 0.0)
        # A credible unconfirmed reference printing within five points of the
        # leader must prevent a silent catalogue selection.
        if reference_score >= max(0.78, display_score - 0.05):
            exact = False
            risks.append("STORAGE_REFERENCE_CHALLENGER")
            reasons.append(
                "A reference printing that has not been confirmed into the Drop Rate catalogue competes with the top candidate. A person must choose."
            )
            if reference_score > display_score:
                display_runner = display_top
                display_top = reference_top
                flags, notes = _reference_review_flags(observation, reference_top, reference_viable)
                risks.extend(flags)
                reasons.extend(notes)
                needs_choice = list(reference_top["candidate_snapshot"].get("needs_choice") or [])
            elif display_runner is None or reference_score > float(display_runner.get("score") or 0.0):
                display_runner = reference_top
            display_margin = round(
                float(display_top.get("score") or 0.0)
                - float(display_runner.get("score") or 0.0),
                5,
            )

    decision = "EXACT_CANDIDATE" if exact else "NEEDS_REVIEW"
    if exact:
        reasons.append(
            "All exact-printing gates passed; no inventory record has been changed automatically."
        )

    return {
        "decision": decision,
        "top": dict(display_top),
        "runner_up": dict(display_runner) if display_runner is not None else None,
        "margin": display_margin,
        "reasons": list(dict.fromkeys(reasons)),
        "risk_flags": list(dict.fromkeys(risks)),
        "needs_choice": needs_choice,
        "candidates": ranked + reference_ranked + provider_only,
    }
