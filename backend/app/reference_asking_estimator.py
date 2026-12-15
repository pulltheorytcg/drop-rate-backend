"""Pure, conservative estimates from explicitly comparable current UK listings.

No network/database calls. Inputs are canonical catalogue references and eBay
Browse item summaries. Results are asking-price estimates, never sold values.
The caller supplies the actual acquisition timestamp; timestamps are not renewed
when an existing report is evaluated again.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from statistics import median
from typing import Any

from .pokemon_japanese_names import english_pokemon_name


SOURCE = "EBAY_OFFICIAL_BROWSE"
METHOD_VERSION = "EBAY_UK_RAW_ASK_V1"
TTL = timedelta(days=3)
DISPERSION_FLOOR_MINOR = 300
FINISH_LABELS = ("Normal", "Holo", "Reverse Holo", "Foil", "Parallel", "Alt Art", "Manga")
_FINISH_LABEL = dict(zip(("normal", "holo", "reverse", "foil", "parallel", "alt art", "manga"), FINISH_LABELS))
_GAMES = {
    "POKEMON_TCG": ("pokemon",),
    "ONE_PIECE_CARD_GAME": ("one piece",),
    "DRAGON_BALL_SUPER_FUSION_WORLD": ("fusion world",),
    "DRAGON_BALL_SUPER_MASTERS": ("dragon ball super masters", "dbs masters"),
    "NARUTO_BANDAI_LEGACY": ("naruto bandai", "naruto ccg"),
    "NARUTO_KAYOU": ("naruto kayou",),
}
_LANGUAGES = {
    "english": ("english", "eng", "en"),
    "japanese": ("japanese", "jpn", "jp"),
    "chinese": ("chinese", "simplified chinese", "traditional chinese", "cn"),
    "korean": ("korean", "kr"),
    "french": ("french", "francais", "fr"),
    "german": ("german", "deutsch", "de"),
    "italian": ("italian", "italiano", "it"),
    "spanish": ("spanish", "espanol", "es"),
    "portuguese": ("portuguese", "pt"),
}
_FINISHES = {
    "normal": "normal", "regular": "normal", "non holo": "normal",
    "non holofoil": "normal", "non foil": "normal", "nonholo": "normal",
    "nonholofoil": "normal",
    "holo": "holo", "holofoil": "holo", "holographic": "holo",
    "reverse": "reverse", "reverse holo": "reverse", "reverse holofoil": "reverse",
    "reverse foil": "reverse", "foil": "foil", "parallel": "parallel",
    "alt art": "alt art", "alternate art": "alt art", "manga": "manga",
}
_SPECIAL_MARKERS = {
    "alt art": ("alt art", "alternate art", "alternative art", "aa"),
    "parallel": ("parallel",), "manga": ("manga",),
    "first edition": ("first edition", "1st edition"),
    "shadowless": ("shadowless",), "stamped": ("stamped", "stamp"),
    "reprint": ("reprint",), "promo": ("promo", "promotion"),
    "full art": ("full art",), "special art": ("special art",),
    "master ball": ("master ball", "masterball"),
    "poke ball": ("poke ball", "pokeball"),
    "ex": ("ex",), "gx": ("gx",), "v": ("v",), "vmax": ("vmax",),
    "vstar": ("vstar",), "radiant": ("radiant",), "shining": ("shining",),
    "mega": ("mega",), "shiny": ("shiny",), "tera": ("tera",),
    # Event and tournament printings share the base card's number.
    "event": ("regionals", "regional", "championship", "championships", "winner", "judge",
              "pre release", "prerelease", "staff", "tournament"),
}
# Artwork descriptions sellers add to a numbered card. They do not name a
# separate printing of the same collector number, so they need not agree.
# Every other marker (ex, VMAX, first edition, shadowless, stamped, reprint,
# promo, the ball patterns, alt art, parallel, manga) still matches exactly.
_DESCRIPTIVE_MARKERS = frozenset({"full art", "special art"})
_GRADE_RE = re.compile(r"\b(?:psa|bgs|cgc|sgc|beckett|ars|ksa|mnt|ags|hga|gma|pgx|pca)(?:\s*\d+(?:\.\d+)?)?\b|\b(?:graded|slab(?:bed)?|grading)\b|\b(?:tag|ace|grade|gem\s+mint|pristine)\s*(?:\d+(?:\.\d+)?|grading)\b", re.I)
_MULTI_RE = re.compile(r"\b(?:bundle|bundles|lot|lots|playset|pair|replica|proxy|proxies|custom|fake|reproduction|digital|oversized|jumbo|pick|choose|mystery)\b|\b(?:x\s*(?:[2-9]|[1-9]\d+)|(?:[2-9]|[1-9]\d+)\s*x|(?:[2-9]|[1-9]\d+|two|three|four|five|six|seven|eight|nine|ten)\s+(?:cards?|copies)|set\s+of\s+(?:[2-9]|[1-9]\d+|two|three|four))\b", re.I)
_CARD_CODES = re.compile(r"(?<![A-Z0-9])(?:OP|ST|EB|PRB|FB|FS|BT|EX|TB|SD|DB|P|E|SB)\d{0,3}\s*-\s*\d{1,4}(?![A-Z0-9])", re.I)
_SET_CODES = re.compile(r"\b(?:OP|ST|EB|PRB|FB|FS|BT|EX|TB|SD|DB|SB)\d{1,3}\b", re.I)
_FRACTIONS = re.compile(r"(?<![A-Z0-9])(?:[A-Z]{0,3}\d{1,4})\s*/\s*(?:[A-Z]{0,3}\d{1,4})(?![A-Z0-9])", re.I)
_GRADE_ASPECTS = ("professional grader", "grading company", "grader", "grade",
                  "certification number", "graded")
# How sellers fill a grading specific on a raw card.
_NOT_GRADED_VALUES = (None, "", "no", "none", "n a", "na", "ungraded", "not graded", "non graded",
                      "not professionally graded", "not specified", "does not apply", "raw")
_GRADER_NAMES = re.compile(
    r"\b(?:psa|bgs|cgc|sgc|beckett|ace|tag|ars|ksa|mnt|ags|hga|gma|pgx|pca|"
    r"professional sports authenticator|certified guaranty)\b")
# Item specifics a seller uses to describe the printing. Other specifics
# (year, material, character, stage) must not invent treatments or bundles.
# Pokémon rarities printed only as holofoil.
_HOLO_ONLY_RARITIES = ("illustration rare", "special illustration rare", "ultra rare", "double rare",
                       "hyper rare", "secret rare", "shiny rare", "shiny ultra rare", "mega hyper rare")
_TREATMENT_ASPECTS = ("features", "finish", "rarity", "card type", "speciality", "special attributes")


def _states_graded(value: str | None) -> bool:
    """A grading specific means a slab only when it names one.

    Live UK listings fill these fields with "Not Applicable", "Raw Card" or
    "Unknown" on raw cards. A grader's name, a grade number, a certificate
    number or a plain "yes" still means a slab.
    """
    if value in _NOT_GRADED_VALUES:
        return False
    value = re.sub(r"\b(?:not(?:\s+professionally)?|non|un)\s*graded\b", "", value)
    return bool(_GRADER_NAMES.search(value) or re.search(r"\d", value)
                or value.strip() in {"yes", "y", "graded", "slab", "slabbed"})
# The printed number of these games starts with its release code, so the
# complete number in a title proves the release without the marketing name.
_RELEASE_CODED_NUMBER = re.compile(r"(?:OP|ST|EB|PRB|FB|FS|BT|EX|TB|SD|DB|SB)\d{1,3}-\d{1,4}", re.I)
# Japanese Pokemon release codes (sv2a, s12a, sm12a). A UK title carrying one
# is a Japanese card even when the seller never writes the language.
_JAPANESE_RELEASE_CODE = re.compile(r"\b(?:sv|sm|s)\d{1,2}[a-z]{1,2}\b")

# Reviewed aliases for the importer labels of these exact English Masters
# releases. Bandai's category pages identify each release by its shorter name:
# https://www.dbs-cardgame.com/us-en/cardlist/?search=true&category=<set_id>
# These are alternatives for explicit set evidence, never a collector-prefix
# inference or a rule that strips marketing words from arbitrary set names.
_MASTERS_SET_ALIASES = {
    # 7 Dec 2026: the twenty earlier boosters and UB05, each checked on its Bandai category page
    # (page title "Booster Pack -<NAME>-[DBS-Bnn]").
    ("428001", "Series 1 Booster -GALACTIC BATTLE-"): "Galactic Battle",
    ("428002", "Series 2 Booster -UNION FORCE-"): "Union Force",
    ("428003", "Series 3 Booster -CROSS WORLDS-"): "Cross Worlds",
    ("428004", "Series 4 Booster -COLOSSAL WARFARE-"): "Colossal Warfare",
    ("428005", "Series 5 Booster -MIRACULOUS REVIVAL-"): "Miraculous Revival",
    ("428006", "Series 6 Booster -DESTROYER KINGS-"): "Destroyer Kings",
    ("428007", "Series 7 Booster -ASSAULT OF THE SAIYANS-"): "Assault of the Saiyans",
    ("428008", "Series 8 Booster -MALICIOUS MACHINATIONS-"): "Malicious Machinations",
    ("428009", "Series 9 Booster -UNIVERSAL ONSLAUGHT-"): "Universal Onslaught",
    ("428010", "UW01 Booster -Rise of the Unison Warrior-"): "Rise of the Unison Warrior",
    ("428011", "UW02 Booster -Vermilion Bloodline-"): "Vermilion Bloodline",
    ("428012", "UW03 Booster -VICIOUS REJUVENATION-"): "Vicious Rejuvenation",
    ("428013", "UW04 Booster -Supreme Rivalry-"): "Supreme Rivalry",
    ("428014", "UW05 Booster -Cross Spirits-"): "Cross Spirits",
    ("428015", "UW06 Booster -Saiyan Showdown-"): "Saiyan Showdown",
    ("428016", "UW07 Booster -Realm of the Gods-"): "Realm of the Gods",
    ("428017", "UW08 Booster -ULTIMATE SQUAD-"): "Ultimate Squad",
    ("428018", "Z01 Booster -DAWN OF THE Z-LEGENDS-"): "Dawn of the Z-Legends",
    ("428019", "Z02 Booster -FIGHTER’S AMBITION-"): "Fighter's Ambition",
    ("428020", "Z03 Booster -POWER ABSORBED-"): "Power Absorbed",
    ("428021", "Z04 Booster -WILD RESURGENCE-"): "Wild Resurgence",
    ("428022", "Z05 Booster -CRITICAL BLOW-"): "Critical Blow",
    ("428023", "Z06 Booster -PERFECT COMBINATION-"): "Perfect Combination",
    ("428024", "Z07 Booster -BEYOND GENERATIONS-"): "Beyond Generations",
    ("428025", "Z08 Booster -LEGEND OF THE DRAGON BALLS-"): "Legend of the Dragon Balls",
    ("428026", "Z09 Booster -ULTIMATE ADVENT-"): "Ultimate Advent",
    ("428027", "Z10 Booster -HISTORY OF Z-"): "History of Z",
    ("428028", "UB01 Booster -PRISMATIC CLASH-"): "Prismatic Clash",
    ("428029", "UB02 Booster -FEARSOME RIVALS-"): "Fearsome Rivals",
    ("428030", "UB03 Booster -THREE GLORIOUS FIGHTERS-"): "Three Glorious Fighters",
    ("428031", "UB04 Booster -IMPACT BEYOND DIMENSIONS-"): "Impact Beyond Dimensions",
    ("428032", "UB05 Booster -CHROMATIC ASCENSION-"): "Chromatic Ascension",
}


# One Piece base cards (lead, 7 Dec 2026), SHADOW ONLY until the founders have read the results.
# A base printing (OP16-064, no _p/_r suffix) shares its number with its parallels, so it is refused
# as UNRESOLVED_PARALLEL_IDENTITY and never searched. While this flag is set (only by the shadow
# pass, which never stores a price), such a base card is searched, and a listing counts as the base
# card only if its title names no parallel or special printing, no Asia/Asian print, and nothing the
# normal matcher already refuses (another card number or set code, another language, another finish).
ONE_PIECE_BASE_RULE: contextvars.ContextVar[bool] = contextvars.ContextVar("one_piece_base_rule", default=False)
_ONE_PIECE_BASE_ID = re.compile(r"(?:OP|ST|EB|PRB)\d{1,3}-\d{1,4}", re.I)
_BASE_EXCLUDED_WORDS = re.compile(
    r"\b(?:alt(?:ernate|ernative)?\s*-?\s*art|aa|parallel|manga|sp|special|treasure|wanted|gold(?:en)?|"
    r"signed|signature|autograph(?:ed)?|serial|numbered|pre\s*-?\s*release|promo(?:tion)?|reprint|"
    r"box\s*topper|championship|winner|judge|regionals?|tournament|anniversary|stamp(?:ed)?|textured|"
    r"full\s*art|super\s*rare\s*parallel|red\s*super|sec\s*parallel|premium|best\s*selection|"
    r"event\s*pack|participation|celebration)\b", re.I)
_ASIAN_PRINT = re.compile(r"\b(?:asia|asian|thai|thailand|indonesian?|taiwan(?:ese)?|hong\s*kong)\b", re.I)


# Naruto (14 Dec 2026, the NO_CARDMARKET asking feed). The community checklist records every
# Naruto card with language "Unknown" (language_unverified) and no finish. Only these two lines
# accept an "Unknown" reference; every other game still needs a named language. Such a reference
# accepts a listing that names no language, or names only the language the line was printed in
# (Kayou: Chinese; the Bandai CCG: English). A Japanese release code still rejects.
NARUTO_SYSTEMS = frozenset({"NARUTO_KAYOU", "NARUTO_BANDAI_LEGACY"})
UNKNOWN_LANGUAGE = "unknown"
_UNKNOWN_LANGUAGE_ACCEPTS = {"NARUTO_KAYOU": frozenset({"chinese"}),
                             "NARUTO_BANDAI_LEGACY": frozenset({"english"})}
# UK sellers title the Bandai game "Naruto CCG" far more often than "Naruto Bandai". A Kayou
# listing that also says "CCG" is still Kayou: "kayou" in the text wins (see _other_game_named).
_NARUTO_BANDAI_CCG = "naruto ccg"
# Kayou boxes are sold by tier and wave ("T3W1", "Tier 3 Wave 1"); the checklist's set label
# ("Kayou T3 W1") is rarely written. The box code and the tier/wave words are set alternatives.
_KAYOU_TIER_WAVE = re.compile(r"^T(\d{1,2})$|^W(\d{1,2})$", re.I)


# Kayou prints its line prefix "NR-" in front of the number ("NR-UR-020", "NR-XP-A004"); the
# community checklist leaves it off for most releases ("UR-020", "XP-A004"). Live 14-15 Dec 2026:
# the UK listing "Kayou Naruto - Might Guy - NR-UR-020" (Card Number "NR-UR-020") was refused as
# CARD_NUMBER_MISMATCH for the checklist's UR-020 Might Guy. No Kayou checklist number equals "NR-"
# plus another checklist number (checked 15 Dec), so the prefix names no other card. Only the plain
# "NR" group is tolerated: release prefixes such as NRB08-, NRZ07- or NRCC- are other releases.
_KAYOU_LINE_PREFIX = "nr"


def _kayou_number_aspect(aspect: str, expected: str, game: object) -> str:
    """A Kayou number specific with the printed "NR-" line prefix removed, when that is the only difference."""
    if game != "NARUTO_KAYOU" or not aspect:
        return aspect
    parts, wanted = _number_parts(aspect), _number_parts(expected)
    if wanted and wanted[0] != _KAYOU_LINE_PREFIX and parts == (_KAYOU_LINE_PREFIX, *wanted):
        return " ".join(wanted)
    return aspect


def unknown_language_allowed(system_code: object) -> bool:
    """Only the two Naruto lines may be priced with an "Unknown" reference language."""
    return system_code in NARUTO_SYSTEMS


def _naruto_set_alternatives(reference: Mapping[str, Any], evidence: Mapping[str, Any]) -> tuple[tuple[str, ...], ...]:
    if reference.get("system_code") != "NARUTO_KAYOU":
        return ()
    tier, wave = evidence.get("tier"), evidence.get("wave")
    options: list[tuple[str, ...]] = []
    box = evidence.get("box_code")
    if isinstance(box, str) and re.fullmatch(r"[A-Za-z0-9]{3,16}", box.strip()):
        options.append((box.strip(),))
    if isinstance(tier, str) and isinstance(wave, str):
        t, w = _KAYOU_TIER_WAVE.match(tier.strip()), _KAYOU_TIER_WAVE.match(wave.strip())
        if t and t.group(1) and w and w.group(2):
            options.append((f"tier {int(t.group(1))}", f"wave {int(w.group(2))}"))
            options.append((f"t{int(t.group(1))}", f"w{int(w.group(2))}"))
    return tuple(options)


def _line_unique_number(reference: Mapping[str, Any]) -> bool:
    """The card's number names one card in its whole Naruto line (counted by the caller's SQL)."""
    count = reference.get("line_number_count")
    return (reference.get("system_code") in NARUTO_SYSTEMS and type(count) is int and count == 1)


def base_rule_rejection(title: str, aspects: Mapping[str, str]) -> str | None:
    """Why a listing is not the plain base card, or None."""
    if _BASE_EXCLUDED_WORDS.search(title) or _BASE_EXCLUDED_WORDS.search(aspects.get("features", "")):
        return "BASE_RULE_PARALLEL_OR_SPECIAL_WORDS"
    if _ASIAN_PRINT.search(title) or _ASIAN_PRINT.search(aspects.get("language", "")):
        return "BASE_RULE_ASIAN_PRINT"
    return None


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    value = unicodedata.normalize("NFKD", value.casefold())
    value = "".join(c for c in value if not unicodedata.combining(c))
    return " ".join("".join(c if c.isalnum() else " " for c in value).split())


def _phrase(text: str, term: object) -> bool:
    needle = _text(term)
    return bool(needle and f" {needle} " in f" {text} ")


def _explicitly_denies(text: str, terms: Sequence[str]) -> bool:
    # A title such as "not English" is contradictory evidence, even if another
    # field positively names English. "Non-holo" retains its valid finish
    # meaning and is handled by _listing_finish rather than this helper.
    prefix = r"\b(?:not|no|isn t|isnt|without)\s+(?:(?:quite|really|in|a|an|the)\s+)*"
    return any(re.search(prefix + re.escape(_text(term)) + r"\b", text) for term in terms if _text(term))


def _game_words(text: str, alias: str) -> bool:
    return set(_text(alias).split()).issubset(text.split())


def _terms(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and _text(v) for v in value):
        return ()
    return tuple(value)


def _aspects(row: Mapping[str, Any]) -> dict[str, str]:
    parts: dict[str, list[str]] = {}

    def add(name: str, value: object) -> None:
        normalized = _text(value)
        if normalized and normalized not in parts.setdefault(name, []):
            parts[name].append(normalized)

    for key in ("localizedAspects", "localizedItemAspects"):
        values = row.get(key)
        if isinstance(values, list):
            for value in values:
                if isinstance(value, Mapping) and isinstance(value.get("value"), str):
                    name = _text(value.get("name"))
                    add(name, value["value"])
    # Browse getItem exposes trading-card condition separately from aspects.
    # A raw conditionId=4000 means Ungraded, not Near Mint. Retain every explicit
    # descriptor, including conflicting grades/condition, for the same matcher.
    descriptors = row.get("conditionDescriptors")
    if isinstance(descriptors, list):
        for descriptor in descriptors:
            if not isinstance(descriptor, Mapping):
                continue
            name = _text(descriptor.get("name"))
            values = descriptor.get("values")
            if not name or not isinstance(values, list):
                continue
            for value in values:
                if not isinstance(value, Mapping):
                    continue
                add(name, value.get("content"))
                extra = value.get("additionalInfo")
                if isinstance(extra, list):
                    for part in extra:
                        add(name, part)
    # The same field may occur in multiple Browse containers. Repeated values
    # are corroboration, not a new compound value; retain distinct conflicts.
    return {name: " ".join(values) for name, values in parts.items()}


def _matches_game(text: str, reference: Mapping[str, Any], spec: Mapping[str, Any]) -> bool:
    aliases = _GAMES[spec["game"]]
    # Bandai renamed the original game to Masters in March 2024. The old full
    # name remains valid explicit game evidence for its known collector-number
    # families. This proves the game only; set/printing checks still follow.
    # https://www.dbs-cardgame.com/europe-en/about/
    if (spec["game"] == "DRAGON_BALL_SUPER_MASTERS"
            and re.fullmatch(r"(?:BT|TB|EX|SD)\d{1,3}-\d{1,4}", reference["card_number"], re.I)):
        aliases = (*aliases, "dragon ball super card game")
        # 7 Dec 2026: UK sellers write "Dragon Ball Super" or "DBS" with the BT-coded number
        # ("... BT32-143 ... Dragon Ball Super Chromatic Ascension"). With that exact number in the
        # text it is Masters: Fusion World numbers are FB/FS/FP, and "fusion world" named anywhere
        # still rejects in _matches.
        if _title_number(text, reference["card_number"]):
            aliases = (*aliases, "dragon ball super", "dbs")
    return (any(_game_words(text, alias) for alias in aliases)
            and not _explicitly_denies(text, aliases))


def _other_game_named(text: str, game: str) -> bool:
    """Another game's words are in the listing text.

    A Kayou listing that also says "CCG" ("Naruto Kayou CCG") names Kayou, not the Bandai game.
    A listing that names Kayou is not the Bandai game either when it adds "Bandai" as a search
    word: live 14-15 Dec 2026, UK Kayou XP listings read "... Naruto Shippuden Kayou XP Card Bandai
    Mythos CCG TCG". The card is still bound by its own Kayou number (rarity code and digits, a
    format the Bandai game never printed) and its name.
    """
    words = text.split()
    for other, aliases in _GAMES.items():
        if other == game:
            continue
        if game == "NARUTO_KAYOU" and other == "NARUTO_BANDAI_LEGACY":
            if "kayou" in words:
                continue
            if "bandai" not in words:
                aliases = tuple(alias for alias in aliases if alias != _NARUTO_BANDAI_CCG)
        if any(_game_words(text, alias) for alias in aliases):
            return True
    return False


def _variant_markers(text: str) -> set[str]:
    return {marker for marker, aliases in _SPECIAL_MARKERS.items() if any(_phrase(text, alias) for alias in aliases)}


def _bracket_release_codes(set_name: object) -> set[str]:
    """Printed release codes in a set label's brackets: [OP-01], [OP15-EB04].

    Japanese labels use full-width brackets: ブースターパック 王族の血統【OP-10】.
    """
    codes: set[str] = set()
    for bracket in re.findall(r"[\[【]([^\]】]{1,40})[\]】]", set_name if isinstance(set_name, str) else ""):
        for prefix, number in re.findall(r"(OP|ST|EB|PRB|FB|FS|BT|SD|EX|TB)\s*-?\s*(\d{1,3})", bracket, re.I):
            codes.add(prefix.upper() + number)
    return codes


# A Japanese One Piece or Fusion World card carries the same collector number
# as its English printing. UK sellers title Japanese cards in English
# ("Sabo OP10-049 Japanese"), so the English printing's name and release title
# are how such a listing names the card. Japanese Pokemon numbers differ from
# English, so its English name comes from PokeAPI species names
# (pokemon_japanese_names) and its release from the set code printed on the
# card (SV3, S12a, SM7b), which UK sellers write in titles and Set specifics.
_TWIN_GAMES = frozenset({"ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_FUSION_WORLD"})
_JAPANESE_POKEMON_SET_CODE = re.compile(r"(?:SV|SM|XY|BW|S)\d{1,2}[A-Za-z]{0,2}")
_TWIN_LABEL = re.compile(
    r"(?:(?:BOOSTER PACK|EXTRA BOOSTER|PREMIUM BOOSTER|STARTER DECK(?: EX)?)\s*-\s*)?"
    r"(?P<title>.+?)\s*[\[【][^\]】]{2,40}[\]】]", re.I)


def english_twin(reference: Mapping[str, Any]) -> tuple[str | None, tuple[str, ...]]:
    """English name and English release titles for a Japanese card, or (None, ()).

    ``english_twins`` lists the English records with the same collector
    number. The name is used only when all of them agree on one name; a
    release title only when its printed code is the card number's own prefix
    (OP05-119 -> the [OP-05] release, not its reprints in other products).
    Japanese Pokemon: the translated species name (None for trainers, items,
    energy and anything not fully known) and its printed modern set code.
    """
    if reference.get("language") != "Japanese":
        return None, ()
    if reference.get("system_code") == "POKEMON_TCG":
        name = english_pokemon_name(reference.get("name"))
        if not name:
            return None, ()
        code = str(reference.get("set_id") or "").strip()
        return name, ((code,) if _JAPANESE_POKEMON_SET_CODE.fullmatch(code) else ())
    if reference.get("system_code") not in _TWIN_GAMES:
        return None, ()
    twins = reference.get("english_twins")
    if isinstance(twins, str):
        try:
            twins = json.loads(twins)
        except ValueError:
            return None, ()
    if not isinstance(twins, list):
        return None, ()
    rows = [twin for twin in twins if isinstance(twin, Mapping) and isinstance(twin.get("name"), str)]
    names = {_text(twin["name"]): twin["name"].strip() for twin in rows if _text(twin["name"])}
    if len(names) != 1:
        return None, ()
    name = next(iter(names.values()))
    printed = re.match(r"^((?:OP|ST|EB|PRB|FB|FS)\d{1,3})-", str(reference.get("card_number") or ""), re.I)
    titles: set[str] = set()
    # The English release title describes this card only when the Japanese
    # record is itself that release's printing. The same number in a promo or
    # limited-product set (プロモーションカード) is another printing.
    if printed and printed.group(1).upper() in _bracket_release_codes(reference.get("set_name")):
        for twin in rows:
            label_text = twin.get("set_name")
            if not isinstance(label_text, str) or printed.group(1).upper() not in _bracket_release_codes(label_text):
                continue
            label = _TWIN_LABEL.fullmatch(label_text.strip())
            short = label.group("title").strip(" -") if label else ""
            if 3 <= len(short) <= 90:
                titles.add(short)
    return name, tuple(sorted(titles))


def _names_in_title(title: str, names: Sequence[str]) -> bool:
    """Every word of at least one of the card's names is in the title, and none is denied."""
    words = title.split()
    return (any(all(token in words for token in _text(name).split()) for name in names if _text(name))
            and not _explicitly_denies(title, names))


# One Piece prints commons, uncommons and leaders without foil and rares and
# above in foil. The same rule already decides guide finishes for stock.
_ONE_PIECE_FINISH_BY_RARITY = {
    "c": "normal", "common": "normal", "uc": "normal", "uncommon": "normal",
    "l": "normal", "leader": "normal",
    "r": "foil", "rare": "foil", "sr": "foil", "superrare": "foil", "super rare": "foil",
    "sec": "foil", "secretrare": "foil", "secret rare": "foil",
}


def _reference_spec(reference: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    required = ("provider", "system_code", "language", "provider_id", "set_id", "name", "card_number")
    if any(not isinstance(reference.get(k), str) or not reference[k].strip() for k in required):
        return None, "MISSING_CANONICAL_IDENTITY"
    game = reference["system_code"]
    language = _text(reference["language"])
    if game not in _GAMES or (language not in _LANGUAGES
                              and not (language == UNKNOWN_LANGUAGE and unknown_language_allowed(game))):
        return None, "UNSUPPORTED_GAME_OR_LANGUAGE"
    evidence = reference.get("evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    finish_text = _text(reference.get("finish"))
    finish = _FINISHES.get(finish_text)
    if finish_text and finish is None:
        return None, "UNSUPPORTED_FINISH"
    proof = _terms(evidence.get("variant_title_terms"))
    group_count = reference.get("reference_group_count", 1)
    if isinstance(group_count, bool) or not isinstance(group_count, int) or group_count < 1:
        return None, "INVALID_VARIANT_GROUP"
    ambiguous = reference.get("ambiguous_variant") is True or group_count > 1
    provider_variant = _text(str(evidence.get("provider_variant") or "") + " " + reference["provider_id"])
    # Suffixed official Masters identities require their own printing proof,
    # not an alternate spelling of the base card. The strict number matcher
    # cannot bind these opaque identifiers to an ordinary printed base number.
    # Their exact printing must be established before spending a search.
    # e.g. BT21-102_PR: Championship 2024 Finals ZENKAI Pack on Bandai's list.
    unresolved_masters_special = (game == "DRAGON_BALL_SUPER_MASTERS"
        and re.search(r"_[A-Z][A-Z0-9]*$", reference["card_number"], re.I))
    base_rule = bool(ONE_PIECE_BASE_RULE.get() and game == "ONE_PIECE_CARD_GAME"
                     and _ONE_PIECE_BASE_ID.fullmatch(reference["provider_id"])
                     and not re.search(r"(?:^|\s)p\d+(?:$|\s)", provider_variant))
    if ((ambiguous or unresolved_masters_special or re.search(r"(?:^|\s)p\d+(?:$|\s)", provider_variant))
            and not proof and not base_rule):
        return None, "UNRESOLVED_PARALLEL_IDENTITY"
    set_name = reference.get("set_name") or evidence.get("set_name")
    set_terms = _terms(evidence.get("set_title_terms"))
    if not set_terms and isinstance(set_name, str) and _text(set_name):
        set_terms = (set_name,)
    # Printed set codes can prove set membership; provider-internal numeric IDs cannot.
    if not set_terms and "-" in reference["card_number"]:
        prefix = reference["card_number"].split("-", 1)[0]
        if _text(prefix) == _text(reference["set_id"]):
            set_terms = (prefix,)
    if not set_terms:
        return None, "MISSING_SET_IDENTITY"
    set_alternatives = (set_terms,)
    set_conflicts: tuple[str, ...] = ()
    set_alias_source = None
    # Verified formatting used by the One Piece catalogue: its official
    # release label carries the actual set title plus the bracketed printed
    # collector prefix, e.g. BOOSTER PACK -ROMANCE DAWN- [OP-01].
    # Only derive an alternative from the SAME canonical record when the
    # bracketed code exactly equals the prefix on the physical card. This
    # is set-name normalization, never a permissive set-prefix-only match.
    if (game == "ONE_PIECE_CARD_GAME"
            and reference["provider"] in {"Punk Records", "Bandai Official"}
            and "set_title_terms" not in evidence
            and isinstance(set_name, str)):
        # The bracket may list more than one printed code for a combined
        # release, e.g. [OP15-EB04] for OP15 and EB04 cards in one product.
        label = re.fullmatch(
            r"(?:(?:BOOSTER PACK|EXTRA BOOSTER|STARTER DECK)\s*-\s*)?(?P<title>.+?)\s*"
            r"\[(?P<code>[A-Z0-9 -]{3,24})\]",
            set_name, re.I,
        )
        printed = re.match(r"^((?:OP|ST|EB|PRB|FB|FS)\d{1,3})-", reference["card_number"], re.I)
        if label and printed:
            label_codes = _bracket_release_codes(label.group(0))
            if printed.group(1).upper() in label_codes:
                short = label.group("title").strip(" -")
                if 3 <= len(short) <= 90 and _text(short) != _text(set_name):
                    set_alternatives += ((short,),)
                    set_alias_source = "CANONICAL_PROVIDER_SET_LABEL"
    # Explicit curated terms take precedence, including a deliberately empty
    # field. Only the complete known canonical identity enables an alias.
    if ("set_title_terms" not in evidence
            and reference["provider"] == "Bandai Official"
            and game == "DRAGON_BALL_SUPER_MASTERS"
            and reference["language"] == "English"
            and isinstance(reference.get("set_name"), str)
            and reference["set_name"] == set_name):
        alias = _MASTERS_SET_ALIASES.get((reference["set_id"], set_name))
        if alias:
            set_alternatives += ((alias,),)
            set_conflicts = tuple(other for other in _MASTERS_SET_ALIASES.values() if other != alias)
            set_alias_source = "https://www.dbs-cardgame.com/us-en/cardlist/?search=true&category=" + reference["set_id"]
    if "set_title_terms" not in evidence:
        for option in _naruto_set_alternatives(reference, evidence):
            if option not in set_alternatives:
                set_alternatives += (option,)
    english_name, english_titles = english_twin(reference)
    names: tuple[str, ...] = (reference["name"],) + ((english_name,) if english_name else ())
    for english_title in english_titles:
        if (english_title,) not in set_alternatives:
            set_alternatives += ((english_title,),)
    canonical_text = _text(" ".join(str(reference.get(k) or "") for k in ("name", "finish", "rarity")))
    markers = _variant_markers(canonical_text + " " + _text(set_name))
    # "リザードンex" carries its mechanic glued to the Japanese name; the English
    # name ("Charizard ex") states it as a word, so the card is known to be an ex.
    if english_name:
        markers |= _variant_markers(_text(english_name))
    markers |= _variant_markers(_text(" ".join(proof)))
    rarity = _text(reference.get("rarity"))
    implied_finish = None
    if finish is None and game == "POKEMON_TCG" and any(_phrase(rarity, term) for term in _HOLO_ONLY_RARITIES):
        implied_finish = "holo"
    elif (finish is None and game == "ONE_PIECE_CARD_GAME"
          and re.fullmatch(r"(?:OP|ST|EB|PRB)\d{1,3}-\d{1,4}", reference["provider_id"], re.I)):
        # Base printings only: parallels and reprints carry a suffix.
        implied_finish = _ONE_PIECE_FINISH_BY_RARITY.get(rarity)
    # Naruto has no recorded finish. A Kayou number carries its rarity (SS-AR-004, NRB08-SR-015),
    # so the number is the one printing and its own finish is used whatever a seller writes. A
    # Bandai CCG number may also exist as a foil, so a listing that states a finish is refused and
    # one that states none is taken as the plain card. Recorded as "Normal" on the evidence.
    unstated_finish = None
    if finish is None and game == "NARUTO_KAYOU":
        implied_finish = "normal"
    elif finish is None and game == "NARUTO_BANDAI_LEGACY":
        unstated_finish = "normal"
    return {"game": game, "language": language, "finish": finish, "implied_finish": implied_finish,
            "unstated_finish": unstated_finish, "line_unique_number": _line_unique_number(reference),
            "names": names, "set_terms": set_terms,
            "set_alternatives": set_alternatives, "set_conflicts": set_conflicts,
            "set_alias_source": set_alias_source, "variant_terms": proof, "markers": markers,
            "base_exclusion": base_rule and ambiguous and not proof}, None


def reference_asking_eligibility(reference: Mapping[str, Any]) -> str | None:
    """Return a stable rejection reason, or None if acquisition may be useful.

    ``evidence.variant_title_terms`` must be an independently verified exact
    print discriminator. The caller must provide ``reference_group_count`` or
    ``ambiguous_variant`` from the complete catalogue, not a filtered page.
    """
    return _reference_spec(reference)[1]


def _money(value: object, *, zero_allowed: bool = False) -> int | None:
    if not isinstance(value, Mapping) or value.get("currency") != "GBP":
        return None
    raw = value.get("value")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        amount = Decimal(str(raw))
        if not amount.is_finite() or amount < 0 or (amount == 0 and not zero_allowed):
            return None
        # GBP costs finer than a penny are ambiguous; never silently round inputs.
        pennies = amount * 100
        if pennies != pennies.to_integral_value() or pennies > 100_000_000:
            return None
        return int(pennies)
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None


def _shipping(row: Mapping[str, Any]) -> int | None:
    options = row.get("shippingOptions")
    if not isinstance(options, list) or not options:
        return None
    amounts = []
    for option in options:
        if not isinstance(option, Mapping):
            return None
        amount = _money(option.get("shippingCost"), zero_allowed=True)
        if amount is None:
            return None
        amounts.append(amount)
    return min(amounts)


# 7 Dec 2026: Masters rarities CR (e.g. "BT32 151 CR"), SGR and GDR are typed into the number box too.
_NUMBER_RARITY_SUFFIXES = frozenset({"c", "uc", "r", "sr", "sec", "l", "sp", "tr", "scr", "spr", "ur", "ar",
                                     "cr", "sgr", "gdr"})


def _number_parts(value: str) -> tuple[str, ...]:
    """Collector-number groups without separators or zero padding.

    Sellers type the same printed number as 10/25, 010/025 or OP16 064. The
    groups, in order, are the identity; padding and punctuation are not.
    """
    return tuple(re.sub(r"^0+(?=\d)", "", part) for part in _text(value).split())


def _number_pattern(expected: str) -> str:
    """The canonical number as printed, tolerant of padding and separators only.

    Modern cards print "234/091" where the checklist stores 234/91, and sellers
    type "OP05 119" for OP05-119. Each group must still be the same number in
    the same order: a fraction keeps its slash, digits keep their value.
    """
    groups = [group for group in re.split(r"[\s/-]+", expected.strip()) if group]
    separator = r"\s*/\s*" if "/" in expected else r"\s*-?\s*"
    body = separator.join("0*" + str(int(group)) if group.isdigit() else re.escape(group) for group in groups)
    return r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])"


def _title_number(title: str, expected: str) -> bool:
    """True when the title prints the complete canonical collector number."""
    return bool(re.search(_number_pattern(expected), title, re.I))


def _number_matches(title: str, aspect: str, expected: str) -> bool:
    compact = lambda v: re.sub(r"\s+", "", v).casefold()
    canonical = compact(expected)
    wanted_parts = _number_parts(expected)
    seen = {compact(m.group()) for pattern in (_CARD_CODES, _FRACTIONS) for m in pattern.finditer(title)}
    # A number in the title that is not the card's number rejects the listing.
    # Leading zeros are not a different number ("234/091" is 234/91).
    if any(_number_parts(number) != wanted_parts
           and not ("/" not in canonical and _number_parts(number.split("/", 1)[0]) == wanted_parts)
           for number in seen):
        return False
    # The same printed number, typed with different padding or punctuation
    # ("010/025" for 10/25, "OP16 064" for OP16-064), is agreement. A specific
    # naming a different number still rejects the listing below.
    if aspect and _number_parts(aspect) == _number_parts(expected):
        return True
    # Sellers add the rarity to the number box: "OP07 091 R", "BT30 111 SR".
    parts, wanted = _number_parts(aspect), _number_parts(expected)
    if (aspect and len(parts) > len(wanted) and parts[:len(wanted)] == wanted
            and all(part in _NUMBER_RARITY_SUFFIXES for part in parts[len(wanted):])):
        return True
    # Sellers often type only the part before the slash ("014" for 014/94).
    # That agrees with the card once the title prints the complete number.
    if (aspect and "/" in expected and _title_number(title, expected)
            and _number_parts(aspect) == _number_parts(expected.split("/", 1)[0])):
        return True
    if aspect and _text(aspect) != _text(expected):
        # Some eBay item details contain only the numeric collector suffix
        # ("006") although their title prints the complete OP01-006.
        # Accept that redundant suffix ONLY when the title independently
        # proves the full exact canonical collector number. A different code
        # or number in the title remains an outright mismatch above.
        full = re.fullmatch(
            r"((?:OP|ST|EB|PRB|FB|FS)\d{1,3})-(\d{1,4})", expected, re.I
        )
        shortened = re.fullmatch(r"0*(\d{1,4})", aspect.strip())
        full_in_title = _title_number(title, expected)
        if not (full and shortened and full_in_title
                and int(shortened.group(1)) == int(full.group(2))):
            return False
    return bool(aspect or _title_number(title, expected))


def _condition_matches(text: str) -> bool:
    # Ordinary raw terminology is allowed, including 'ungraded'. Restrict the
    # price cohort to NM/Mint; mixing played/damaged cards corrupts the median.
    # Negative condition evidence overrides a positive title or provider label.
    # Input has already been normalized, including apostrophes and hyphens.
    if re.search(
        r"\b(?:not|no|non|isn t|isnt|below|under|less than|worse than|far from|short of)"
        r"\s+(?:(?:quite|really|truly|fully|in|a)\s+)*(?:near mint|nm|mint)\b",
        text,
    ):
        return False
    if any(_phrase(text, term) for term in ("played", "lightly played", "moderately played", "heavily played", "damaged", "poor", "good", "excellent", "fair", "lp", "mp", "hp", "dmg")):
        return False
    return any(_phrase(text, term) for term in ("near mint", "nm", "mint"))


def _listing_finish(row: Mapping[str, Any], spec: Mapping[str, Any]) -> str | None:
    aspects = _aspects(row)
    finish_text = " ".join((_text(row.get("title")), aspects.get("finish", "")))
    if _explicitly_denies(finish_text, tuple(_FINISHES)):
        return None
    normal = any(_phrase(finish_text, term) for term in ("normal", "regular", "non holo", "nonholo", "non holofoil", "nonholofoil", "non foil", "nonfoil"))
    reverse = _phrase(finish_text, "reverse")
    positive = re.sub(r"\bnon\s*(?:holofoil|holo|foil)\b", "", finish_text)
    holo = any(_phrase(positive, term) for term in ("holo", "holofoil", "holographic"))
    foil = _phrase(positive, "foil")
    if normal and (reverse or holo or foil):
        return None
    # A special canonical print still requires its explicit markers above.
    expected = spec["finish"]
    if expected in {"parallel", "alt art", "manga"}:
        return expected if expected in spec["markers"] else None
    if reverse:
        found = "reverse" if (holo or foil) else None
    elif normal:
        found = "normal"
    elif holo:
        found = "holo"
    elif foil:
        found = "foil"
    else:
        found = None
    implied = spec.get("implied_finish")
    if expected is None and implied is not None:
        # The card is printed in one finish only (an Illustration Rare is
        # always holo, a One Piece common never foil). Sellers often leave the
        # finish out or mislabel it, so the card's own finish is used. Other
        # printings of the same number (parallels, alt arts, promos) are
        # rejected by their own markers before this point.
        return implied
    if expected is None and spec.get("unstated_finish") is not None:
        return spec["unstated_finish"] if found is None else None
    return found if expected is None or found == expected else None


def graded_trigger(row: Mapping[str, Any]) -> str | None:
    """What makes a listing a slab, or None: the same rule _matches applies (7 Dec 2026).

    Returned as "text:<the matched words>", "condition_id:2750" or "specific:<name>=<value>", so
    run reports show which evidence marks raw-looking listings as graded.
    """
    title = _text(row.get("title"))
    aspects = _aspects(row)
    stated_text = " ".join((title, _text(row.get("condition")),
                            *(aspects.get(k, "") for k in _GRADE_ASPECTS)))
    grade_text = re.sub(r"\b(?:not(?:\s+professionally)?|non)\s+graded\b", "", stated_text)
    found = _GRADE_RE.search(grade_text)
    if found:
        return "text:" + found.group()[:40]
    if str(row.get("conditionId")) == "2750":
        return "condition_id:2750"
    for key in _GRADE_ASPECTS:
        if _states_graded(aspects.get(key)):
            return "specific:" + key + "=" + str(aspects.get(key))[:40]
    return None


def _matches(row: Mapping[str, Any], reference: Mapping[str, Any], spec: Mapping[str, Any]) -> str | None:
    raw_title = row.get("title")
    title = _text(raw_title)
    if not title:
        return "MISSING_TITLE"
    aspects = _aspects(row)
    all_text = " ".join((title, _text(row.get("condition")), " ".join(aspects.values())))
    # Unrelated item specifics joined into one string invent evidence: a year
    # followed by "Card Stock" reads as "2023 card", and a card named Ace reads
    # as a grading company. Grading, bundle and condition evidence is therefore
    # taken from the title, eBay's condition and the specifics that state it.
    if graded_trigger(row):
        return "GRADED_OR_SLAB"
    if _MULTI_RE.search(title):
        return "MULTI_ITEM_OR_NON_PHYSICAL"
    game_text = " ".join((title, aspects.get("game", "")))
    # A title such as "100/94 - Zacian - Phantasmal Flames" names no game,
    # but a release name of two or more words does. Another game named
    # anywhere is still checked below.
    # Pokémon only: Dragon Ball's two games share names and need their own word.
    names_release = spec["game"] == "POKEMON_TCG" and any(
        all(_phrase(title, term) for term in option) and len(_text(" ".join(option)).split()) >= 2
        for option in spec["set_alternatives"])
    if not (_matches_game(game_text, reference, spec) or (names_release and not aspects.get("game"))):
        return "GAME_MISMATCH"
    if _other_game_named(game_text, spec["game"]):
        return "GAME_MISMATCH"
    if spec["game"] == "DRAGON_BALL_SUPER_MASTERS" and _phrase(game_text, "fusion world"):
        return "GAME_MISMATCH"
    if spec["game"] == "DRAGON_BALL_SUPER_FUSION_WORLD" and _phrase(game_text, "masters"):
        return "GAME_MISMATCH"
    language_text = " ".join((title, aspects.get("language", "")))
    found_languages = {lang for lang, aliases in _LANGUAGES.items() if any(_phrase(language_text, alias) for alias in aliases)}
    if spec["language"] == UNKNOWN_LANGUAGE:
        if (found_languages - _UNKNOWN_LANGUAGE_ACCEPTS.get(spec["game"], frozenset())
                or _JAPANESE_RELEASE_CODE.search(title)):
            return "LANGUAGE_MISMATCH_OR_UNKNOWN"
    elif (found_languages - {spec["language"]}
            or _explicitly_denies(language_text, _LANGUAGES[spec["language"]])):
        return "LANGUAGE_MISMATCH_OR_UNKNOWN"
    elif not found_languages:
        # UK sellers rarely write "English" on an English card. With no
        # language named anywhere and no Japanese release code in the title,
        # an English reference accepts the listing. Every other language must
        # still be named: a UK seller is no evidence of Japanese.
        if spec["language"] != "english" or _JAPANESE_RELEASE_CODE.search(title):
            return "LANGUAGE_MISMATCH_OR_UNKNOWN"
    if spec.get("base_exclusion"):
        reason = base_rule_rejection(str(raw_title), aspects)
        if reason:
            return reason
    if not _names_in_title(title, spec.get("names") or (reference["name"],)):
        return "NAME_MISMATCH"
    number_aspect = _kayou_number_aspect(aspects.get("card number", ""), reference["card_number"], spec["game"])
    if not _number_matches(str(raw_title), number_aspect, reference["card_number"]):
        return "CARD_NUMBER_MISMATCH"
    set_text = " ".join((title, aspects.get("set", "")))
    set_options = spec["set_alternatives"]
    all_set_terms = tuple(term for option in set_options for term in option)
    # One Piece and Fusion World print the release code in the collector
    # number, so the complete number in a title (OP16-064) names the release
    # when the listing gives no set at all. Masters is excluded: its prefix
    # does not identify the product a card was released in.
    # The number's code must be the reference's own release: OP07-119 reprinted
    # in PRB-02 is not named by "OP07-119".
    release_codes = {re.sub(r"[^a-z0-9]", "", str(reference.get("set_id") or "").casefold())} | {
        code.casefold() for code in _bracket_release_codes(reference.get("set_name"))}
    number_code = re.sub(r"[^a-z0-9]", "", reference["card_number"].split("-", 1)[0].casefold())
    number_names_set = bool(
        spec["game"] in {"ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_FUSION_WORLD"}
        and not aspects.get("set")
        and number_code in release_codes
        and _RELEASE_CODED_NUMBER.fullmatch(reference["card_number"])
        and _title_number(str(raw_title), reference["card_number"]))
    # Naruto: a number that names one card in its whole line (counted from the catalogue) names
    # the release too, when the listing gives no set specific. A reprinted Bandai number does not.
    number_names_set = number_names_set or bool(
        spec.get("line_unique_number") and not aspects.get("set")
        and _title_number(str(raw_title), reference["card_number"]))
    if (not (number_names_set or any(all(_phrase(set_text, term) for term in option) for option in set_options))
            or _explicitly_denies(set_text, all_set_terms)
            or any(_phrase(set_text, term) for term in spec["set_conflicts"])):
        return "SET_MISMATCH"
    # Known prefix collisions cannot be established by substring containment.
    for base, expanded in (("base set", "base set 2"), ("team rocket", "team rocket returns")):
        if any(_text(term) == base for term in spec["set_terms"]) and _phrase(set_text, expanded):
            return "SET_MISMATCH"
    if aspects.get("set"):
        if spec["game"] == "DRAGON_BALL_SUPER_MASTERS":
            # Reviewed Masters aliases are whole release names; a longer or
            # different specific is another product.
            named = any(all(_text(term) == aspects["set"] for term in option) for option in set_options)
        else:
            # Sellers write "SV: Scarlet & Violet 151" for 151, so the
            # specific must contain the release, not equal it. A specific
            # naming some other release still rejects the listing.
            named = any(all(_phrase(aspects["set"], term) for term in option) for option in set_options)
        if not named:
            return "SET_MISMATCH"
    allowed_codes = {m.group().casefold() for m in _SET_CODES.finditer(" ".join((*spec["set_terms"], reference["card_number"])))}
    if any(m.group().casefold() not in allowed_codes for m in _SET_CODES.finditer(str(raw_title))):
        return "SET_MISMATCH"
    # "Full Art" and "Special Art" describe the numbered card's artwork and
    # sellers add them freely; the name and number checks above bind the card.
    # A treatment the listing advertises (title or a treatment specific) must
    # be the card's own; one the card needs may be stated anywhere.
    required = spec["markers"] - _DESCRIPTIVE_MARKERS
    stated = " ".join((title, *(aspects.get(k, "") for k in _TREATMENT_ASPECTS)))
    if (_variant_markers(stated) - _DESCRIPTIVE_MARKERS) - required or required - _variant_markers(all_text):
        return "VARIANT_MISMATCH"
    if any(_explicitly_denies(all_text, _SPECIAL_MARKERS[marker]) for marker in spec["markers"]):
        return "VARIANT_MISMATCH"
    if not all(_phrase(title, term) for term in spec["variant_terms"]) or _explicitly_denies(title, spec["variant_terms"]):
        return "VARIANT_PROOF_MISSING"
    if _listing_finish(row, spec) is None:
        return "FINISH_MISMATCH_OR_UNKNOWN"
    condition_text = " ".join((title, _text(row.get("condition")),
                               aspects.get("card condition", ""), aspects.get("condition", "")))
    if not _condition_matches(condition_text):
        return "CONDITION_OUTSIDE_NM_MINT"
    return None


def _comparable(row: Mapping[str, Any], reference: Mapping[str, Any], spec: Mapping[str, Any], observed_at: datetime, *, funnel: dict | None = None) -> tuple[dict[str, Any] | None, str | None]:
    reason = _matches(row, reference, spec)
    if reason:
        return None, reason
    if funnel is not None:
        funnel["identity_and_condition_accepted"] += 1
    listing, reason = listing_terms(row, observed_at)
    if listing is None:
        return None, reason
    return {**listing,
            "finish": _FINISH_LABEL[_listing_finish(row, spec)], "condition": "Near Mint",
            "match_proof": {"game": spec["game"], "language": spec["language"],
                            "card_number": reference["card_number"], "set_terms": list(spec["set_terms"]),
                            "set_alternatives": [list(option) for option in spec["set_alternatives"]],
                            "set_alias_source": spec["set_alias_source"],
                            "variant_terms": list(spec["variant_terms"])}}, None


def listing_terms(row: Mapping[str, Any], observed_at: datetime) -> tuple[dict[str, Any] | None, str | None]:
    """A live, fixed-price UK listing's delivered GBP price, item and hashed seller, or a reason.

    The commercial half of a comparable (identity is matched separately): shared by the
    reference-card and catalogue (sports card) matchers.
    """
    options = row.get("buyingOptions")
    if not isinstance(options, list) or "FIXED_PRICE" not in options or any(option not in ("FIXED_PRICE", "BEST_OFFER") for option in options) or row.get("currentBidPrice") is not None or row.get("bidCount") not in (None, 0, "0"):
        return None, "NOT_FIXED_PRICE"
    if row.get("itemEndDate") is not None:
        raw_end = row["itemEndDate"]
        try:
            end = datetime.fromisoformat(raw_end.replace("Z", "+00:00")) if isinstance(raw_end, str) else None
        except ValueError:
            end = None
        if end is None or end.tzinfo is None or end.utcoffset() is None or end <= observed_at:
            return None, "ENDED_OR_INVALID_LISTING_TIME"
    availability = row.get("estimatedAvailabilities")
    if availability is not None:
        if not isinstance(availability, list) or not availability:
            return None, "UNAVAILABLE_OR_INVALID_LISTING"
        for entry in availability:
            if not isinstance(entry, Mapping):
                return None, "UNAVAILABLE_OR_INVALID_LISTING"
            status = entry.get("estimatedAvailabilityStatus")
            if status is not None and status not in {"IN_STOCK", "LIMITED_STOCK"}:
                return None, "UNAVAILABLE_OR_INVALID_LISTING"
            quantity = entry.get("estimatedAvailableQuantity")
            if quantity is not None and (type(quantity) is not int or quantity < 1):
                return None, "UNAVAILABLE_OR_INVALID_LISTING"
    location = row.get("itemLocation")
    if not isinstance(location, Mapping) or location.get("country") != "GB":
        return None, "NON_GB_OR_UNKNOWN_LOCATION"
    price = _money(row.get("price"))
    if price is None:
        return None, "INVALID_GBP_PRICE"
    shipping = _shipping(row)
    if shipping is None:
        return None, "UNKNOWN_OR_INVALID_SHIPPING"
    item_id = row.get("itemId")
    if not isinstance(item_id, str) or not item_id.strip():
        return None, "MISSING_ITEM_ID"
    item_id = item_id.strip()
    match = re.fullmatch(r"v1\|(\d+)\|\d+", item_id)
    if match:
        item_id = match[1]
    seller = row.get("seller")
    username = seller.get("username") if isinstance(seller, Mapping) else None
    if not isinstance(username, str) or not username.strip():
        return None, "MISSING_SELLER_ID"
    seller_hash = hashlib.sha256((SOURCE + ":" + username.strip().casefold()).encode()).hexdigest()
    aspects = _aspects(row)
    listing_evidence = {
        "acquisition": "GET_ITEM" if row.get("_evidence_acquisition") == "GET_ITEM" else "SEARCH_SUMMARY",
        "item_end_date": row.get("itemEndDate"),
        "condition": row.get("condition"), "condition_id": row.get("conditionId"),
        "aspects": {key: aspects[key] for key in
                    ("game", "language", "card number", "set", "finish", "card condition")
                    if key in aspects},
    }
    return {"item_id": item_id, "seller_hash": seller_hash, "title": row["title"],
            "price_gbp_minor": price, "shipping_gbp_minor": shipping,
            "delivered_gbp_minor": price + shipping,
            "listing_evidence": listing_evidence}, None


def _round(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _quantile(values: list[int], fraction: Decimal) -> int:
    index = Decimal(len(values) - 1) * fraction
    lower = int(index)
    upper = min(lower + 1, len(values) - 1)
    return _round(Decimal(values[lower]) + (Decimal(values[upper] - values[lower]) * (index - lower)))


def estimate_reference_asking_price(
    reference: Mapping[str, Any], browse_rows: Sequence[Mapping[str, Any]], *,
    observed_at: datetime, now: datetime | None = None,
) -> dict[str, Any]:
    """Estimate the delivered GBP asking price for raw NM/Mint single cards.

    Three independent sellers must remain after deduplication and robust outlier
    removal. One seller contributes its lowest delivered comparable only. A
    report is valid for exactly three days after acquisition. No caller should
    interpret this result as a completed sale or a calibrated sold market value.
    """
    current = now if now is not None else datetime.now(timezone.utc)
    result: dict[str, Any] = {
        "source": SOURCE, "method_version": METHOD_VERSION, "basis": "ASKING_PRICE_ESTIMATE",
        "status": "INVALID_EVIDENCE_TIME", "price_gbp_minor": None, "estimate_minor": None,
        "estimate_low_minor": None, "estimate_high_minor": None, "currency": "GBP",
        "condition_basis": "RAW_NEAR_MINT_OR_MINT", "includes_shipping": True,
        "observed_at": None, "expires_at": None, "sample_count": 0, "seller_count": 0,
        "confidence": "NONE", "evidence": {}, "comparables": [], "rejection_counts": {},
        "funnel": {"evaluated": False, "rows_seen": len(browse_rows),
                   "identity_and_condition_accepted": 0, "comparable_rows_accepted": 0,
                   "missing_language_evidence": 0, "conflicting_language_evidence": 0},
        "selected_finish": None, "physical_valuation_eligible": False,
        "identity": {key: reference.get(key) for key in ("name", "set_id", "card_number", "set_name", "finish", "rarity")},
    }
    if not isinstance(observed_at, datetime) or observed_at.tzinfo is None or observed_at.utcoffset() is None or not isinstance(current, datetime) or current.tzinfo is None or current.utcoffset() is None:
        return result
    observed_at = observed_at.astimezone(timezone.utc)
    current = current.astimezone(timezone.utc)
    result.update(observed_at=observed_at.isoformat(), expires_at=(observed_at + TTL).isoformat())
    if observed_at > current:
        return result
    if current >= observed_at + TTL:
        result["status"] = "STALE_EVIDENCE"
        return result
    spec, reason = _reference_spec(reference)
    if reason or spec is None:
        result.update(status="IDENTITY_UNSUPPORTED", rejection_counts={reason: 1})
        return result
    result["funnel"]["evaluated"] = True
    rejected: Counter[str] = Counter()
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in browse_rows:
        if not isinstance(row, Mapping):
            rejected["INVALID_ROW"] += 1
            continue
        # A reused response retains acquisition time for TTL, but a listing
        # whose known end time has passed is no longer an active comparable.
        comparable, reason = _comparable(row, reference, spec, current, funnel=result["funnel"])
        if comparable is None:
            if reason == "LANGUAGE_MISMATCH_OR_UNKNOWN":
                language_text = " ".join((_text(row.get("title")), _aspects(row).get("language", "")))
                known_language = any(_phrase(language_text, alias)
                    for aliases in _LANGUAGES.values() for alias in aliases)
                field = "conflicting_language_evidence" if known_language else "missing_language_evidence"
                result["funnel"][field] += 1
            rejected[reason or "INVALID_ROW"] += 1
        else:
            result["funnel"]["comparable_rows_accepted"] += 1
            by_id[comparable["item_id"]].append(comparable)
    return aggregate_comparables(result, by_id, rejected, observed_at)


def aggregate_comparables(result: dict[str, Any], by_id: Mapping[str, list[dict[str, Any]]],
                          rejected: Counter[str], observed_at: datetime) -> dict[str, Any]:
    """The outlier-proof asking estimate from accepted comparables, grouped by eBay item id.

    One row per item and one (lowest delivered) row per seller and finish; a MAD/20% outlier cut
    per finish; the finish with most sellers; three sellers or no price; a spread check. Shared by
    the reference-card estimator and the catalogue (sports card) estimator so both use one rule.
    """
    by_seller: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for rows in by_id.values():
        signatures = {(r["seller_hash"], r["price_gbp_minor"], r["shipping_gbp_minor"], r["finish"], _text(r["title"])) for r in rows}
        if len(signatures) != 1:
            rejected["CONFLICTING_DUPLICATE_ITEM"] += len(rows)
            continue
        rejected["DUPLICATE_ITEM"] += len(rows) - 1
        by_seller[(rows[0]["seller_hash"], rows[0]["finish"])].append(rows[0])
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rows in by_seller.values():
        rows.sort(key=lambda r: (r["delivered_gbp_minor"], r["item_id"]))
        buckets[rows[0]["finish"]].append(rows[0])
        rejected["DUPLICATE_SELLER"] += len(rows) - 1
    before_outliers = {finish: len(rows) for finish, rows in buckets.items()}
    for finish, rows in list(buckets.items()):
        rows.sort(key=lambda r: (r["delivered_gbp_minor"], r["item_id"]))
        if len(rows) >= 3:
            prices = [r["delivered_gbp_minor"] for r in rows]
            centre = Decimal(str(median(prices)))
            mad = Decimal(str(median([abs(Decimal(v) - centre) for v in prices])))
            # The relative floor handles repeated identical prices (MAD == 0).
            threshold = max(centre * Decimal("0.20"), mad * 3)
            kept = [r for r in rows if abs(Decimal(r["delivered_gbp_minor"]) - centre) <= threshold]
            rejected["PRICE_OUTLIER"] += len(rows) - len(kept)
            buckets[finish] = kept
    selected = min(buckets, key=lambda finish: (-len(buckets[finish]), FINISH_LABELS.index(finish))) if buckets else None
    candidates = buckets[selected] if selected else []
    for comparable in candidates:
        comparable["observed_at"] = observed_at.isoformat()
    result["matched_seller_count_before_outliers"] = before_outliers.get(selected, 0)
    result["finish_bucket_counts"] = {finish: len(rows) for finish, rows in sorted(buckets.items())}
    rejected["OTHER_FINISH_BUCKET"] += sum(len(rows) for finish, rows in buckets.items() if finish != selected)
    result.update(comparables=candidates, selected_finish=selected, sample_count=len(candidates), seller_count=len(candidates),
                  evidence={"finish": selected, "condition": "Near Mint", "condition_basis": "RAW_NEAR_MINT_OR_MINT",
                            "physical_valuation_eligible": False, "comparables": candidates},
                  rejection_counts={key: value for key, value in sorted(rejected.items()) if value})
    if len(candidates) < 3:
        result["status"] = "INSUFFICIENT_COMPARABLES"
        return result
    prices = [r["delivered_gbp_minor"] for r in candidates]
    centre = Decimal(str(median(prices)))
    low = _quantile(prices, Decimal("0.25"))
    high = _quantile(prices, Decimal("0.75"))
    dispersion = Decimal(max(prices) - min(prices)) / centre
    # Spread is judged after outliers are gone. A GBP 3 spread on a cheap
    # card (asks of GBP 1 to GBP 4 delivered) is ordinary postage noise.
    wide_range = dispersion > Decimal("0.50") and max(prices) - min(prices) > DISPERSION_FLOOR_MINOR
    wide_middle = (Decimal(high - low) / centre > Decimal("0.35")
                   and high - low > DISPERSION_FLOOR_MINOR)
    if wide_range or wide_middle:
        result["status"] = "EXCESSIVE_DISPERSION"
        return result
    result.update(status="READY", price_gbp_minor=_round(centre), estimate_minor=_round(centre),
                  estimate_low_minor=low, estimate_high_minor=high,
                  confidence="MEDIUM" if len(candidates) >= 5 else "LOW",
                  dispersion_ratio=float(dispersion))
    return result

