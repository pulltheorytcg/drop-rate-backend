"""English display text for Japanese printings (owner decision 19 Dec 2026).

"When I've got Japanese cards on there, the data shows up in Japanese as well. Even though it's a
Japanese card, it should still be written in English."

A Japanese (or other non-English) library printing keeps everything that makes it that printing:
its row, id, number, language, picture and price are never read or written here. This module only
adds English words beside it, in two side tables (migration
``20261219130000_reference_english_display.sql``):

* ``tcg.reference_display_text``      one row per library printing: ``name_en``, ``rarity_en``
* ``tcg.reference_set_display_text``  one row per library set: ``name_en``

The stored Japanese text stays in ``tcg.reference_cards`` / ``tcg.reference_sets`` exactly as it is,
so typing or scanning the Japanese name finds the card as before. An answer that shows the English
text also carries the original (``original_name``, ``original_set_name``, ``original_rarity``).

Where each English value comes from, exact identity only, in this order. Nothing is translated by
a model, guessed or romanised; where no exact value exists the field stays empty and the screen
keeps the original text (``report["missing"]`` counts them):

Card name
1. the stored name is already Latin text: nothing is stored, the name is shown as it is;
2. One Piece / Dragon Ball Fusion World: the English library record with the same printing id when
   the libraries give exactly one name (``LIBRARY_SAME_PRINTING_ID``); else the English records with
   the same collector number when they all agree on one name (``LIBRARY_ENGLISH_TWIN_BY_NUMBER``).
   A number whose English records disagree gets no name;
3. Pokémon: the PokeAPI species table, as card pages and listings already use
   (``POKEMON_SPECIES_TABLE``: species, known form prefixes, known mechanic suffixes, the listed
   trainer owners); basic Energy from the fixed type table (``POKEMON_ENERGY_TABLE``);
4. Pokémon: the English name CardTrader publishes for that Japanese printing
   (``CARDTRADER_JAPANESE_EXPANSION_NUMBER``). Used only inside a reviewed Japanese expansion
   (``POKEMON_EXPANSIONS``: our set id -> CardTrader's expansion code and exact name, both must match
   the live expansion list exactly once), only by the exact collector number, only when CardTrader
   has exactly one name for that number, and only when the expansion passes the cross-check: where
   our own species-table name (or stored Latin name) and CardTrader's name can be compared they must
   agree (``GATE_*`` constants). Inside a set, an English name that would stand for two different
   Japanese names, or a Japanese name given two different English names, names neither.

Set name
1. already Latin: shown as it is;
2. One Piece / Fusion World: the English library set with the same printed set code, read as its
   title in words and shown with the Japanese set's own code ("Romance Dawn [OP-01]"); else Bandai's
   own product words (``card_pages.english_set_name``) when the result is clean English;
3. Pokémon: the reviewed table ``card_pages.JP_POKEMON_SET_NAMES``; else the name of the reviewed
   CardTrader Japanese expansion.

Rarity: a fixed table of official terms (``RARITY_WORDS``).

Sources and terms relied on: our own library (TCGdex, Bandai Official, Punk Records records already
held); PokeAPI species names (BSD-3-Clause, ``backend/data/POKEAPI_LICENSE.md``); CardTrader API
product export, names only (https://static.cardtrader.com/en/pages/terms-of-service; the API may be
used to handle inventory on CardTrader or other marketplaces, see docs/CARDTRADER_MEDIA.md). No
CardTrader price, offer or picture is read here.

Switches (both default off):
* ``TCG_ENGLISH_DISPLAY_FILL_ENABLED``  the daily job may fill the two side tables;
* ``TCG_ENGLISH_DISPLAY_ENABLED``       API answers show the English text.
With the display switch on and the migration missing, or the read failing, answers are unchanged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import unicodedata
from collections import Counter, defaultdict
from typing import Any, Iterable, Mapping
from uuid import uuid4

RULE = "ENGLISH_DISPLAY_20261219"
JOB = "english_display_text"
DISPLAY_FLAG = "TCG_ENGLISH_DISPLAY_ENABLED"
FILL_FLAG = "TCG_ENGLISH_DISPLAY_FILL_ENABLED"
CARDTRADER_TERMS = "https://static.cardtrader.com/en/pages/terms-of-service"
POKEMON = "POKEMON_TCG"
BANDAI_TWIN_SYSTEMS = frozenset({"ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_FUSION_WORLD"})
CARDTRADER_POKEMON_GAME_ID = 5
CARDTRADER_POKEMON_SINGLE_CATEGORY = 73
REQUEST_PAUSE_SECONDS = 1.1
MAX_EXPANSION_REQUESTS = 150
DAILY_TIMEOUT_SECONDS = 1500
REFRESH_AFTER_DAYS = 30
# Cross-check of a CardTrader expansion against names we can already read ourselves.
GATE_MIN_COMPARED = 5          # at least this many numbers compared ...
GATE_MIN_NUMBER_SHARE = 0.90   # ... this share of our numbers present at CardTrader ...
GATE_MAX_DISAGREE_SHARE = 0.02  # ... and at most this share of the compared names disagreeing.

log = logging.getLogger(__name__)

_NATIVE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uff66-\uff9f]")
_LATIN = re.compile(r"[A-Za-z]")

# Official English terms for the only non-English rarity text in the library.
RARITY_WORDS = {"SPカード": "SP Card"}

_ENERGY_TYPES = {"草": "Grass", "炎": "Fire", "水": "Water", "雷": "Lightning", "超": "Psychic", "闘": "Fighting",
                 "悪": "Darkness", "鋼": "Metal", "フェアリー": "Fairy"}
_ENERGY = re.compile(r"^(基本)?(" + "|".join(_ENERGY_TYPES) + r")エネルギー$")

# Reviewed 19 Dec 2026 against CardTrader's live expansion list (game 5) and tcg.reference_sets:
# our TCGdex Japanese set id -> (CardTrader expansion code, exact expansion name). Every entry's
# product export was replayed that day against our numbers (see docs/ENGLISH_DISPLAY_TEXT.md).
# The 1996-2001 sets PMCG1-6 and neo1-4 are absent on purpose: those cards carry no collector
# number at the source, so no exact number match exists.
POKEMON_EXPANSIONS: dict[str, tuple[str, str]] = {
    "CP1": ("cp1", "Magma Gang VS Aqua Gang: Double Crisis"),
    "CP2": ("cp2", "Legendary Shine Collection"),
    "SM1M": ("sm1m", "Collection Moon"),
    "SM1S": ("sm1s", "Collection Sun"),
    "SM2L": ("sm2l", "Alolan Moonlight"),
    "SM2K": ("sm2k", "Islands Await You"),
    "SM3H": ("sm3h", "To Have Seen the Battle Rainbow"),
    "SM3N": ("sm3n", "Darkness that Consumes Light"),
    "SM4S": ("sm4s", "Awakened Heroes"),
    "SM4A": ("sm4a", "Ultradimensional Beasts"),
    "SM5S": ("sm5s", "Ultra Sun"),
    "SM5M": ("sm5m", "Ultra Moon"),
    "SM6": ("sm6", "Forbidden Light JP"),
    "SM6a": ("sm6a", "Dragon Storm"),
    "SM6b": ("sm6b", "Champion Road"),
    "SM7": ("sm7", "Sky-Splitting Charisma"),
    "SM7a": ("sm7a", "Thunderclap Spark"),
    "SM7b": ("sm7b", "Fairy Rise"),
    "SM8": ("sm8", "Super-Burst Impact"),
    "SM8b": ("sm8b", "High Class Pack GX Ultra Shiny"),
    "SM8a": ("sm8a", "Dark Order"),
    "SM9": ("sm9", "Tag Bolt"),
    "SM9a": ("sm9a", "Night Unison"),
    "SM9b": ("sm9b", "Full Metal Wall"),
    "SM10": ("sm10", "Double Blaze"),
    "SM10a": ("sm10a", "GG End"),
    "SM10b": ("sm10b", "Sky Legend"),
    "SM11": ("sm11", "Miracle Twin"),
    "SM11a": ("sm11a", "Remix Bout"),
    "SM11b": ("sm11b", "Dream League"),
    "SM12": ("sm12", "Alter Genesis"),
    "SM12a": ("sm12a", "Tag Team GX: Tag All Stars"),
    "S5R": ("s5r", "Rapid Strike Master"),
    "S6H": ("s6h", "Silver Lance"),
    "S6K": ("s6k", "Jet Black Spirit"),
    "S7D": ("s7d", "Towering Perfection"),
    "S8": ("s8", "Fusion Arts"),
    "S8b": ("s8b", "VMAX Climax"),
    "S9": ("s9", "Star Birth"),
    "S9a": ("s9a", "Battle Region"),
    "S10P": ("s10p", "Space Juggler"),
    "S10D": ("s10d", "Time Gazer"),
    "S10a": ("s10a", "Dark Phantasma"),
    "S11": ("s11", "Lost Abyss"),
    "S11a": ("s11a", "Incandescent Arcana"),
    "S12": ("s12", "Paradigm Trigger"),
    "S12a": ("s12a", "VSTAR Universe"),
    "SV1V": ("sv1v", "Violet ex"),
    "SV1S": ("sv1s", "Scarlet ex"),
    "SV1a": ("sv1a", "Triplet Beat"),
    "SV2D": ("sv2d", "Clay Burst"),
    "SV2P": ("sv2p", "Snow Hazard"),
    "SV2a": ("sv2a", "Pokémon Card 151"),
    "WCS23": ("wcs23", "World Championships 2023 Yokohama Deck -Pikachu-"),
    "SV3": ("sv3", "Ruler of the Black Flame"),
    "SV3a": ("sv3a", "Raging Surf"),
    "SV4K": ("sv4k", "Ancient Roar"),
    "SV4M": ("sv4m", "Future Flash"),
    "SV4a": ("sv4a", "Shiny Treasure ex"),
    "SV5M": ("sv5m", "Cyber Judge"),
    "SV5K": ("sv5k", "Wild Force"),
    "SV5a": ("sv5a", "Crimson Haze"),
    "SV6": ("sv6", "Mask of Change"),
    "SV6a": ("sv6a", "Night Wanderer"),
    "SVK": ("svk", "Stellar Miracle Deck Build Box"),
    "SV7": ("sv7", "Stellar Miracle"),
    "SVLS": ("svls", "Stellar Tera Type Starter Set Ceruledge ex"),
    "SVLN": ("svln", "Stellar Tera Type Starter Set Sylveon ex"),
    "SV7a": ("sv7a", "Paradise Dragona"),
    "SV8": ("sv8", "Super Electric Breaker"),
    "SV8a": ("sv8a", "Terastal Festival ex"),
    "SV9": ("sv9", "Battle Partners"),
    "SV9a": ("sv9a", "Heat Wave Arena"),
    "SV10": ("sv10", "The Glory of Team Rocket"),
    "SV11W": ("sv11w", "White Flare | sv11W"),
    "SV11B": ("sv11b", "Black Bolt | sv11B"),
    "M1L": ("m1l", "Mega Brave"),
    "M1S": ("m1s", "Mega Symphonia"),
    "MBG": ("mbg", "Starter Set MEGA Mega Gengar ex"),
    "M2": ("m2", "Inferno X"),
    "M2a": ("m2a", "MEGA Dream ex"),
    "MC": ("mc", "MEGA Start Deck 100 Battle Collection"),
    "M3": ("m3", "Nihil Zero"),
    "M4": ("m4", "Ninja Spinner"),
    "M5": ("m5", "Abyss Eye"),
    "M6": ("m6", "Storm Emeralda"),
    "M6a": ("m6a", "30th Celebration JP"),
    "MF": ("mf", "30th Celebration Premium Deck Set"),
    "S5I": ("s5l", "Single Strike Master"),
    "SM4p": ("sm4", "GX Battle Boost"),
    "SM5p": ("sm5plus", "Ultra Force"),
    "SM1p": ("sm1plus", "Strength Expansion Pack Sun & Moon"),
    "SM2p": ("sm2plus", "Facing a New Trial"),
    "SM3p": ("sm3", "Strength Expansion Pack Shining Legends"),
    "VS1": ("pvs", "Pokémon VS"),
    "web1": ("pwe", "Pokémon Web"),
    "ADV1": ("exp", "ADV Expansion Pack"),
    "PCG6": ("hrt", "Holon Research Tower"),
    "PCG7": ("hof", "Holon Phantoms"),
    "E1": ("ec1", "Base Expansion Pack"),
    "E2": ("ec2", "The Town on No Map"),
    "E3": ("ec3", "Wind from the Sea"),
    "E4": ("ec4", "Split Earth"),
    "E5": ("ec5", "Mysterious Mountains"),
    "PCG1": ("fol", "Flight of Legends"),
    "PCG2": ("cbs", "Clash of the Blue Sky"),
    "PCG3": ("rgsb", "Rocket Gang Strikes Back"),
    "PCG4": ("gsso", "Golden Sky, Silvery Ocean"),
    "PCG5": ("mif", "Mirage Forest"),
    "PCG8": ("mic", "Miracle Crystal"),
    "PCG9": ("odffe", "Offense and Defense of the Furthest Ends"),
    "BW8a": ("bw8b", "Spiral Force"),
    "M-P": ("mp-promo", "M-P Promos"),
    "SV-P": ("promosv", "Scarlet & Violet Promos"),
}


def display_enabled() -> bool:
    return os.getenv(DISPLAY_FLAG, "false").strip().lower() in {"1", "true", "yes"}


def fill_enabled() -> bool:
    return os.getenv(FILL_FLAG, "false").strip().lower() in {"1", "true", "yes"}


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def native_script(value: object) -> bool:
    """True when the text carries Japanese, Chinese or Korean script."""
    return bool(_NATIVE.search(unicodedata.normalize("NFKC", _text(value))))


def english_text(value: object) -> bool:
    text = unicodedata.normalize("NFKC", _text(value))
    return bool(text) and bool(_LATIN.search(text)) and not _NATIVE.search(text)


def _name_key(value: object) -> str:
    text = unicodedata.normalize("NFKD", _text(value)).casefold().replace("’", "'")
    return re.sub(r"[^a-z0-9]", "", "".join(ch for ch in text if not unicodedata.combining(ch)))


def _card_key(card: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (str(card["provider"]), str(card["system_code"]), str(card["language"]), str(card["provider_id"]))


def _set_key(row: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (str(row["provider"]), str(row["system_code"]), str(row["language"]), str(row["set_id"]))


# --- rarity ----------------------------------------------------------------------------------------

def english_rarity(value: object) -> tuple[str | None, str]:
    text = _text(value)
    if not text or not native_script(text):
        return None, "ALREADY_ENGLISH"
    word = RARITY_WORDS.get(unicodedata.normalize("NFKC", text))
    return (word, "OFFICIAL_RARITY_TABLE") if word else (None, "NO_EXACT_ENGLISH")


# --- One Piece / Fusion World ----------------------------------------------------------------------

def bandai_indexes(english_cards: Iterable[Mapping[str, Any]]) -> tuple[dict, dict]:
    """(same printing id -> names, same collector number -> names) over the English library."""
    same_id: dict[tuple[str, str], Counter] = defaultdict(Counter)
    twins: dict[tuple[str, str, str], Counter] = defaultdict(Counter)
    for card in english_cards:
        name = _text(card.get("name"))
        if not english_text(name):
            continue
        system = str(card["system_code"])
        same_id[(system, str(card["provider_id"]))][name] += 1
        twins[(system, str(card.get("number_key") or ""), _text(card.get("card_number")))][name] += 1
    return same_id, twins


def _one_name(names: Counter | None) -> str | None:
    """The single name every record agrees on (case and spacing aside), in its commonest spelling."""
    if not names:
        return None
    if len({_name_key(name) for name in names}) != 1:
        return None
    return sorted(names.items(), key=lambda item: (-item[1], item[0]))[0][0]


def bandai_name(card: Mapping[str, Any], same_id: Mapping, twins: Mapping) -> tuple[str | None, str]:
    system = str(card["system_code"])
    if system not in BANDAI_TWIN_SYSTEMS:
        return None, "NO_EXACT_ENGLISH"
    name = _one_name(same_id.get((system, str(card["provider_id"]))))
    if name:
        return name, "LIBRARY_SAME_PRINTING_ID"
    names = twins.get((system, str(card.get("number_key") or ""), _text(card.get("card_number"))))
    if not names:
        return None, "ENGLISH_PRINTING_ABSENT"
    name = _one_name(names)
    return (name, "LIBRARY_ENGLISH_TWIN_BY_NUMBER") if name else (None, "ENGLISH_PRINTINGS_DISAGREE")


def bandai_set_name(name: object, english_set_names: Iterable[object]) -> tuple[str | None, str]:
    """"Romance Dawn [OP-01]" for "ブースターパック ROMANCE DAWN【OP-01】", from the English set with that code."""
    from .card_pages import JP_SET_WORDS, code_key, english_set_name, set_code, set_title

    text = _text(name)
    code = set_code(text)
    word = next((english for japanese, english in JP_SET_WORDS if japanese in text), "")
    if code:
        candidates = [_text(other) for other in english_set_names
                      if english_text(other) and code_key(set_code(other)) == code_key(code)]
        if len({_name_key(other) for other in candidates}) > 1 and word:
            candidates = [other for other in candidates if word.casefold() in other.casefold()]
        if candidates and len({_name_key(other) for other in candidates}) == 1:
            other = sorted(candidates)[0]
            title = set_title(other)
            other_code = set_code(other)
            if other_code and title.endswith(f" ({other_code})"):
                title = title[: -len(other_code) - 3]
            title = _text(title)
            if english_text(title):
                # The product kind as the English set itself gives it ("ULTRA DECK -…-"); a plain
                # booster pack is named by its title alone, as on existing listings.
                kind = re.match(r"^([A-Za-z][A-Za-z ]*?)\s+-", other)
                kind = " ".join(part.capitalize() for part in kind.group(1).split()) if kind else ""
                prefix = "" if not kind or kind == "Booster Pack" or kind.casefold() in title.casefold() else f"{kind}: "
                return f"{prefix}{title} [{code}]", "LIBRARY_ENGLISH_SET_BY_CODE"
    # Bandai's own product words, only when no Japanese text would be dropped to get there.
    from .card_pages import _CODE_RE

    rest = _CODE_RE.sub(" ", text)
    for japanese, _english in JP_SET_WORDS:
        rest = rest.replace(japanese, " ")
    words = _text(english_set_name(text))
    if not native_script(rest) and english_text(words):
        return words, "BANDAI_JAPANESE_PRODUCT_WORDS"
    return None, "NO_EXACT_ENGLISH"


# --- Pokémon ---------------------------------------------------------------------------------------

def pokemon_own_name(card: Mapping[str, Any]) -> tuple[str | None, str]:
    """The name we can read ourselves: species table, trainer owners, basic Energy."""
    from .card_pages import japanese_pokemon_name

    name = japanese_pokemon_name({"name": card.get("name"), "provider": card.get("provider"),
                                  "provider_id": card.get("provider_id")}, {})
    if name:
        return name, "POKEMON_SPECIES_TABLE"
    energy = _ENERGY.match(unicodedata.normalize("NFKC", _text(card.get("name"))))
    if energy:
        return f"{'Basic ' if energy.group(1) else ''}{_ENERGY_TYPES[energy.group(2)]} Energy", "POKEMON_ENERGY_TABLE"
    return None, "NO_EXACT_ENGLISH"


def collector_number(value: object, version: object = None) -> str:
    """"097" for "097", "97", "097/165" (and for a blank number with version "… | 097/165")."""
    match = re.match(r"\s*(\d+)", str(value or "")) or re.search(r"(\d+)\s*/\s*\d+", str(version or ""))
    return f"{int(match.group(1)):03d}" if match else _text(value).upper()


def reduce_blueprints(blueprints: Any) -> dict[str, Any]:
    """CardTrader product export -> {"names": {number: name | None}, "english_listed": bool}.

    Single cards only. A number with two different names maps to None (never used). Anything that is
    not a list of objects is invalid provider data and raises ValueError.
    """
    if not isinstance(blueprints, list):
        raise ValueError("CardTrader export is not a list")
    seen: dict[str, set[str]] = defaultdict(set)
    english_listed = False
    for blueprint in blueprints:
        if not isinstance(blueprint, Mapping):
            raise ValueError("CardTrader export row is not an object")
        if blueprint.get("category_id") != CARDTRADER_POKEMON_SINGLE_CATEGORY:
            continue
        fixed = blueprint.get("fixed_properties")
        number = collector_number((fixed or {}).get("collector_number") if isinstance(fixed, Mapping) else None,
                                  blueprint.get("version"))
        name = _text(blueprint.get("name")) if isinstance(blueprint.get("name"), str) else ""
        for editable in blueprint.get("editable_properties") or []:
            if isinstance(editable, Mapping) and editable.get("name") == "pokemon_language":
                values = editable.get("possible_values")
                english_listed = english_listed or (isinstance(values, list) and "en" in values)
        if number and english_text(name):
            seen[number].add(name)
    return {"names": {number: (next(iter(names)) if len(names) == 1 else None) for number, names in seen.items()},
            "english_listed": english_listed}


def find_expansion(expansions: Any, set_id: str) -> Mapping[str, Any] | None:
    """The one live CardTrader Pokémon expansion with the reviewed code and name, else None."""
    reviewed = POKEMON_EXPANSIONS.get(set_id)
    if not reviewed or not isinstance(expansions, list):
        return None
    found = [row for row in expansions if isinstance(row, Mapping)
             and row.get("game_id") == CARDTRADER_POKEMON_GAME_ID
             and str(row.get("code") or "").casefold() == reviewed[0].casefold()
             and _text(row.get("name")) == reviewed[1] and type(row.get("id")) is int and row["id"] > 0]
    return found[0] if len(found) == 1 else None


def expansion_display_name(name: object) -> str:
    """"Forbidden Light" for "Forbidden Light JP"; "White Flare" for "White Flare | sv11W"."""
    text = _text(str(name or "").split("|")[0])
    return _text(re.sub(r"\s+JP$", "", text))


def _refines(own: str, published: str) -> bool:
    """CardTrader's name says more about the same card ("Xerneas" -> "Xerneas ◇ Prism Star")."""
    a, b = _name_key(own), _name_key(published)
    return bool(a) and b.startswith(a)


def pokemon_set_plan(cards: list[Mapping[str, Any]], published: Mapping[str, Any] | None) -> tuple[dict, dict]:
    """One Japanese Pokémon set -> ({card key: (name | None, basis)}, set report).

    ``published`` is reduce_blueprints() for the set's reviewed expansion, or None when it was not
    read (no reviewed expansion, switch/token missing, provider failure). A card whose only possible
    source was not read gets basis ``SOURCE_NOT_READ`` so a stored value is left alone.
    """
    own: dict[tuple, tuple[str | None, str]] = {}
    for card in cards:
        stored = _text(card.get("name"))
        own[_card_key(card)] = (None, "ALREADY_ENGLISH") if not native_script(stored) else pokemon_own_name(card)
    report = {"cards": len(cards), "status": "NOT_READ" if published is None else "READ"}
    if published is None:
        return ({key: (name, basis if name or basis == "ALREADY_ENGLISH" else "SOURCE_NOT_READ")
                 for key, (name, basis) in own.items()}, report)

    names = published.get("names") if isinstance(published, Mapping) else None
    if not isinstance(names, Mapping) or published.get("english_listed"):
        report["status"] = "REJECTED_ENGLISH_LANGUAGE_LISTED" if isinstance(names, Mapping) else "REJECTED_INVALID"
        return own, report
    numbers = {_card_key(card): collector_number(card.get("local_id") or card.get("card_number")) for card in cards}
    by_number = Counter(numbers.values())
    present = compared = disagree = 0
    for card in cards:
        key = _card_key(card)
        theirs = names.get(numbers[key])
        if numbers[key] in names:
            present += 1
        ours = own[key][0] or (_text(card.get("name")) if own[key][1] == "ALREADY_ENGLISH" else None)
        if ours and theirs and by_number[numbers[key]] == 1:
            compared += 1
            if _name_key(ours) != _name_key(theirs) and not _refines(ours, theirs):
                disagree += 1
    report.update(numbers_present=present, compared=compared, disagree=disagree)
    numbered = sum(1 for number in numbers.values() if number.isdigit())
    if (compared < min(GATE_MIN_COMPARED, len(cards)) or present < GATE_MIN_NUMBER_SHARE * numbered
            or disagree > GATE_MAX_DISAGREE_SHARE * compared):
        report["status"] = "REJECTED_CROSS_CHECK"
        return own, report

    # One English name per Japanese name and the reverse, inside the set.
    english_for: dict[str, set[str]] = defaultdict(set)
    japanese_for: dict[str, set[str]] = defaultdict(set)
    for card in cards:
        key = _card_key(card)
        theirs = names.get(numbers[key])
        if theirs and by_number[numbers[key]] == 1 and native_script(card.get("name")):
            stored = unicodedata.normalize("NFKC", _text(card.get("name")))
            english_for[stored].add(_name_key(theirs))
            japanese_for[_name_key(theirs)].add(stored)
    out: dict[tuple, tuple[str | None, str]] = {}
    for card in cards:
        key = _card_key(card)
        name, basis = own[key]
        theirs = names.get(numbers[key]) if by_number[numbers[key]] == 1 else None
        stored = unicodedata.normalize("NFKC", _text(card.get("name")))
        if basis == "ALREADY_ENGLISH":
            # A stored Latin name is kept unless CardTrader spells the same name properly ("meowth").
            if theirs and _name_key(theirs) == _name_key(stored) and theirs != _text(card.get("name")):
                out[key] = (theirs, "CARDTRADER_JAPANESE_EXPANSION_NUMBER")
            else:
                out[key] = (None, basis)
        elif name and (not theirs or not _refines(name, theirs) or _name_key(name) == _name_key(theirs)):
            out[key] = (name, basis)
        elif not theirs:
            out[key] = (None, "NUMBER_NOT_PUBLISHED" if numbers[key] not in names else "PUBLISHED_NAMES_DISAGREE")
        elif len(english_for[stored]) > 1 or len(japanese_for[_name_key(theirs)]) > 1:
            out[key] = (name, basis) if name else (None, "PUBLISHED_NAME_NOT_DISTINCT")
        else:
            out[key] = (theirs, "CARDTRADER_JAPANESE_EXPANSION_NUMBER")
    report["status"] = "USED"
    return out, report


def pokemon_set_name(set_id: str, name: object, expansion_ok: bool) -> tuple[str | None, str]:
    from .card_pages import JP_POKEMON_SET_NAMES

    reviewed = JP_POKEMON_SET_NAMES.get(set_id)
    if reviewed:
        return reviewed, "JP_POKEMON_SET_TABLE"
    if expansion_ok and set_id in POKEMON_EXPANSIONS:
        english = expansion_display_name(POKEMON_EXPANSIONS[set_id][1])
        if english_text(english):
            return english, "CARDTRADER_EXPANSION_NAME"
    return None, "NO_EXACT_ENGLISH"


# --- the whole plan (pure) -------------------------------------------------------------------------

def build_plan(cards: Iterable[Mapping[str, Any]], sets: Iterable[Mapping[str, Any]],
               english_cards: Iterable[Mapping[str, Any]], english_sets: Iterable[Mapping[str, Any]],
               published: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Every non-English library printing and set -> its English display text, or why it has none.

    ``published``: {set_id: reduce_blueprints() result} for the Pokémon expansions that were read.
    Returns {"cards": [...], "sets": [...], "report": {...}}; nothing is read or written here.
    """
    published = published or {}
    cards = [dict(card) for card in cards if str(card.get("language")) != "English"]
    sets = [dict(row) for row in sets if str(row.get("language")) != "English"]
    same_id, twins = bandai_indexes(english_cards)
    english_set_names: dict[str, list[str]] = defaultdict(list)
    for row in english_sets:
        english_set_names[str(row["system_code"])].append(_text(row.get("name")))

    names: dict[tuple, tuple[str | None, str]] = {}
    by_set: dict[tuple, list[dict]] = defaultdict(list)
    for card in cards:
        by_set[(card["provider"], card["system_code"], card["language"], str(card["set_id"]))].append(card)
    expansions: dict[str, dict] = {}
    for (provider, system, language, set_id), members in by_set.items():
        if system == POKEMON and language == "Japanese":
            planned, report = pokemon_set_plan(members, published.get(set_id))
            names.update(planned)
            if set_id in POKEMON_EXPANSIONS:
                expansions[set_id] = report
            continue
        for card in members:
            if not native_script(card.get("name")):
                names[_card_key(card)] = (None, "ALREADY_ENGLISH")
            elif language == "Japanese":
                names[_card_key(card)] = bandai_name(card, same_id, twins)
            else:
                names[_card_key(card)] = (None, "NO_EXACT_ENGLISH")

    card_rows, counts = [], defaultdict(Counter)
    for card in cards:
        key = _card_key(card)
        name, basis = names[key]
        rarity, rarity_basis = english_rarity(card.get("rarity"))
        line = f'{card["system_code"]}/{card["language"]}'
        shown_english = bool(name) or basis == "ALREADY_ENGLISH"
        counts[line]["cards"] += 1
        counts[line]["name_native_before"] += int(native_script(card.get("name")))
        counts[line]["name_english_after"] += int(shown_english)
        counts[line][f"name:{basis}"] += 1
        if rarity_basis != "ALREADY_ENGLISH":
            counts[line][f"rarity:{rarity_basis}"] += 1
        card_rows.append({"provider": key[0], "system_code": key[1], "language": key[2], "provider_id": key[3],
                          "name_en": name, "name_basis": basis, "source_name": str(card.get("name") or ""),
                          "rarity_en": rarity, "rarity_basis": rarity_basis,
                          "source_rarity": None if card.get("rarity") is None else str(card.get("rarity"))})

    set_rows = []
    for row in sets:
        system, set_id = str(row["system_code"]), str(row["set_id"])
        if not native_script(row.get("name")):
            name, basis = None, "ALREADY_ENGLISH"
        elif system == POKEMON and row["language"] == "Japanese":
            name, basis = pokemon_set_name(set_id, row.get("name"), expansions.get(set_id, {}).get("status") == "USED")
        elif system in BANDAI_TWIN_SYSTEMS and row["language"] == "Japanese":
            name, basis = bandai_set_name(row.get("name"), english_set_names.get(system, ()))
        else:
            name, basis = None, "NO_EXACT_ENGLISH"
        line = f'{system}/{row["language"]}'
        members = len(by_set.get((row["provider"], system, row["language"], set_id), ()))
        counts[line]["sets"] += 1
        counts[line][f"set:{basis}"] += 1
        counts[line]["set_name_native_before_cards"] += members if native_script(row.get("name")) else 0
        counts[line]["set_name_english_after_cards"] += members if name or basis == "ALREADY_ENGLISH" else 0
        set_rows.append({"provider": row["provider"], "system_code": system, "language": row["language"],
                         "set_id": set_id, "name_en": name, "name_basis": basis,
                         "source_name": str(row.get("name") or "")})
    return {"cards": card_rows, "sets": set_rows,
            "report": {"rule": RULE, "by_line": {line: dict(sorted(values.items())) for line, values in sorted(counts.items())},
                       "expansions": expansions}}


# --- reading the sources ---------------------------------------------------------------------------

TABLES_SQL = """select to_regclass('tcg.reference_display_text') is not null
 and to_regclass('tcg.reference_set_display_text') is not null"""

CARDS_SQL = """select r.provider,r.system_code,r.language,r.provider_id,r.set_id,r.name,r.card_number,r.number_key,
 r.rarity,r.evidence->>'provider_local_id' as local_id
 from tcg.reference_cards r where r.language<>'English' and r.language<>'Unknown'"""
SETS_SQL = """select s.provider,s.system_code,s.language,s.set_id,s.name from tcg.reference_sets s
 where s.language<>'English' and s.language<>'Unknown'"""
ENGLISH_CARDS_SQL = """select r.system_code,r.provider_id,r.name,r.card_number,r.number_key
 from tcg.reference_cards r where r.language='English' and r.system_code=any($1::text[])"""
ENGLISH_SETS_SQL = """select s.system_code,s.name from tcg.reference_sets s
 where s.language='English' and s.provider<>'CardTrader' and s.system_code=any($1::text[])"""
STORED_SQL = """select d.provider,d.system_code,d.language,d.provider_id,d.name_en,d.name_basis,d.source_name,
 d.rarity_en,d.source_rarity,d.resolved_at from tcg.reference_display_text d"""
STORED_SETS_SQL = """select d.provider,d.system_code,d.language,d.set_id,d.name_en,d.name_basis,d.source_name
 from tcg.reference_set_display_text d"""

# Only rows that differ are written; the library row must still carry the text the name was read
# from (a printing re-imported with other text in between is skipped and picked up next pass).
WRITE_CARDS_SQL = """
insert into tcg.reference_display_text as d(provider,system_code,language,provider_id,name_en,name_basis,
  source_name,rarity_en,rarity_basis,source_rarity,rule,resolved_at)
select v.provider,v.system_code,v.language,v.provider_id,v.name_en,v.name_basis,v.source_name,v.rarity_en,
       v.rarity_basis,v.source_rarity,$11,now()
from unnest($1::text[],$2::text[],$3::text[],$4::text[],$5::text[],$6::text[],$7::text[],$8::text[],$9::text[],$10::text[])
     as v(provider,system_code,language,provider_id,name_en,name_basis,source_name,rarity_en,rarity_basis,source_rarity)
join tcg.reference_cards r on (r.provider,r.system_code,r.language,r.provider_id)
   = (v.provider,v.system_code,v.language,v.provider_id)
 and r.name=v.source_name and r.rarity is not distinct from v.source_rarity
on conflict (provider,system_code,language,provider_id) do update
set name_en=excluded.name_en,name_basis=excluded.name_basis,source_name=excluded.source_name,
    rarity_en=excluded.rarity_en,rarity_basis=excluded.rarity_basis,source_rarity=excluded.source_rarity,
    rule=excluded.rule,resolved_at=excluded.resolved_at
where (d.name_en,d.name_basis,d.source_name,d.rarity_en,d.rarity_basis,d.source_rarity)
      is distinct from (excluded.name_en,excluded.name_basis,excluded.source_name,excluded.rarity_en,
                        excluded.rarity_basis,excluded.source_rarity)
returning d.provider_id"""
WRITE_SETS_SQL = """
insert into tcg.reference_set_display_text as d(provider,system_code,language,set_id,name_en,name_basis,
  source_name,rule,resolved_at)
select v.provider,v.system_code,v.language,v.set_id,v.name_en,v.name_basis,v.source_name,$8,now()
from unnest($1::text[],$2::text[],$3::text[],$4::text[],$5::text[],$6::text[],$7::text[])
     as v(provider,system_code,language,set_id,name_en,name_basis,source_name)
join tcg.reference_sets s on (s.provider,s.system_code,s.language,s.set_id)
   = (v.provider,v.system_code,v.language,v.set_id) and s.name=v.source_name
on conflict (provider,system_code,language,set_id) do update
set name_en=excluded.name_en,name_basis=excluded.name_basis,source_name=excluded.source_name,
    rule=excluded.rule,resolved_at=excluded.resolved_at
where (d.name_en,d.name_basis,d.source_name) is distinct from (excluded.name_en,excluded.name_basis,excluded.source_name)
returning d.set_id"""
PREVIOUS_SQL = """select status,started_at,report from tcg.reference_sync_runs
 where source=$1 order by started_at desc limit 1"""
RECEIPT_SQL = """insert into tcg.reference_sync_runs(source,status,finished_at,report)
 values($1,$2,now(),$3::jsonb) returning id"""


def sets_to_read(cards: Iterable[Mapping[str, Any]], stored: Mapping[tuple, Mapping[str, Any]], *, now: float,
                 limit: int = MAX_EXPANSION_REQUESTS) -> list[str]:
    """Reviewed Pokémon sets worth one CardTrader request this pass: a set with a Japanese-script
    name that has no stored English name yet, or whose stored names are older than the refresh age.
    Sets with the most unnamed cards first; never more than ``limit``."""
    need: Counter = Counter()
    for card in cards:
        if card["system_code"] != POKEMON or card["language"] != "Japanese" or card["set_id"] not in POKEMON_EXPANSIONS:
            continue
        if not native_script(card.get("name")):
            need[card["set_id"]] += 0
            continue
        row = stored.get(_card_key(card))
        resolved = row.get("resolved_at") if row else None
        age = now - resolved.timestamp() if hasattr(resolved, "timestamp") else None
        fresh = row is not None and row.get("source_name") == card.get("name") and age is not None \
            and age < REFRESH_AFTER_DAYS * 86400
        need[card["set_id"]] += 0 if fresh else 1
    return [set_id for set_id, count in sorted(need.items(), key=lambda item: (-item[1], item[0])) if count][:limit]


async def read_published(client: Any, set_ids: list[str], *, sleep=asyncio.sleep) -> tuple[dict, dict]:
    """({set_id: reduced export}, {set_id: reason}) from CardTrader; a failed set never stops the rest."""
    published: dict[str, Any] = {}
    failed: dict[str, str] = {}
    if not set_ids:
        return published, failed
    if client is None:
        return published, {set_id: "CARDTRADER_NOT_CONFIGURED" for set_id in set_ids}
    try:
        expansions = await client.list_expansions()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return published, {set_id: f"EXPANSION_LIST_FAILED:{type(exc).__name__}" for set_id in set_ids}
    for index, set_id in enumerate(set_ids):
        expansion = find_expansion(expansions, set_id)
        if expansion is None:
            failed[set_id] = "EXPANSION_NOT_FOUND_OR_CHANGED"
            continue
        if index:
            await sleep(REQUEST_PAUSE_SECONDS)
        try:
            published[set_id] = reduce_blueprints(await client.list_blueprints(expansion_id=expansion["id"]))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failed[set_id] = f"EXPORT_FAILED:{type(exc).__name__}"
    return published, failed


def changes(plan: Mapping[str, Any], stored_cards: Mapping[tuple, Mapping[str, Any]],
            stored_sets: Mapping[tuple, Mapping[str, Any]]) -> tuple[list[dict], list[dict]]:
    """The planned rows worth writing. A card whose source was not read this pass is left alone; a
    card with a definite answer is recorded even when the answer is "no exact English name" (so the
    same set is not asked for again every day); a name already Latin with nothing stored needs no row."""
    cards = []
    for row in plan["cards"]:
        if row["name_basis"] == "SOURCE_NOT_READ":
            continue
        if row["name_basis"] == "ALREADY_ENGLISH" and not row["rarity_en"] and _card_key(row) not in stored_cards:
            continue
        cards.append(row)
    sets = [row for row in plan["sets"] if row["name_en"] or _set_key(row) in stored_sets]
    return cards, sets


async def run(pool: Any, actor: Any, *, apply: bool, client: Any = None, sleep=asyncio.sleep,
              now: float | None = None) -> dict[str, Any]:
    """One pass. ``apply=False`` reads and plans only (nothing written, no receipt)."""
    from .db import user_connection

    now = time.time() if now is None else now
    async with user_connection(pool, actor, str(uuid4())) as connection:
        if not await connection.fetchval(TABLES_SQL):
            report = {"rule": RULE, "status": "SKIPPED", "reason": "MIGRATION_MISSING", "written": 0}
            if apply:
                await connection.fetchval(RECEIPT_SQL, JOB, "INCOMPLETE", json.dumps(report))
            return report
        cards = [dict(row) for row in await connection.fetch(CARDS_SQL)]
        sets = [dict(row) for row in await connection.fetch(SETS_SQL)]
        systems = sorted(BANDAI_TWIN_SYSTEMS)
        english_cards = [dict(row) for row in await connection.fetch(ENGLISH_CARDS_SQL, systems)]
        english_sets = [dict(row) for row in await connection.fetch(ENGLISH_SETS_SQL, systems)]
        stored_cards = {_card_key(row): dict(row) for row in await connection.fetch(STORED_SQL)}
        stored_sets = {_set_key(row): dict(row) for row in await connection.fetch(STORED_SETS_SQL)}
    # CardTrader is read outside any database transaction.
    wanted = sets_to_read(cards, stored_cards, now=now)
    published, failed = await read_published(client, wanted, sleep=sleep)
    plan = build_plan(cards, sets, english_cards, english_sets, published)
    card_rows, set_rows = changes(plan, stored_cards, stored_sets)
    report = dict(plan["report"], status="PLANNED", requests=len(published) + len(failed) + (1 if wanted and client else 0),
                  sets_requested=len(wanted), provider_failures=failed, terms=CARDTRADER_TERMS,
                  cards_to_write=len(card_rows), sets_to_write=len(set_rows), written=0, sets_written=0)
    if not apply:
        return report
    async with user_connection(pool, actor, str(uuid4())) as connection:
        columns = ("provider", "system_code", "language", "provider_id", "name_en", "name_basis", "source_name",
                   "rarity_en", "rarity_basis", "source_rarity")
        written = await connection.fetch(WRITE_CARDS_SQL, *[[row[c] for row in card_rows] for c in columns], RULE)
        set_columns = ("provider", "system_code", "language", "set_id", "name_en", "name_basis", "source_name")
        sets_written = await connection.fetch(WRITE_SETS_SQL, *[[row[c] for row in set_rows] for c in set_columns], RULE)
        report.update(status="COMPLETE" if not failed else "INCOMPLETE", written=len(written),
                      sets_written=len(sets_written))
        await connection.fetchval(RECEIPT_SQL, JOB, report["status"], json.dumps(report, sort_keys=True))
    return report


def _configured_client():
    from .cardtrader_client import CardTraderClient
    from .settings import get_settings

    token = getattr(get_settings(), "cardtrader_api_token", None)
    return CardTraderClient(api_token=token, timeout_seconds=30) if token else None


async def daily_fill(pool: Any, actor: Any, *, client: Any = None) -> dict[str, Any] | None:
    """Daily catalogue-pass hook. Nothing with the switch off; once per UTC day by its receipt; never
    raises (except cancellation), so the rest of the daily pass always carries on."""
    if not fill_enabled():
        return None
    from .db import user_connection
    from .database_capacity import operator_bulk_hold_requested

    try:
        if operator_bulk_hold_requested():
            log.warning("ENGLISH_DISPLAY_SKIPPED reason=OPERATOR_BULK_HOLD")
            return {"reason": "OPERATOR_BULK_HOLD", "written": 0}
        async with user_connection(pool, actor, str(uuid4())) as connection:
            previous = await connection.fetchrow(PREVIOUS_SQL, JOB)
        started = previous["started_at"] if previous else None
        if previous and previous["status"] in {"COMPLETE", "INCOMPLETE"} and hasattr(started, "timestamp") \
                and time.time() - started.timestamp() < 20 * 3600:
            return {"reason": "ALREADY_RUN_TODAY", "written": 0}
        report = await asyncio.wait_for(run(pool, actor, apply=True, client=client or _configured_client()),
                                        timeout=DAILY_TIMEOUT_SECONDS)
        log.warning("ENGLISH_DISPLAY %s", json.dumps(
            {k: report.get(k) for k in ("status", "reason", "written", "sets_written", "requests")}, sort_keys=True))
        return report
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        reason = "TIMEOUT" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__
        log.error("ENGLISH_DISPLAY_FAILED reason=%s", reason)
        try:
            async with user_connection(pool, actor, str(uuid4())) as connection:
                await connection.fetchval(RECEIPT_SQL, JOB, "FAILED", json.dumps({"reason": reason, "rule": RULE}))
        except asyncio.CancelledError:
            raise
        except Exception as receipt_exc:
            log.error("ENGLISH_DISPLAY_RECEIPT_FAILED %s", type(receipt_exc).__name__)
        return {"reason": reason, "written": 0}


# --- showing it ------------------------------------------------------------------------------------

LOOKUP_SQL = """
select k.provider,k.system_code,k.language,k.provider_id,r.name as stored_name,r.rarity as stored_rarity,
       s.name as stored_set_name,d.name_en,d.source_name,d.rarity_en,d.source_rarity,
       sd.name_en as set_name_en,sd.source_name as set_source_name
from unnest($1::text[],$2::text[],$3::text[],$4::text[]) as k(provider,system_code,language,provider_id)
join tcg.reference_cards r
  on (r.provider,r.system_code,r.language,r.provider_id)=(k.provider,k.system_code,k.language,k.provider_id)
join tcg.reference_sets s on (s.provider,s.system_code,s.language,s.set_id)=(r.provider,r.system_code,r.language,r.set_id)
left join tcg.reference_display_text d
  on (d.provider,d.system_code,d.language,d.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
left join tcg.reference_set_display_text sd
  on (sd.provider,sd.system_code,sd.language,sd.set_id)=(r.provider,r.system_code,r.language,r.set_id)
where d.provider_id is not null or sd.set_id is not null"""
# A catalogue card reads through its one verified library printing (the rule of listing_names).
CATALOGUE_LOOKUP_SQL = """
select m.catalogue_id::text as catalogue_id,r.name as stored_name,r.rarity as stored_rarity,
       s.name as stored_set_name,d.name_en,d.source_name,d.rarity_en,d.source_rarity,
       sd.name_en as set_name_en,sd.source_name as set_source_name
from tcg.provider_catalogue_mappings m
join tcg.reference_cards r on (r.provider,r.system_code,r.language,r.provider_id)
   = (m.source_provider,m.system_code,m.provider_language,m.provider_id)
join tcg.reference_sets s on (s.provider,s.system_code,s.language,s.set_id)=(r.provider,r.system_code,r.language,r.set_id)
left join tcg.reference_display_text d
  on (d.provider,d.system_code,d.language,d.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
left join tcg.reference_set_display_text sd
  on (sd.provider,sd.system_code,sd.language,sd.set_id)=(r.provider,r.system_code,r.language,r.set_id)
where m.catalogue_id=any($1::uuid[]) and m.provider_entity_type='CARD_PRINTING' and m.match_status='VERIFIED'
  and m.provider_variant_key='' and r.language<>'English'
  and (d.provider_id is not null or sd.set_id is not null)
  and (select count(*) from tcg.provider_catalogue_mappings m2
        where m2.catalogue_id=m.catalogue_id and m2.provider_entity_type='CARD_PRINTING'
          and m2.match_status='VERIFIED' and m2.provider_variant_key='')=1"""
SET_LOOKUP_SQL = """
select d.provider,d.system_code,d.language,d.set_id,d.name_en,d.source_name
from unnest($1::text[],$2::text[],$3::text[],$4::text[]) as k(provider,system_code,language,set_id)
join tcg.reference_set_display_text d using(provider,system_code,language,set_id)
where d.name_en is not null"""

_missing_until = 0.0
MISSING_RECHECK_SECONDS = 300


async def _read(connection: Any, sql: str, *params: Any) -> list[Any] | None:
    """Rows, or None when the tables are absent or the read fails. The read runs in its own
    savepoint, so a failure never spoils the caller's transaction."""
    global _missing_until
    if time.monotonic() < _missing_until:
        return None
    try:
        async with connection.transaction():
            return list(await connection.fetch(sql, *params))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _missing_until = time.monotonic() + MISSING_RECHECK_SECONDS
        log.warning("ENGLISH_DISPLAY_READ_SKIPPED %s", type(exc).__name__)
        return None


def shown(item: Mapping[str, Any], found: Mapping[str, Any]) -> dict[str, Any]:
    """The item with English text where an exact stored value still fits the text it replaces.

    Only ``name``, ``set_name`` and ``rarity`` can change, and each only when the item's current text
    is the very text the English value was read from. Key, ids, language, number, picture and price
    fields are returned untouched.
    """
    out = dict(item)
    name, set_name, rarity = (item.get("name"), item.get("set_name"), item.get("rarity"))
    if found.get("name_en") and name is not None and name == found.get("source_name") \
            and found.get("stored_name", name) == name:
        out.update(name=found["name_en"], original_name=name)
    if found.get("set_name_en") and set_name is not None and set_name == found.get("set_source_name") \
            and found.get("stored_set_name", set_name) == set_name:
        out.update(set_name=found["set_name_en"], original_set_name=set_name)
    if found.get("rarity_en") and rarity is not None and rarity == found.get("source_rarity") \
            and found.get("stored_rarity", rarity) == rarity:
        out.update(rarity=found["rarity_en"], original_rarity=rarity)
    if out.keys() != dict(item).keys():
        out["display_text_rule"] = RULE
    return out


def _reference_key(item: Mapping[str, Any]) -> tuple[str, str, str, str] | None:
    values = tuple(item.get(field) for field in ("provider", "system_code", "language", "provider_id"))
    if not all(isinstance(value, str) and value for value in values) or values[2] == "English":
        return None
    return values  # type: ignore[return-value]


async def overlay(connection: Any, items: Iterable[Any]) -> list[Any]:
    """Library printings and catalogue cards as the screens show them. Switch off, tables missing,
    read failed or nothing stored: the very same items come back."""
    items = list(items)
    if not display_enabled() or not items:
        return items
    rows = [dict(item) for item in items]
    wanted = [row for row in rows if any(native_script(row.get(f)) for f in ("name", "set_name", "rarity"))]
    if not wanted:
        return items
    # A row that names its library printing reads by that printing; only a plain catalogue row
    # (collection, seller portal) reads through its one verified link.
    reference = {key for key in (_reference_key(row) for row in wanted) if key}
    catalogue = {str(row["catalogue_id"]) for row in wanted if row.get("catalogue_id") and not _reference_key(row)}
    by_reference: dict[tuple, Mapping[str, Any]] = {}
    by_catalogue: dict[str, Mapping[str, Any]] = {}
    if reference:
        keys = sorted(reference)
        found = await _read(connection, LOOKUP_SQL, *[[key[i] for key in keys] for i in range(4)])
        if found is None:
            return items
        by_reference = {(r["provider"], r["system_code"], r["language"], r["provider_id"]): dict(r) for r in found}
    if catalogue:
        found = await _read(connection, CATALOGUE_LOOKUP_SQL, sorted(catalogue))
        if found is None:
            return items
        by_catalogue = {str(r["catalogue_id"]): dict(r) for r in found}
    out = []
    for item, row in zip(items, rows):
        key = _reference_key(row)
        found = by_reference.get(key) if key else by_catalogue.get(str(row.get("catalogue_id") or ""))
        out.append(shown(row, found) if found else item)
    return out


async def overlay_sets(connection: Any, items: Iterable[Any], *, field: str = "name") -> list[Any]:
    """Set rows ({provider, system_code, language, set_id, <field>}) with their English name."""
    items = list(items)
    if not display_enabled() or not items:
        return items
    rows = [dict(item) for item in items]
    keys = sorted({(r.get("provider"), r.get("system_code"), r.get("language"), r.get("set_id")) for r in rows
                   if native_script(r.get(field)) and all(isinstance(r.get(f), str) and r.get(f)
                                                           for f in ("provider", "system_code", "language", "set_id"))})
    if not keys:
        return items
    found = await _read(connection, SET_LOOKUP_SQL, *[[key[i] for key in keys] for i in range(4)])
    if not found:
        return items
    names = {(r["provider"], r["system_code"], r["language"], r["set_id"]): dict(r) for r in found}
    out = []
    for item, row in zip(items, rows):
        hit = names.get((row.get("provider"), row.get("system_code"), row.get("language"), row.get("set_id")))
        if hit and row.get(field) == hit["source_name"]:
            out.append({**row, field: hit["name_en"], f"original_{field}": row[field], "display_text_rule": RULE})
        else:
            out.append(item)
    return out
