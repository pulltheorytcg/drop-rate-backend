"""Exact identity of a boxed Funko Pop! read from a marketplace listing (19 Dec 2026).

Pure text rules: no database, clock or network. Used by ``figure_market`` to build the figure
product list and its asking prices from UK eBay listings.

A Funko Pop! is one product only when ALL of these agree:

* the box number printed on the box ("#1963");
* every variant mark: chase, flocked, glow in the dark, metallic, diamond, chrome, blacklight,
  translucent, pearlescent, scented, gold / silver / bronze, black and white, art series, and
  the size (6, 10 or 18 inch). A chase is never the common figure; a flocked chase is neither
  the chase nor the flocked figure;
* the exclusive sticker: none, one named retailer or convention, or the plain "Special Edition" /
  "Exclusive" sticker. A Hot Topic sticker and a Special Edition sticker are kept apart;
* the character (and the franchise, because box numbers repeat between Pop! lines).

A listing that states a mark the product does not have, or lacks one it has, is another product.
A listing whose own words are contradictory or unclear is refused, never guessed.

Only the standard single boxed Pop! (and its sized versions) is read. Keychains, Pocket Pops,
Bitty Pops, Sodas, Rides, Deluxe, Moments, Towns, Albums, Covers, packs, plush, pins and clothes
are other product lines with their own numbers: refused here until each has its own rule.
Signed, customised, loose, out-of-box and damaged-box items are refused: the price basis is one
new figure in its undamaged box.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from typing import Any

from .reference_asking_estimator import _MULTI_RE, _aspects, _text, graded_trigger

MANUFACTURER = "Funko"
PRODUCT_LINE = "Pop!"
QUERY_LIMIT = 100

# Variant marks, as they read after ``_text`` (lower case, punctuation gone).
FACETS = {
    "CHASE": r"\bchase\b",
    "FLOCKED": r"\bflocked\b",
    "GLOW": r"\b(?:glow(?:s|ing)?(?:\s+in\s+the\s+dark)?|gitd)\b",
    "METALLIC": r"\bmetallic\b",
    "DIAMOND": r"\b(?:diamond(?:\s+collection)?|glitter)\b",
    "CHROME": r"\bchrome\b",
    "BLACKLIGHT": r"\bblack\s?light\b",
    "TRANSLUCENT": r"\b(?:translucent|transparent|clear(?!\s+(?:protector|case|box|hard|soft|stack)))\b",
    "PEARLESCENT": r"\bpearlescent\b",
    "SCENTED": r"\bscented\b",
    "GOLD": r"\bgold\b",
    "SILVER": r"\bsilver\b",
    "BRONZE": r"\bbronze\b",
    "BLACK_AND_WHITE": r"\b(?:black\s+(?:and|n)\s+white|b\s?w)\b",
    "ART_SERIES": r"\bart\s+series\b",
    "SIZE_6IN": r"\b(?:6\s?(?:inch|in)\b|super\s+sized\b)",
    "SIZE_10IN": r"\b(?:10\s?(?:inch|in)\b|jumbo\b)",
    "SIZE_18IN": r"\b(?:18\s?(?:inch|in)\b|mega\b)",
}
_FACET_RE = {name: re.compile(pattern) for name, pattern in FACETS.items()}
FACET_LABELS = {
    "CHASE": "Chase", "FLOCKED": "Flocked", "GLOW": "Glow in the dark", "METALLIC": "Metallic",
    "DIAMOND": "Diamond", "CHROME": "Chrome", "BLACKLIGHT": "Blacklight", "TRANSLUCENT": "Translucent",
    "PEARLESCENT": "Pearlescent", "SCENTED": "Scented", "GOLD": "Gold", "SILVER": "Silver",
    "BRONZE": "Bronze", "BLACK_AND_WHITE": "Black and white", "ART_SERIES": "Art Series",
    "SIZE_6IN": "6 inch", "SIZE_10IN": "10 inch", "SIZE_18IN": "18 inch",
}
# Raw-title size marks ('6"'), read before punctuation is dropped.
_RAW_SIZE = re.compile(r"(?<!\d)(6|10|18)\s?(?:\"|''|”|″)")

# Named exclusive stickers: canonical name -> how it reads after ``_text``.
STICKERS = {
    "Hot Topic": r"hot\s?topic", "BoxLunch": r"box\s?lunch", "GameStop": r"game\s?stop",
    "EB Games": r"eb\s+games", "Target": r"target\s+(?:exclusive|sticker|con)", "Walmart": r"walmart",
    "Amazon": r"amazon\s+(?:exclusive|sticker)",
    "Funko Shop": r"funko(?:\s+shop|\s+com|\s+hq)", "Specialty Series": r"special(?:i)?ty\s+series",
    "Pop In A Box": r"pop\s+in\s+a\s+box|piab", "Zavvi": r"zavvi", "HMV": r"hmv",
    "Forbidden Planet": r"forbidden\s+planet", "Smyths": r"smyths", "GAME": r"game\s+(?:uk|exclusive)",
    "Chalice Collectibles": r"chalice", "Big Apple Collectibles": r"big\s+apple",
    "Entertainment Earth": r"entertainment\s+earth", "AAA Anime": r"aaa\s+anime",
    "Galactic Toys": r"galactic\s+toys", "Toy Tokyo": r"toy\s+tokyo", "FYE": r"fye",
    "Barnes & Noble": r"barnes(?:\s+and)?\s+noble", "Books-A-Million": r"books\s+a\s+million",
    "Walgreens": r"walgreens", "7-Eleven": r"7\s+eleven", "Fugitive Toys": r"fugitive\s+toys",
    "Previews": r"(?:px\s+)?previews", "Crunchyroll": r"crunchyroll", "Disney Store": r"disney\s+store|shop\s?disney",
    "San Diego Comic-Con": r"sdcc|san\s+diego\s+comic\s+con", "New York Comic Con": r"nycc|new\s+york\s+comic\s+con",
    "Emerald City Comic Con": r"eccc|emerald\s+city", "WonderCon": r"wonder\s?con", "Fan Expo": r"fan\s+expo",
    "Funkon": r"funkon", "Funko Fair": r"funko\s+fair",
    "Convention": r"(?:summer|fall|autumn|winter|spring)\s+convention|convention\s+(?:exclusive|sticker|limited)",
}
_STICKER_RE = {name: re.compile(rf"\b(?:{pattern})\b") for name, pattern in STICKERS.items()}
GENERIC_EXCLUSIVE = "Special Edition"
_GENERIC_RE = re.compile(r"\b(?:special\s+edition|limited\s+edition|exclusives?|se\s+sticker)\b")

# Other product lines and formats (their own numbering), and things that are not one new boxed figure.
OTHER_FORMAT = re.compile(
    r"\b(?:key\s?(?:chain|ring)s?|pocket\s+pops?|bitty|soda|mystery\s+minis?|minis?|pez|plush(?:ies)?|pins?|"
    r"tees?|t\s+shirts?|shirt|hoodie|rides?|deluxe|moments?|town|albums?|covers?|comic\s+cover|"
    r"\d\s+pack|two\s+pack|twin\s+pack|packs?|advent|calendar|mug|bag|backpack|loungefly|wallet|"
    r"vinyl\s+soda|plushies|pen\s+topper|pencil|lanyard|puzzle|game\s+board|blind\s+box|vynl|dorbz|"
    r"rock\s+candy|protectors?\s+only|protector\s+case\s+only)\b")
NOT_ONE_NEW_BOXED = re.compile(
    r"\b(?:signed|autograph(?:ed)?|signature|jsa|custom(?:ised|ized)?|repaint(?:ed)?|fake|replica|"
    r"loose|oob|out\s+of\s+box|unboxed|no\s+box|without\s+box|box\s+only|empty\s+box|"
    r"damaged?(?:\s+box)?|box\s+damage|dmg|creased|crushed|torn|sun\s?faded|faded|opened|"
    r"spares?|repairs?|broken|incomplete|prototype|proto|error)\b")
_PROTECTOR_ONLY = re.compile(r"\bprotectors?\b")
_EXPLICIT_NUMBER = re.compile(r"(?:#\s*|\bno\.?\s*|\bnumber\s+)0*([1-9]\d{0,3})(?![\w/])", re.I)
_BARE_NUMBER = re.compile(r"(?<![\w#/.\-])0*([1-9]\d{0,3})(?![\w/.\-\"”″'])")
_SIZE_WORDS = re.compile(r"\b(?:6|10|18)\s?(?:inch|in)\b", re.I)
_NEVER_OPENED = re.compile(r"\b(?:never|not)\s+(?:been\s+)?opened\b|\bunopened\b")
_YEAR = re.compile(r"(?:19|20)\d{2}")
_STOP = frozenset({"the", "a", "an", "of", "and", "with", "in", "on", "to", "funko", "pop", "pops", "vinyl",
                   "figure", "figures", "new", "boxed", "mint", "rare", "vaulted", "brand", "uk", "official"})
_NEW_CONDITION_IDS = frozenset({"1000"})


def _clean(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def facets_in(raw: str, *more: str) -> frozenset[str]:
    """Every variant mark stated in a raw title and extra already-normalised texts."""
    text = " ".join(part for part in (_text(raw), *more) if part)
    found = {name for name, pattern in _FACET_RE.items() if pattern.search(text)}
    for size in _RAW_SIZE.findall(raw or ""):
        found.add(f"SIZE_{size}IN")
    return frozenset(found)


def effective_facets(facets, character: str) -> frozenset[str]:
    """Marks left once words of the character's own name are set aside.

    "Silver Surfer" is not a silver variant and "Gold Roger" is not a gold one: a mark whose word
    is part of the character's name says nothing about the variant, for the product and for every
    listing of it alike.
    """
    name = _text(character)
    return frozenset(mark for mark in facets if not (name and _FACET_RE[mark].search(name)))


def exclusive_in(text: str) -> tuple[str | None, str | None]:
    """``(sticker, None)`` (sticker None = common release) or ``(None, refusal)``."""
    named = sorted(name for name, pattern in _STICKER_RE.items() if pattern.search(text))
    # "Funko Shop" inside "Funko Fair" style overlaps do not occur; a convention year is not kept.
    if len(named) > 1:
        return None, "AMBIGUOUS_EXCLUSIVE"
    if named:
        return named[0], None
    return (GENERIC_EXCLUSIVE, None) if _GENERIC_RE.search(text) else (None, None)


def box_numbers(raw: str) -> set[str]:
    """Box numbers written explicitly in a raw title: "#1963", "No. 1963"."""
    return set(_EXPLICIT_NUMBER.findall(raw or ""))


def number_proof(raw: str, aspect_number: str, wanted: str) -> bool:
    """Is ``wanted`` the box number this listing states?

    An explicit "#N" or a number item specific decides. Otherwise a bare number counts only when
    it is the single candidate left after years, sizes and pack counts are set aside.
    """
    explicit = box_numbers(raw)
    if explicit:
        return explicit == {wanted}
    if aspect_number:
        return aspect_number.lstrip("0") == wanted
    unsized = _SIZE_WORDS.sub(" ", _RAW_SIZE.sub(" ", raw or ""))
    bare = {value for value in _BARE_NUMBER.findall(unsized) if not _YEAR.fullmatch(value)}
    return bare == {wanted}


def variant_label(facets, exclusive: str | None) -> str:
    """Readable variant: "Common", "Chase · Flocked", "Glow in the dark · Hot Topic exclusive"."""
    parts = [FACET_LABELS[name] for name in sorted(facets)]
    if exclusive:
        parts.append(exclusive if exclusive == GENERIC_EXCLUSIVE else f"{exclusive} exclusive")
    return " · ".join(parts) or "Common"


def _slug(value: str) -> str:
    return "-".join(_text(value).split())


def product_id(box_number: str, franchise: str, character: str, facets, exclusive: str | None) -> str:
    """Deterministic identity of one exact variant. Any differing mark gives another id."""
    variant = "+".join(sorted(name.lower() for name in facets)) or "common"
    sticker = _slug(exclusive) if exclusive else "none"
    readable = f"funko-pop:{box_number}:{_slug(franchise)}:{_slug(character)}:{variant}:{sticker}"
    if len(readable) <= 200:
        return readable
    return f"funko-pop:{box_number}:" + hashlib.sha256(readable.encode()).hexdigest()


def _gtin(row: Mapping[str, Any], aspects: Mapping[str, str]) -> str | None:
    for value in (row.get("gtin"), aspects.get("ean"), aspects.get("upc"), aspects.get("gtin")):
        digits = "".join(str(value).split()) if isinstance(value, str) else ""
        if digits.isascii() and digits.isdigit() and len(digits) in (12, 13, 14) and int(digits):
            return digits
    return None


def listing_facts(row: Mapping[str, Any], *, wanted_number: str | None = None) -> tuple[dict | None, str | None]:
    """What one listing says it is, or ``(None, refusal)``.

    ``wanted_number`` is the box number the search was for; a listing that states another one,
    or none that can be trusted, is refused.
    """
    raw = row.get("title") if isinstance(row, Mapping) else None
    if not isinstance(raw, str) or not _text(raw):
        return None, "MISSING_TITLE"
    title = _text(raw)
    aspects = _aspects(row)
    brand = aspects.get("brand", "")
    if "funko" not in title.split() and "funko" not in brand.split():
        return None, "NOT_FUNKO"
    if brand and "funko" not in brand.split():
        return None, "NOT_FUNKO"
    if not re.search(r"\bpops?\b", " ".join((title, aspects.get("product line", ""), aspects.get("type", "")))):
        return None, "NOT_A_POP"
    if graded_trigger(row):
        return None, "GRADED_OR_SLAB"
    if _MULTI_RE.search(_RAW_SIZE.sub(" ", re.sub(r"\bjumbo\b", " ", title))):
        return None, "MULTI_ITEM_OR_NOT_THE_FIGURE"
    if OTHER_FORMAT.search(title):
        return None, "OTHER_PRODUCT_FORMAT"
    if NOT_ONE_NEW_BOXED.search(_NEVER_OPENED.sub(" ", title)):
        return None, "NOT_ONE_NEW_BOXED_FIGURE"
    numbers = box_numbers(raw)
    if len(numbers) > 1:
        return None, "SEVERAL_BOX_NUMBERS"
    aspect_number = ""
    for name in ("item number", "box number", "number", "pop number"):
        candidate = aspects.get(name, "")
        if re.fullmatch(r"0*[1-9]\d{0,3}", candidate):
            aspect_number = candidate.lstrip("0")
            break
    if numbers and aspect_number and numbers != {aspect_number}:
        return None, "BOX_NUMBER_CONFLICT"
    if wanted_number is not None:
        if not number_proof(raw, aspect_number, wanted_number):
            return None, "BOX_NUMBER_MISMATCH"
        number = wanted_number
    else:
        number = next(iter(numbers), "") or aspect_number
        if not number:
            return None, "BOX_NUMBER_UNKNOWN"
    if _PROTECTOR_ONLY.search(title) and not numbers and not aspect_number:
        return None, "OTHER_PRODUCT_FORMAT"
    features = " ".join(aspects.get(name, "") for name in ("features", "special attributes", "edition", "style"))
    facets = facets_in(raw, features)
    sizes = {name for name in facets if name.startswith("SIZE_")}
    if len(sizes) > 1:
        return None, "AMBIGUOUS_SIZE"
    exclusive, reason = exclusive_in(" ".join((title, features, aspects.get("exclusive", ""),
                                               aspects.get("convention event", ""))))
    if reason:
        return None, reason
    epid = row.get("epid")
    return {"manufacturer": MANUFACTURER, "product_line": PRODUCT_LINE, "box_number": number,
            "facets": facets, "exclusive": exclusive,
            "franchise": _clean(_original_aspect(row, "franchise")),
            "character": _clean(_original_aspect(row, "character")),
            "gtin": _gtin(row, aspects), "epid": epid if isinstance(epid, str) and epid.isdigit() else None,
            "title": raw}, None


def _original_aspect(row: Mapping[str, Any], wanted: str) -> str:
    """One item specific as the seller wrote it; "" when absent or stated twice differently."""
    values = set()
    for key in ("localizedAspects", "localizedItemAspects"):
        for entry in row.get(key) or []:
            if isinstance(entry, Mapping) and _text(entry.get("name")) == wanted and isinstance(entry.get("value"), str):
                if _text(entry["value"]):
                    values.add(" ".join(entry["value"].split()))
    return values.pop() if len({_text(value) for value in values}) == 1 else ""


def name_words(value: str) -> set[str]:
    return {word for word in _text(value).split() if word not in _STOP}


def new_in_box(row: Mapping[str, Any]) -> bool:
    """eBay's own condition says New (not "New other", used or opened)."""
    condition_id = row.get("conditionId")
    if condition_id is not None:
        return str(condition_id) in _NEW_CONDITION_IDS
    return _text(row.get("condition")) == "new"


def match_listing(row: Mapping[str, Any], product: Mapping[str, Any]) -> str | None:
    """Why a listing is not exactly this product, new in its box; or None."""
    facts, reason = listing_facts(row, wanted_number=product["box_number"])
    if reason:
        return reason
    if effective_facets(facts["facets"], product["character"]) != frozenset(product["facets"]):
        return "VARIANT_MISMATCH"
    if facts["exclusive"] != product.get("exclusive"):
        return "EXCLUSIVE_MISMATCH"
    title_words = set(_text(facts["title"]).split())
    character = name_words(product["character"])
    if not character or not character <= title_words | name_words(facts["character"]):
        return "CHARACTER_MISMATCH"
    if facts["character"] and not (character <= name_words(facts["character"])
                                   or name_words(facts["character"]) <= character):
        return "CHARACTER_MISMATCH"
    if facts["franchise"] and not same_franchise(facts["franchise"], product["franchise"]):
        return "FRANCHISE_MISMATCH"
    if not new_in_box(row):
        return "CONDITION_NOT_NEW"
    return None


def same_franchise(left: str, right: str) -> bool:
    """"Naruto" and "Naruto Shippuden" name one franchise; "Marvel" and "Naruto" do not."""
    a, b = name_words(left), name_words(right)
    return bool(a and b) and (a <= b or b <= a)


def search_query(box_number: str) -> str:
    return f"Funko Pop {box_number}"
