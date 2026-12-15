"""Link held stock that has no library link at all to its exact library printing (15 Dec 2026).

Why: the owner wants every product sellers hold to show a picture and a price. 88 catalogue products
with live or draft stock had NO row in tcg.provider_catalogue_mappings, so neither the stock picture
(owner_inventory, missing_pictures) nor the library price (market_price.LINK_SQL) could reach them.
They were made by the Collectr/Shopify imports, the seller intake and two seed migrations, none of
which writes a link; the only linker (catalogue_library_links) proposes base printings only
(inventory_catalogue_reference.reference_candidates: provider_id == card_number), needs a language,
and has no Fusion World rule, so parallels, reprints, promo-set printings and every language-less
row stayed unlinked.

This module links such a row only when exactly ONE library printing matches on
  game + set + number + treatment (base / parallel / reprint) + language,
and for a One Piece or Fusion World English row the printing's own name must match too. Never:
  * a parallel ("(Parallel)", "(Alternate Art)", "(SP)") to a base, or a base to a parallel;
  * a reprint to its original;
  * a row whose name carries any other marker ("(Event Pack Vol. 9)", "[25th]", "(Pirate Foil)",
    "(Mirror Holo)", ...): the library cannot say which printing that is, so it is reported;
  * a pre-release / release-event / tournament set row (a stamped printing of its own);
  * a Korean row (owner rule 7 Dec 2026: held in a collection, never priced or sold);
  * another language: an EMPTY language is inferred only when the row's set exists in exactly one
    language's library (then the language is set through the audited tcg.set_legacy_card_language,
    in the same savepoint as the link, because pricing and pictures require the link's language to
    equal the row's);
  * a printing another catalogue row already holds, or that two of these rows would share (except
    Pokemon finish twins, each linked under its own finish, as catalogue_library_links does).
Ambiguity is never resolved by price or picture: both are only reported.

The link it writes says what it is: match_status VERIFIED with verification_basis
DETERMINISTIC_EXACT (the database's own rule for a unique deterministic match), verified_by_user_id
NULL (no person looked), confidence 1 for a full-identity match and 0.95 when the language was
inferred or the printing is the only one of its number in the named set; the rule, the evidence and
"verified_by": "SYSTEM_UNIQUE_MATCH" go in metadata. After linking, the existing readers pick the
row up unchanged: market_price.LINK_SQL (VERIFIED, provider_language = row language, key '' or the
row's finish) for the price, owner_inventory / missing_pictures (VERIFIED, key '') for the picture,
and cardmarket_valuations on its next pass for the stored value.

Switch: TCG_UNLINKED_STOCK_LINKS_ENABLED (default off). Off, nothing is written anywhere: the
daily hook returns at once and the apply route answers 409. The dry-run report is read only and
always available: GET /api/v1/founder/catalogue/library-links/unlinked-stock/report.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Annotated, Any, Iterable, Literal, Mapping
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .card_pages import JP_POKEMON_SET_NAMES
from .catalogue_library_links import FINISH_KEYED, REFUSALS, SET_LANGUAGE_SQL
from .db import user_connection
from .inventory_catalogue_reference import PRODUCTS_SQL
from .language import clean_language
from .one_piece_market import normalized
from .recognition_games import SYSTEM_BY_GAME, collector_key

logger = logging.getLogger(__name__)

SETTING = "TCG_UNLINKED_STOCK_LINKS_ENABLED"
RULE = "UNLINKED_STOCK_UNIQUE_PRINTING_20261215"
CONFIRMATION = "LINK_UNLINKED_STOCK"
MAX_PER_PASS = 200
HELD_STATUSES = ("APPROVED", "DRAFT", "INSPECTION")
LANGUAGES = ("English", "Japanese")
SYSTEMS = ("ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_FUSION_WORLD", "POKEMON_TCG")
POKEMON_FINISHES = FINISH_KEYED["POKEMON_TCG"]


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


# --- Reading a catalogue row -------------------------------------------------------------------

PARALLEL_MARKERS = {"parallel", "alternate art", "alt art", "sp"}
REPRINT_MARKERS = {"reprint"}
# Set names that name a stamped printing of their own (pre-release, release event, tournament).
EVENT_SET = re.compile(r"pre-?release|release event|tournament|championship", re.I)
TRAILING_GROUP = re.compile(r"\s*([(\[])([^()\[\]]*)[)\]]?\s*$")
NUMBER_ECHO = re.compile(r"\s+-\s+([A-Z]{0,5}\d{0,3}-?\d{1,3})\s*$", re.I)


def _number_echo(text: str, number: str) -> bool:
    """A repeat of the card's own number ("111", "OP10-111", "001")."""
    text, number = text.strip().upper(), number.strip().upper()
    if not text or not number:
        return False
    tail = number.rsplit("-", 1)[-1]
    return text == number or (text.isdigit() and tail.isdigit() and int(text) == int(tail))


def read_name(name: object, number: object) -> tuple[str, str, list[str]]:
    """(bare name, treatment, unrecognised markers). Treatment: BASE, PARALLEL, REPRINT or OTHER.

    Only trailing groups are markers ("Vegeta (Mini) : DA" keeps its "(Mini)"); an unclosed
    trailing "(" is read as a marker too (a Collectr title cut short).
    """
    text, number = " ".join(str(name or "").split()), str(number or "")
    kinds: set[str] = set()
    other: list[str] = []
    while True:
        group = TRAILING_GROUP.search(text)
        echo = NUMBER_ECHO.search(text)
        if group and group.start() > 0:
            inner = " ".join(group[2].split())
            text = text[:group.start()]
            if _number_echo(inner, number):
                continue
            if inner.casefold() in PARALLEL_MARKERS:
                kinds.add("PARALLEL")
            elif inner.casefold() in REPRINT_MARKERS:
                kinds.add("REPRINT")
            else:
                other.append(inner)
            continue
        if echo and _number_echo(echo[1], number):
            text = text[:echo.start()]
            continue
        break
    if other or len(kinds) > 1:
        treatment = "OTHER"
    else:
        treatment = next(iter(kinds), "BASE")
    return text.strip(), treatment, other


def printing_suffix(provider_id: object) -> str:
    """'' for a base printing id, 'p' for a parallel (_p1), 'r' for a reprint (_r1)."""
    match = re.search(r"_([pr])\d+$", str(provider_id or ""))
    return match[1] if match else ""


TREATMENT_SUFFIX = {"BASE": "", "PARALLEL": "p", "REPRINT": "r"}


# --- Set identity --------------------------------------------------------------------------------

SET_CODE = re.compile(r"[\[【]\s*([A-Z]{1,4})-?(\d{2})(?:\s*-?\s*([A-Z]{1,4})-?(\d{2}))?\s*[\]】]")
PROMO_SET_NAMES = {"promotioncard", "promotioncards", "プロモーションカード"}
LEADING_WORDS = re.compile(r"^(booster pack|extra booster|premium booster|starter deck|ultra deck)\s*[:\-]?\s*",
                           re.I)
# Collectr/TCGplayer titles whose release code cannot be read from the library's own set titles.
SET_ALIASES = {
    ("ONE_PIECE_CARD_GAME", "premiumbooster"): "PRB01",
    ("ONE_PIECE_CARD_GAME", "premiumboosterthebest"): "PRB01",
    ("ONE_PIECE_CARD_GAME", "premiumboosterthebestvol2"): "PRB02",
}


def set_codes(name: object, set_id: object = None) -> set[str]:
    """Release codes a library set carries: {'OP10'}, {'OP15', 'EB04'}, {'PROMO'}; empty if none."""
    text = str(name or "")
    if EVENT_SET.search(text):
        return set()  # a release-event / tournament pack is not the release it reprints
    if normalized(text) in PROMO_SET_NAMES or text.strip() in PROMO_SET_NAMES:
        return {"PROMO"}
    match = SET_CODE.search(text)
    if not match:
        return set()
    codes = {match[1] + match[2]}
    if match[3]:
        codes.add(match[3] + match[4])
    return codes


def set_title(name: object) -> str:
    """A library set's title without its code and leading product words ('royalblood')."""
    text = SET_CODE.sub("", str(name or ""))
    text = re.sub(r"^[^A-Za-z0-9]*", "", text)
    text = LEADING_WORDS.sub("", text.strip())
    return normalized(text)


def product_set_code(system: str, set_name: object, titles: Mapping[str, set[str]],
                     card_number: object = None) -> str | None:
    """The release code a catalogue row's set name names, or None when it names none uniquely.

    A combined release ("[OP15-EB04]") names two codes; the card's own number prefix picks one."""
    text = " ".join(str(set_name or "").split())
    flat = normalized(text)
    if "promotion" in flat or flat.endswith("promos"):
        return "PROMO"
    starter = re.fullmatch(r"starter deck (\d{1,2})\s*:.*", text, re.I)
    if starter:
        return f"ST{int(starter[1]):02d}"
    if (system, flat) in SET_ALIASES:
        return SET_ALIASES[(system, flat)]
    codes = set(titles.get(normalized(LEADING_WORDS.sub("", text))) or set())
    if len(codes) > 1:
        prefix = re.match(r"([A-Z]+\d+)-", str(card_number or "").strip().upper())
        codes &= {prefix[1]} if prefix else set()
    return next(iter(codes)) if len(codes) == 1 else None


def title_index(sets: Iterable[Mapping[str, Any]]) -> dict[str, set[str]]:
    """title -> release codes, from every library set title that carries a code."""
    index: dict[str, set[str]] = defaultdict(set)
    for row in sets:
        codes = set_codes(row.get("name"), row.get("set_id")) - {"PROMO"}
        title = set_title(row.get("name"))
        if codes and title:
            index[title] |= codes
    return index


# Reviewed Japanese set names used only for linking here. card_pages.JP_POKEMON_SET_NAMES drives the public
# card pages and stays equal to tcg_series; MC is added only here so no new pages are published.
JP_SET_NAMES = {**JP_POKEMON_SET_NAMES, "MC": "Start Deck 100 Battle Collection"}


def pokemon_set_ids(set_name: object, sets: Iterable[Mapping[str, Any]]) -> dict[str, set[str]]:
    """language -> TCGdex set ids that a Pokemon catalogue set name names (English title, or the
    reviewed English name of a Japanese set in card_pages.JP_POKEMON_SET_NAMES)."""
    wanted = normalized(set_name)
    found: dict[str, set[str]] = defaultdict(set)
    if not wanted:
        return found
    for row in sets:
        if row.get("system_code") != "POKEMON_TCG" or row.get("provider") != "TCGdex":
            continue
        language, set_id = str(row.get("language")), str(row.get("set_id"))
        title = row.get("name") if language == "English" else JP_SET_NAMES.get(set_id)
        if title and normalized(title) == wanted:
            found[language].add(set_id)
    return found


# --- Language evidence from the held copies (second pass, 15 Dec 2026) ----------------------------
#
# Where inventory_items.language comes from, per creation path:
#  * Collectr import (imports.py:247-253): the export has no Language column, so every row takes the
#    batch default_language: a DEFAULT, not a statement about the card. Several Japanese Pokemon
#    copies were later corrected English -> Japanese by hand (audit_events), which confirms that.
#  * September Shopify setup: the language came from our own records; the shop titles were written
#    from the same records (catalogue_library_links.resolvability), so they corroborate nothing.
#  * Owner scan / graded-certificate scan (owner_portal_api, source OWNER_SCAN /
#    OWNER_GRADED_CERTIFICATE_SCAN, seller_confirmed): the seller confirms the printing and its
#    language on the scan; an unreadable language is stored as 'Unknown', never defaulted.
# So a language is taken from held copies only when at least one seller-confirmed scan states it and
# every active copy (imported ones included) records the same language. Imported defaults alone never
# decide; One Piece set titles do not either (Collectr files Japanese cards under English titles).

SCAN_SOURCES = frozenset({"OWNER_SCAN", "OWNER_GRADED_CERTIFICATE_SCAN"})


def held_language_evidence(held: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """{languages: every language the active copies record, stated: the one language seller-confirmed
    scans state when every copy agrees (else None), why_not: the reason when there is none}."""
    held = list(held)
    languages = sorted({str(clean_language(h.get("language")) or "") for h in held} - {""})
    stated = {str(clean_language(h.get("language")) or "") for h in held
              if not h.get("imported") and h.get("source") in SCAN_SOURCES and h.get("seller_confirmed")}
    stated -= {"", "Unknown"}
    if len(stated) == 1 and languages == sorted(stated):
        return {"languages": languages, "stated": next(iter(stated)), "why_not": None}
    if not held:
        why = "LANGUAGE_UNKNOWN_NO_HELD_COPIES"
    elif len(languages) > 1:
        why = "LANGUAGE_UNKNOWN_HELD_COPIES_DISAGREE"
    elif not stated:
        why = "LANGUAGE_UNKNOWN_ONLY_AN_IMPORT_DEFAULT"
    else:
        why = "LANGUAGE_UNKNOWN_HELD_COPIES_DISAGREE"
    return {"languages": languages, "stated": None, "why_not": why}


# --- The plan ------------------------------------------------------------------------------------

def _ref_key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(row["provider"]), str(row["provider_id"]), str(row["language"]))


def _candidate(row: Mapping[str, Any]) -> dict[str, Any]:
    return {"provider": row["provider"], "provider_id": row["provider_id"], "language": row["language"],
            "set_name": row.get("set_name"), "has_picture": bool(str(row.get("image_url") or "").strip()),
            "has_price": bool(row.get("has_price"))}


def _set_matches(system: str, row: Mapping[str, Any], code: str | None,
                 pokemon_ids: Mapping[str, set[str]]) -> bool:
    if system == "POKEMON_TCG":
        return str(row["set_id"]) in pokemon_ids.get(str(row["language"]), set())
    return code is not None and code in set_codes(row.get("set_name"), row.get("set_id"))


def candidates_in(product: Mapping[str, Any], refs: list[Mapping[str, Any]], language: str, *,
                  system: str, code: str | None, pokemon_ids: Mapping[str, set[str]],
                  bare_name: str, treatment: str) -> tuple[list[Mapping[str, Any]], str]:
    """The printings of this row in one language, and the rule that chose them."""
    number = collector_key(product.get("card_number"))
    same = [r for r in refs if r["system_code"] == system and str(r["language"]) == language
            and collector_key(r.get("card_number")) == number
            and _set_matches(system, r, code, pokemon_ids)]
    english_names = {normalized(r.get("name")) for r in refs if r["system_code"] == system
                     and str(r["language"]) == "English" and collector_key(r.get("card_number")) == number}

    def named(rows: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        # English printings carry an English name: it must be the row's own. A Japanese printing's name
        # is checked against its English counterpart at the same number when the library has one.
        want = normalized(bare_name)
        if language == "English":
            return [r for r in rows if normalized(r.get("name")) == want]
        if system != "POKEMON_TCG" and english_names and want not in english_names:
            return []
        return rows

    if system == "POKEMON_TCG":
        return named(same), "SET_NUMBER_NAME" if language == "English" else "SET_NUMBER"
    wanted = TREATMENT_SUFFIX[treatment]
    exact = named([r for r in same if printing_suffix(r["provider_id"]) == wanted])
    prefix = re.match(r"([A-Z]+\d*)-", str(product.get("card_number") or "").strip().upper())
    own_release = bool(prefix) and code == prefix[1]
    if exact or treatment != "BASE" or own_release:
        # In the card's own release an unmarked row is the base printing and nothing else.
        return exact, "SET_NUMBER_TREATMENT"
    # An unmarked row from ANOTHER set that holds this number only as a printing of another kind (a
    # promo-set printing, a starter-deck reprint): it is that printing when it is the only one there.
    return named(same), "ONLY_PRINTING_IN_SET"


def plan_row(product: Mapping[str, Any], refs: list[Mapping[str, Any]],
             sets: list[Mapping[str, Any]], titles: Mapping[str, Mapping[str, set[str]]]) -> dict[str, Any]:
    """One catalogue row's verdict. Pure: never chooses by price or picture."""
    entry: dict[str, Any] = {
        "catalogue_id": str(product["id"]), "game": product.get("game"), "name": product.get("name"),
        "set_name": product.get("set_name"), "card_number": product.get("card_number"),
        "variant": product.get("variant"), "language": product.get("language"),
        "product_type": product.get("product_type"), "target": None, "candidates": [],
        "inferred_language": None, "language_basis": None, "rule": None, "confidence": None}

    def verdict(status: str, reason: str, **extra: Any) -> dict[str, Any]:
        entry.update(status=status, reason=reason, **extra)
        return entry

    if product.get("product_type") != "CARD":
        return verdict("NO_REFERENCE", "NOT_A_CARD")
    system = SYSTEM_BY_GAME.get(str(product.get("game") or ""))
    if product.get("game") == "Dragon Ball Super":
        system = product.get("profile_system_code")
    language = clean_language(product.get("language"))
    if language == "Korean":
        return verdict("NO_REFERENCE", "KOREAN_COLLECTION_ONLY_NEVER_PRICED")
    if product.get("blocked"):
        return verdict("BLOCKED", "REVIEW_OR_REJECTED_MARKET_MAPPING")
    if EVENT_SET.search(str(product.get("set_name") or "")) and "promo" not in str(product.get("set_name")).casefold():
        return verdict("NO_REFERENCE", "EVENT_OR_PRE_RELEASE_PRINTING_NOT_IN_LIBRARY")
    if system not in SYSTEMS:
        return verdict("NO_REFERENCE", "GAME_NOT_COVERED_BY_THIS_RULE")
    if not re.search(r"\d", str(product.get("card_number") or "")):
        return verdict("NO_REFERENCE", "NO_CARD_NUMBER")
    if language is not None and language not in LANGUAGES:
        return verdict("NO_REFERENCE", "LANGUAGE_NOT_IN_LIBRARY")
    bare_name, treatment, other = read_name(product.get("name"), product.get("card_number"))
    entry["treatment"] = treatment
    number = collector_key(product.get("card_number"))
    at_number = [r for r in refs if r["system_code"] == system and collector_key(r.get("card_number")) == number
                 and str(r["language"]) in LANGUAGES]
    if system == "POKEMON_TCG" and str(product.get("variant") or "") not in POKEMON_FINISHES:
        treatment = "OTHER"
        other = other or [f"variant {product.get('variant')}"]
    if treatment == "OTHER":
        entry["candidates"] = [_candidate(r) for r in at_number if language in (None, str(r["language"]))]
        if not entry["candidates"]:
            return verdict("NO_REFERENCE", "LIBRARY_LACKS_THIS_NUMBER_IN_LANGUAGE", markers=other)
        return verdict("NOT_LINKED", "VARIANT_NOT_RECOGNISED", markers=other)

    code = None if system == "POKEMON_TCG" else product_set_code(
        system, product.get("set_name"), titles.get(system, {}), product.get("card_number"))
    pokemon_ids = pokemon_set_ids(product.get("set_name"), sets) if system == "POKEMON_TCG" else {}
    if system == "POKEMON_TCG":
        set_languages = {lang for lang, ids in pokemon_ids.items() if ids and lang in LANGUAGES}
    elif code is None:
        set_languages = set()
    else:
        set_languages = {str(s["language"]) for s in sets if s.get("system_code") == system
                         and str(s["language"]) in LANGUAGES and code in set_codes(s.get("name"), s.get("set_id"))}
    if not set_languages:
        entry["candidates"] = [_candidate(r) for r in at_number if language in (None, str(r["language"]))]
        return verdict("NO_REFERENCE", "SET_NOT_IN_LIBRARY")
    if language is None:
        held = held_language_evidence(product.get("held") or [])
        entry["held_languages"] = held["languages"]
        if "Korean" in held["languages"]:
            return verdict("NO_REFERENCE", "KOREAN_COLLECTION_ONLY_NEVER_PRICED")
        if len(set_languages) == 1:
            language = next(iter(set_languages))
            # The set says the language; held copies that record another one veto it.
            if held["languages"] and set(held["languages"]) != {language}:
                return verdict("NOT_LINKED", "HELD_COPIES_CONTRADICT_THE_SET_LANGUAGE")
            entry["language_basis"] = "SET_EXISTS_IN_ONE_LANGUAGE"
        elif held["stated"] and held["stated"] in set_languages:
            language = held["stated"]
            entry["language_basis"] = "SELLER_CONFIRMED_SCAN_ALL_COPIES_AGREE"
        else:
            per_language = {lang: [_candidate(r) for r in candidates_in(
                product, refs, lang, system=system, code=code, pokemon_ids=pokemon_ids,
                bare_name=bare_name, treatment=treatment)[0]] for lang in sorted(set_languages)}
            entry["candidates"] = [c for rows in per_language.values() for c in rows]
            return verdict("NOT_LINKED", held["why_not"] or "LANGUAGE_UNKNOWN_SET_IN_SEVERAL_LANGUAGES",
                           matches_by_language={k: len(v) for k, v in per_language.items()})
        entry["inferred_language"] = language
    elif language not in set_languages:
        return verdict("NO_REFERENCE", "SET_NOT_IN_LIBRARY_IN_THIS_LANGUAGE")
    found, rule = candidates_in(product, refs, language, system=system, code=code, pokemon_ids=pokemon_ids,
                                bare_name=bare_name, treatment=treatment)
    unique = {_ref_key(r): r for r in found}
    entry["candidates"] = [_candidate(r) for r in unique.values()]
    if not unique:
        in_language = any(str(r["language"]) == language for r in at_number)
        return verdict("NO_REFERENCE", "LIBRARY_LACKS_THIS_PRINTING" if in_language
                       else "LIBRARY_LACKS_THIS_NUMBER_IN_LANGUAGE")
    if len(unique) > 1:
        return verdict("NOT_LINKED", "AMBIGUOUS_SEVERAL_PRINTINGS")
    row = next(iter(unique.values()))
    full = rule != "ONLY_PRINTING_IN_SET" and entry["inferred_language"] is None
    entry.update(target={**_candidate(row), "system_code": row["system_code"], "source_url": row.get("source_url"),
                         "variant_key": ""},
                 rule=rule if entry["inferred_language"] is None else f'{rule}+{entry["language_basis"]}',
                 confidence=1 if full else 0.95)
    profile = product.get("profile_system_code")
    if not profile:
        return verdict("BLOCKED", "NO_CATALOGUE_PROFILE")
    if profile != row["system_code"]:
        return verdict("BLOCKED", "PROFILE_SYSTEM_MISMATCH")
    return verdict("WOULD_LINK", "UNIQUE_PRINTING")


def plan(products: list[Mapping[str, Any]], refs_by_product: Mapping[str, list[Mapping[str, Any]]],
         sets: list[Mapping[str, Any]], linked: Mapping[tuple[str, str, str], set[tuple[str, str]]]) -> list[dict]:
    """Every row's verdict, then the cross-row rules. ``linked`` maps (provider, provider_id, language)
    to {(catalogue_id, variant_key)} already linked."""
    titles: dict[str, dict[str, set[str]]] = {
        system: title_index(s for s in sets if s.get("system_code") == system) for system in SYSTEMS}
    entries = [plan_row(p, list(refs_by_product.get(str(p["id"]), [])), sets, titles) for p in products]
    by_printing: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        if entry["status"] == "WOULD_LINK":
            t = entry["target"]
            by_printing[(t["provider"], t["provider_id"], t["language"])].append(entry)
    for key, group in by_printing.items():
        holders = {cid for cid, _ in linked.get(key, set())} - {e["catalogue_id"] for e in group}
        if holders:
            for entry in group:
                entry.update(status="BLOCKED", reason="PRINTING_LINKED_TO_ANOTHER_ROW", linked_rows=sorted(holders))
            continue
        if len(group) == 1:
            continue
        finishes = [str(e.get("variant") or "") for e in group]
        twins = (all(e["target"]["system_code"] == "POKEMON_TCG" for e in group)
                 and all(f in POKEMON_FINISHES for f in finishes) and len(set(finishes)) == len(finishes))
        for entry in group:
            if twins:
                entry["target"]["variant_key"] = str(entry["variant"])  # each finish priced apart
            else:
                entry.update(status="BLOCKED", reason="TWO_ROWS_FOR_ONE_PRINTING",
                             duplicates=sorted(e["catalogue_id"] for e in group if e is not entry))
    return entries


def summarise(entries: list[Mapping[str, Any]]) -> dict[str, Any]:
    counts: dict[str, int] = defaultdict(int)
    reasons: dict[str, int] = defaultdict(int)
    for entry in entries:
        counts[entry["status"]] += 1
        reasons[f'{entry["status"]}:{entry["reason"]}'] += 1
    would = [e for e in entries if e["status"] == "WOULD_LINK"]
    return {"rows": len(entries), "by_status": dict(counts), "by_reason": dict(sorted(reasons.items())),
            "would_link_gain_picture": sum(1 for e in would if e["target"]["has_picture"]),
            "would_link_gain_price": sum(1 for e in would if e["target"]["has_price"]),
            "would_link_language_inferred": sum(1 for e in would if e["inferred_language"])}


# --- Database ------------------------------------------------------------------------------------

UNLINKED_HELD_SQL = """select p.id from tcg.catalogue_products p
where exists(select 1 from tcg.inventory_items i where i.catalogue_id=p.id and i.status=any($1::text[]))
  and not exists(select 1 from tcg.provider_catalogue_mappings m where m.catalogue_id=p.id)
order by p.id"""
REFERENCES_SQL = """select r.provider,r.system_code,r.language,r.provider_id,r.set_id,r.name,r.card_number,
       r.rarity,r.image_url,r.source_url,s.name as set_name,
       (exists(select 1 from tcg.reference_market_prices m
               where (m.provider,m.system_code,m.language,m.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
                 and jsonb_array_length(m.quotes)>0)
        or exists(select 1 from tcg.reference_catalogue_prices b
               where (b.provider,b.system_code,b.language,b.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
                 and jsonb_array_length(b.quotes)>0)) as has_price
from tcg.reference_cards r join tcg.reference_sets s using(provider,system_code,language,set_id)
where r.system_code=any($1::text[]) and r.number_key=any($2::text[]) and r.language=any($3::text[])
  and (s.release_date is null or s.release_date<=current_date)"""
HELD_SQL = """select catalogue_id,language,import_batch_id is not null as imported,source_record->>'source' as source,
       coalesce((source_record->>'seller_confirmed')::boolean,false) as seller_confirmed
from tcg.inventory_items where catalogue_id=any($1::uuid[]) and status=any($2::text[])"""
SETS_SQL = """select provider,system_code,language,set_id,name from tcg.reference_sets
where system_code=any($1::text[]) and language=any($2::text[])"""
LINKED_SQL = """select source_provider,provider_id,provider_language,provider_variant_key,catalogue_id
from tcg.provider_catalogue_mappings
where provider_entity_type='CARD_PRINTING' and match_status<>'RETIRED' and provider_id=any($1::text[])"""
# Only a row that still has no link at all; the unique key refuses a printing taken meanwhile.
INSERT_SQL = """insert into tcg.provider_catalogue_mappings(
    catalogue_id,system_code,source_provider,provider_entity_type,provider_id,provider_variant_key,
    provider_language,source_reference,match_status,verification_basis,confidence,verified_by_user_id,
    verified_at,metadata)
select $1,$2,$3,'CARD_PRINTING',$4,$5,$6,$7,'VERIFIED','DETERMINISTIC_EXACT',$8,null,clock_timestamp(),$9::jsonb
where not exists(select 1 from tcg.provider_catalogue_mappings m where m.catalogue_id=$1)
on conflict (source_provider,provider_entity_type,provider_id,provider_variant_key,provider_language) do nothing
returning id"""


async def load_plan(connection: Any) -> list[dict[str, Any]]:
    ids = [r["id"] for r in await connection.fetch(UNLINKED_HELD_SQL, list(HELD_STATUSES))]
    if not ids:
        return []
    products = [dict(r) for r in await connection.fetch(PRODUCTS_SQL, ids)]
    held: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in await connection.fetch(HELD_SQL, ids, list(HELD_STATUSES)):
        held[str(row["catalogue_id"])].append(dict(row))
    for product in products:
        product["held"] = held.get(str(product["id"]), [])
    keys = sorted({collector_key(p.get("card_number")) for p in products if p.get("card_number")} - {""})
    refs = [dict(r) for r in await connection.fetch(REFERENCES_SQL, list(SYSTEMS), keys, list(LANGUAGES))] if keys else []
    sets = [dict(r) for r in await connection.fetch(SETS_SQL, list(SYSTEMS), list(LANGUAGES))]
    by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ref in refs:
        by_key[collector_key(ref.get("card_number"))].append(ref)
    refs_by_product = {str(p["id"]): by_key.get(collector_key(p.get("card_number")), []) for p in products}
    linked: dict[tuple[str, str, str], set[tuple[str, str]]] = defaultdict(set)
    provider_ids = sorted({str(r["provider_id"]) for r in refs})
    if provider_ids:
        for row in await connection.fetch(LINKED_SQL, provider_ids):
            linked[(str(row["source_provider"]), str(row["provider_id"]), str(row["provider_language"]))].add(
                (str(row["catalogue_id"]), str(row["provider_variant_key"] or "")))
    return plan(products, refs_by_product, sets, linked)


class _Skip(Exception):
    """Undo this row's savepoint and report it skipped."""


async def apply_plan(connection: Any, *, limit: int = MAX_PER_PASS) -> dict[str, Any]:
    """Link every WOULD_LINK row, one savepoint each. Idempotent: a linked row leaves the plan."""
    entries = await load_plan(connection)
    results = []
    for entry in [e for e in entries if e["status"] == "WOULD_LINK"][:limit]:
        target, cid = entry["target"], UUID(entry["catalogue_id"])
        evidence = {"rule": RULE, "match_rule": entry["rule"], "verified_by": "SYSTEM_UNIQUE_MATCH",
                    "treatment": entry.get("treatment"), "inferred_language": entry["inferred_language"],
                    "language_basis": entry["language_basis"], "held_languages": entry.get("held_languages"),
                    "printing": f'{target["provider"]}:{target["language"]}:{target["provider_id"]}'}
        source = target.get("source_url") if str(target.get("source_url") or "").startswith("https://") else None
        try:
            async with connection.transaction():
                if entry["inferred_language"] and not await connection.fetchval(
                        SET_LANGUAGE_SQL, cid, entry["inferred_language"], json.dumps(evidence)):
                    raise _Skip("LANGUAGE_SET_MEANWHILE")
                inserted = await connection.fetchval(
                    INSERT_SQL, cid, target["system_code"], target["provider"], target["provider_id"],
                    target.get("variant_key", ""), target["language"], source, entry["confidence"],
                    json.dumps(evidence))
                if not inserted:
                    raise _Skip("LINKED_MEANWHILE")
        except _Skip as skipped:
            results.append({"catalogue_id": entry["catalogue_id"], "status": "SKIPPED", "reason": str(skipped)})
            continue
        except asyncpg.PostgresError as exc:
            results.append({"catalogue_id": entry["catalogue_id"], "status": "REFUSED", "sqlstate": exc.sqlstate,
                            "reason": REFUSALS.get(str(exc.sqlstate), f"DATABASE_REFUSED_{exc.sqlstate}")})
            continue
        results.append({"catalogue_id": entry["catalogue_id"], "status": "LINKED", "target": target,
                        "inferred_language": entry["inferred_language"]})
        logger.info("UNLINKED_STOCK_LINK catalogue=%s printing=%s rule=%s", entry["catalogue_id"],
                    evidence["printing"], entry["rule"])
    counts: dict[str, int] = defaultdict(int)
    for row in results:
        counts[row["status"]] += 1
    return {"mode": "APPLY", "counts": dict(counts), "results": results, "plan": summarise(entries)}


_last_daily: date | None = None


async def daily_pass(pool: Any, actor: UUID, *, today: date | None = None) -> dict[str, Any] | None:
    """Catalogue daily-pass hook: links new and old unlinked stock once a UTC day. Flag off: nothing,
    not even a read. Never raises (except cancellation), so the rest of the pass carries on."""
    global _last_daily
    if not enabled():
        return None
    today = today or datetime.now(timezone.utc).date()
    if _last_daily == today:
        return None
    try:
        async with user_connection(pool, actor, f"unlinked-stock:{uuid4()}") as connection:
            await require_platform_admin(connection)
            report = await apply_plan(connection)
        _last_daily = today
        logger.warning("UNLINKED_STOCK_LINKS %s", json.dumps({"counts": report["counts"], **report["plan"]},
                                                              sort_keys=True))
        return report
    except Exception as exc:  # noqa: BLE001 - the daily pass must carry on
        logger.error("UNLINKED_STOCK_LINKS_FAILED %s", type(exc).__name__)
        return {"reason": type(exc).__name__}


# --- Founder routes ------------------------------------------------------------------------------

router = APIRouter(prefix="/api/v1/founder/catalogue/library-links/unlinked-stock", tags=["catalogue"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("/report")
async def unlinked_stock_report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: every held catalogue row with no link, and what this rule would do. Writes nothing."""
    request_id = getattr(request.state, "request_id", None) or f"unlinked-stock:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        entries = await load_plan(connection)
    return {"mode": "DRY_RUN", "enabled": enabled(), "summary": summarise(entries), "rows": entries,
            "apply": {"confirm": CONFIRMATION, "needs": f"{SETTING}=true"},
            "note": "Nothing was changed. Only WOULD_LINK rows are linked, each to its one library printing."}


class UnlinkedApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["LINK_UNLINKED_STOCK"]


@router.post("/apply")
async def unlinked_stock_apply(payload: UnlinkedApply, request: Request,
                               user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Link the WOULD_LINK rows now (the daily pass does the same). Refused while the switch is off."""
    if not enabled():
        raise HTTPException(409, f"{SETTING} is off: nothing is linked. The report shows what would be.")
    request_id = getattr(request.state, "request_id", None) or f"unlinked-stock-apply:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
        await require_platform_admin(connection)
        return await apply_plan(connection)
