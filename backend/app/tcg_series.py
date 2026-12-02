"""Deterministic game labels and set -> series mapping for storefront copy.

Google Merchant Center's trading-card guidance asks listings to state the
"Game" and the "Series". Cards in the database carry a game and a set name
but no series, so this module maps known set names to their series from
fixed, reviewed tables. It never infers a series from a card number,
artwork or a partial name match: an unmapped set returns "" and the caller
omits the series.

Sources used to build the tables (read-only, 2 Dec 2026):

* Pokémon English: TCGdex set ids in ``tcg.reference_sets`` (``swsh*`` =
  Sword & Shield, ``sv*`` = Scarlet & Violet, ``me*`` = Mega Evolution).
* Pokémon Japanese: TCGdex Japanese set ids (``S*``, ``SV*``, ``M*``) matched
  to the English-language names the Drop Rate catalogue stores for them.
* One Piece: Bandai's official set names, which carry the product code
  (e.g. "BOOSTER PACK -ROYAL BLOOD- [OP-10]").
* Dragon Ball Super: the game itself is the series. "Dragon Ball Super" is
  the Masters game; "Dragon Ball Super Fusion World" is Fusion World.

Event, pre-release, tournament and promotion card sets are deliberately not
mapped: they are not part of a numbered product and must not borrow one.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Final


POKEMON: Final = "pokemon"
ONE_PIECE: Final = "one piece"
DBS_MASTERS: Final = "dragon ball super"
DBS_FUSION_WORLD: Final = "dragon ball super fusion world"

SWORD_SHIELD: Final = "Sword & Shield"
SCARLET_VIOLET: Final = "Scarlet & Violet"
MEGA_EVOLUTION: Final = "Mega Evolution"


def _key(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("’", "'").replace("‘", "'").replace("é", "e").replace("É", "E")
    return " ".join(text.split()).casefold()


def game_key(game: object) -> str:
    key = _key(game)
    return POKEMON if key in {"pokemon", "pokémon"} else key


# Shopper-facing game names: short for titles, full for descriptions.
_GAME_LABELS: Final[dict[str, tuple[str, str]]] = {
    POKEMON: ("Pokémon TCG", "Pokémon Trading Card Game"),
    # (short name for the 70-character SEO title, full name for descriptions)
    ONE_PIECE: ("One Piece TCG", "One Piece Card Game"),
    DBS_MASTERS: ("Dragon Ball Super TCG", "Dragon Ball Super Card Game"),
    DBS_FUSION_WORLD: (
        "DBS Fusion World",
        "Dragon Ball Super Card Game Fusion World",
    ),
}


def game_short_name(game: object) -> str:
    labels = _GAME_LABELS.get(game_key(game))
    return labels[0] if labels else " ".join(str(game or "").split())


def game_full_name(game: object) -> str:
    labels = _GAME_LABELS.get(game_key(game))
    return labels[1] if labels else " ".join(str(game or "").split())


def _table(groups: dict[str, tuple[str, ...]]) -> dict[str, str]:
    table: dict[str, str] = {}
    for series, names in groups.items():
        for name in names:
            key = _key(name)
            if key in table and table[key] != series:
                raise RuntimeError(f"Set name {name!r} maps to two series")
            table[key] = series
    return table


# English Pokémon sets (TCGdex swsh*/sv*/me* ids). Trainer/Galarian Gallery
# and Shiny Vault subsets belong to their parent set's series.
_POKEMON_ENGLISH: Final = _table({
    SWORD_SHIELD: (
        "Sword & Shield", "Rebel Clash", "Darkness Ablaze", "Champion's Path",
        "Vivid Voltage", "Shining Fates", "Shining Fates Shiny Vault",
        "Battle Styles", "Chilling Reign", "Evolving Skies", "Celebrations",
        "Celebrations Classic Collection", "Fusion Strike", "Brilliant Stars",
        "Brilliant Stars Trainer Gallery", "Astral Radiance",
        "Astral Radiance Trainer Gallery", "Pokémon GO", "Lost Origin",
        "Lost Origin Trainer Gallery", "Silver Tempest",
        "Silver Tempest Trainer Gallery", "Crown Zenith",
        "Crown Zenith Galarian Gallery", "SWSH Black Star Promos",
    ),
    SCARLET_VIOLET: (
        "Scarlet & Violet", "Paldea Evolved", "Obsidian Flames", "151",
        "Paradox Rift", "Paldean Fates", "Temporal Forces",
        "Twilight Masquerade", "Shrouded Fable", "Stellar Crown",
        "Surging Sparks", "Prismatic Evolutions", "Journey Together",
        "Destined Rivals", "Black Bolt", "White Flare", "SVP Black Star Promos",
    ),
    MEGA_EVOLUTION: (
        "Mega Evolution", "Phantasmal Flames", "Ascended Heroes",
        "Perfect Order", "Chaos Rising", "Pitch Black", "Delta Reign",
        "MEP Black Star Promos",
    ),
})

# Japanese Pokémon sets by the English names the catalogue stores, each
# checked against its TCGdex Japanese id (shown in the comment).
_POKEMON_JAPANESE: Final = _table({
    SWORD_SHIELD: (
        "VMAX Climax",        # S8b
        "VSTAR Universe",     # S12a
    ),
    SCARLET_VIOLET: (
        "Scarlet ex",                # SV1S
        "Violet ex",                 # SV1V
        "Triplet Beat",              # SV1a
        "Clay Burst",                # SV2D
        "Snow Hazard",               # SV2P
        "Pokémon Card 151",          # SV2a
        "Ruler of the Black Flame",  # SV3
        "Raging Surf",               # SV3a
        "Ancient Roar",              # SV4K
        "Future Flash",              # SV4M
        "Shiny Treasure ex",         # SV4a
        "Wild Force",                # SV5K
        "Cyber Judge",               # SV5M
        "Crimson Haze",              # SV5a
        "Mask of Change",            # SV6
        "Night Wanderer",            # SV6a
        "Stellar Miracle",           # SV7
        "Paradise Dragona",          # SV7a
        "Super Electric Breaker",    # SV8
        "Terastal Festival ex",      # SV8a
        "Battle Partners",           # SV9
        "Heat Wave Arena",           # SV9a
        "Glory of Team Rocket",      # SV10
        "Black Bolt",                # SV11B
        "White Flare",               # SV11W
    ),
    MEGA_EVOLUTION: (
        "Mega Brave",       # M1L
        "Mega Symphonia",   # M1S
        "Inferno X",        # M2
        "MEGA Dream ex",    # M2a
        "Nihil Zero",       # M3
        "Ninja Spinner",    # M4
        "Abyss Eye",        # M5
    ),
})

# One Piece set names (catalogue spellings, English and Japanese stock) to
# Bandai product codes. Starter decks numbered "Starter Deck N:" are handled
# by _ONE_PIECE_STARTER below.
_ONE_PIECE: Final = _table({
    "OP-01": ("Romance Dawn",),
    "OP-02": ("Paramount War",),
    "OP-03": ("Pillars of Strength",),
    "OP-04": ("Kingdoms of Intrigue",),
    "OP-05": ("Awakening of the New Era",),
    "OP-06": ("Wings of the Captain",),
    "OP-07": ("500 Years in the Future",),
    "OP-08": ("Two Legends",),
    "OP-09": ("Emperors in the New World",),
    "OP-10": ("Royal Blood",),
    "OP-11": ("A Fist of Divine Speed",),
    "OP-12": ("Legacy of the Master",),
    "OP-13": ("Carrying On His Will",),
    "OP-14": ("The Azure Sea's Seven",),
    "OP-15": ("Adventure on Kami's Island",),
    "OP-16": ("The Time of Battle",),
    "OP-17": ("The World's Strongest Warriors",),
    "OP-18": ("The Dominance of God",),
    "EB-01": ("Memorial Collection", "Extra Booster: Memorial Collection"),
    "EB-02": ("Anime 25th Collection", "Extra Booster: Anime 25th Collection"),
    "EB-03": (
        "One Piece Heroines Edition",
        "Extra Booster: One Piece Heroine's Edition",
        "Extra Booster: One Piece Heroines Edition",
    ),
    "EB-04": ("Egghead Crisis", "Extra Booster: Egghead Crisis"),
    # PRB-01: the English "Premium Booster" set holds the OP01-120 Shanks
    # reprint, a PRB-01 card; PRB-02 is the only other premium booster.
    "PRB-01": (
        "Premium Booster",
        "PRB01 - One Piece Card the Best",
        "One Piece Card the Best",
    ),
    "PRB-02": (
        "Premium Booster -The Best- Vol. 2",
        "PRB02 - One Piece Card the Best Vol. 2",
        "One Piece Card the Best Vol. 2",
    ),
    "ST-10": ("Ultra Deck - The Three Captains", "Ultra Deck: The Three Captains"),
    "ST-13": ("Ultra Deck: The Three Brothers", "Ultra Deck - The Three Brothers"),
    "ST-21": ("Starter Deck EX: Gear 5",),
    # Every card in the catalogue's "Luffy & Ace" deck is numbered ST30-xxx.
    "ST-30": ("Starter Deck EX: Luffy & Ace",),
})

# "Starter Deck 12: Zoro and Sanji" -> ST-12 (Bandai numbers its starter
# decks ST-01 .. ST-29 in the same order).
_ONE_PIECE_STARTER: Final = re.compile(r"^starter deck (\d{1,2}):")

_POKEMON_SERIES_PREFIXES: Final = (SWORD_SHIELD, SCARLET_VIOLET, MEGA_EVOLUTION)
_DASHES: Final = ("—", "–", " - ", ": ")


def _pokemon_lookup(language: str, key: str) -> str:
    english = _POKEMON_ENGLISH.get(key, "")
    japanese = _POKEMON_JAPANESE.get(key, "")
    if language == "english":
        return english
    if language == "japanese":
        return japanese
    # Unknown language: answer only when the tables cannot disagree.
    found = {value for value in (english, japanese) if value}
    return found.pop() if len(found) == 1 else ""


def _pokemon_series(language: str, set_name: str) -> str:
    key = _key(set_name)
    series = _pokemon_lookup(language, key)
    if series:
        return series
    # "Mega Evolution—Phantasmal Flames": accept the prefixed spelling only
    # when the prefix names the same series the remainder maps to.
    for prefix in _POKEMON_SERIES_PREFIXES:
        for dash in _DASHES:
            head = _key(prefix) + dash.casefold()
            if key.startswith(head):
                inner = _pokemon_lookup(language, key[len(head):].strip())
                if inner == prefix:
                    return inner
    return ""


def _one_piece_series(set_name: str) -> str:
    key = _key(set_name)
    series = _ONE_PIECE.get(key, "")
    if series:
        return series
    match = _ONE_PIECE_STARTER.match(key)
    if match:
        number = int(match.group(1))
        if 1 <= number <= 29:
            return f"ST-{number:02d}"
    return ""


def card_series(game: object, language: object, set_name: object) -> str:
    """Return the known series for a set, or "" when it is not mapped."""

    name = " ".join(str(set_name or "").split())
    game_name = game_key(game)
    lang = _key(language)
    if game_name == DBS_MASTERS:
        return "Masters"
    if game_name == DBS_FUSION_WORLD:
        return "Fusion World"
    if not name:
        return ""
    if game_name == POKEMON:
        return _pokemon_series(lang, name)
    if game_name == ONE_PIECE:
        return _one_piece_series(name)
    return ""


# One Piece prints rarity as a code. Only codes with one fixed meaning are
# expanded; anything else is shown exactly as stored.
_ONE_PIECE_RARITY: Final = {
    "C": "Common",
    "UC": "Uncommon",
    "R": "Rare",
    "SR": "Super Rare",
    "SEC": "Secret Rare",
    "L": "Leader",
    "TR": "Treasure Rare",
}


def rarity_long_name(game: object, rarity: str) -> str:
    """Spell out a One Piece rarity code, e.g. "Super Rare (SR)"."""

    if game_key(game) == ONE_PIECE:
        long_name = _ONE_PIECE_RARITY.get(rarity.strip().upper())
        if long_name:
            return f"{long_name} ({rarity.strip().upper()})"
    return rarity
