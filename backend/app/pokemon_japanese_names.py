"""English names for Japanese Pokemon cards, from PokeAPI species names.

UK eBay sellers title Japanese Pokemon cards in English ("Charizard ex 134/108
SV3 Japanese"). A Japanese card name is translated only when it is entirely
made of known parts: a species, an optional form prefix (Mega, Alolan,
Galarian, Hisuian, Paldean, Shining, Ice/Shadow Rider), "&" between tag-team
species, and an optional mechanic suffix (ex, EX, GX, V, VMAX, VSTAR, BREAK).
Anything else - trainers, items, energy, "Price's Lapras", Delta Species -
returns None, so the card keeps needing its Japanese name and stays unpriced
rather than borrowing a guessed one.

Data: backend/data/pokeapi_species_names_ja_en.json, built by
backend/scripts/build_pokeapi_species_names.py from PokeAPI's
pokemon_species_names.csv (BSD-3-Clause; licence in backend/data/POKEAPI_LICENSE.md).
Pokemon and Pokemon character names are trademarks of Nintendo.
"""
from __future__ import annotations

import json
import unicodedata
from functools import lru_cache
from pathlib import Path

DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "pokeapi_species_names_ja_en.json"

# Longest first, so VMAX/VSTAR are not read as V, and EX not as a species ending.
SUFFIXES = ("VSTAR", "VMAX", "BREAK", "GX", "EX", "ex", "V")
PREFIXES = (
    ("ロケット団の", "Team Rocket's"),
    ("アローラ", "Alolan"), ("ガラル", "Galarian"), ("ヒスイ", "Hisuian"), ("パルデア", "Paldean"),
    ("はくば", "Ice Rider"), ("こくば", "Shadow Rider"), ("ひかる", "Shining"),
    ("オリジン", "Origin Forme"), ("ウルトラ", "Ultra"),
    ("いちげき", "Single Strike"), ("れんげき", "Rapid Strike"),
    ("メガ", "Mega"), ("M", "M"),
)


@lru_cache(maxsize=1)
def species_names() -> dict[str, str]:
    payload = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    names = payload.get("names")
    if not isinstance(names, dict) or not names:
        raise ValueError("PokeAPI species table is empty")
    return {unicodedata.normalize("NFKC", ja): en for ja, en in names.items()}


def _part(text: str) -> str | None:
    species = species_names()
    if text in species:
        return species[text]
    for prefix, english in PREFIXES:
        if not text.startswith(prefix):
            continue
        rest = text[len(prefix):].strip()
        if rest in species:
            return f"{english} {species[rest]}"
        # Mega Charizard X / Mega Mewtwo Y
        if english in {"Mega", "M"} and rest[-1:] in {"X", "Y"} and rest[:-1] in species:
            return f"{english} {species[rest[:-1]]} {rest[-1]}"
    return None


def english_pokemon_name(japanese: object) -> str | None:
    """English card name for a Japanese Pokemon card name, or None if any part is unknown."""
    if not isinstance(japanese, str):
        return None
    text = unicodedata.normalize("NFKC", japanese).strip()
    if not text:
        return None
    suffix = next((s for s in SUFFIXES if text.endswith(s) and len(text) > len(s)), None)
    base = text[: -len(suffix)] if suffix else text
    parts = [part.strip() for part in base.split("&")]
    if any(not part for part in parts):
        return None
    english = [_part(part) for part in parts]
    if any(name is None for name in english):
        # The suffix letters may belong to the name itself; try once without stripping.
        if suffix and _part(text):
            return _part(text)
        return None
    return " & ".join(english) + (f" {suffix}" if suffix else "")
