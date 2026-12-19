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
    "BLACK_AND_WHITE": r"\b(?:black\s+(?:and\s+|n\s+)?white|b\s?w)\b",  # "Black & White" reads "black white"
    "ART_SERIES": r"\bart\s+series\b",
    "SIZE_6IN": r"\b(?:6\s?(?:inch|in)\b|super\s+sized?\b)",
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
    r"rock\s+candy|protectors?\s+only|protector\s+case\s+only|"
    # Funko lines that are not a standard Pop! and number their own boxes (added 19 Dec, reader v2).
    r"(?:five|5)\s+star|movie\s+posters?|posters?|pop\s+tees?)\b")
NOT_ONE_NEW_BOXED = re.compile(
    r"\b(?:signed|autograph(?:ed)?|signature|jsa|custom(?:ised|ized)?|repaint(?:ed)?|fake|replica|"
    r"loose|oob|out\s+of\s+box|unboxed|no\s+box|without\s+box|box\s+only|empty\s+box|"
    r"damaged?(?:\s+box)?|box\s+damage|dmg|creased|crushed|torn|sun\s?faded|faded|opened|"
    r"spares?|repairs?|broken|incomplete|prototype|proto|error)\b")
_PROTECTOR_ONLY = re.compile(r"\bprotectors?\b")
# --- box number evidence (reader v2, 19 Dec 2026) -----------------------------------------------------
# The first real run read any number in a title as the box number: counts ("8 Pops"), sizes ("9 cm"),
# age ratings ("3+"), film titles ("Child's Play 2"), edition sizes ("LE 5,000"). A box number is now
# read only from strong evidence: the box/item number item specific, or an explicit marker in the title.
READER_VERSION = "FUNKO_POP_READER_V2"
# Recognised generic Pop! lines whose name the box number may follow directly ("Pop! Heroes 07").
# Franchise-like lines (Marvel, Disney, Star Wars) are left out: "Disney 100", "Star Wars 9".
POP_LINES = ("heroes", "movies", "television", "tv", "animation", "games", "rocks", "sports legends",
             "sports", "icons", "ad icons", "anime", "books", "comics", "retro toys", "wwe", "wrestling",
             "nba", "nfl", "mlb", "nhl", "football", "basketball", "racing", "pets", "myths", "holidays",
             "royals", "marvel heroes")
_POP = r"\bpop\b!?"
_HASH_NUMBER = re.compile(r"#\s*0*([1-9]\d{0,3})(?![\w,.]\d|[\w])")
_POP_MARKER = re.compile(_POP + r"\s*(?:no\b\.?|number\b|nr\b\.?)\s*#?\s*0*([1-9]\d{0,3})(?![\w-])", re.I)
_POP_PADDED = re.compile(_POP + r"[\s:\-]*0+([1-9]\d{0,2})(?![\w,.\-\"”″'+]|\s*(?:cm|mm|in|inch|inches)\b)", re.I)
_POP_LINE_NUMBER = re.compile(
    _POP + r"\s+(?:vinyl\s+)?(?:" + "|".join(sorted((re.escape(n).replace(r"\ ", r"\s+") for n in POP_LINES),
                                                   key=len, reverse=True))
    + r")\s*:?\s*0*([1-9]\d{0,3})(?![\w,.\-\"”″'+]|\s*(?:cm|mm|in|inch|inches|pops?|figs?|figures?)\b)", re.I)
_YEAR = re.compile(r"(?:19|20)\d{2}")
# Several figures in one listing, however the count is written.
_COUNT = re.compile(
    r"\b(?:[2-9]|[1-9]\d+|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+"
    r"(?:(?:vinyl|marvel|dc|disney|boxed|different)\s+)?"
    r"(?:pops|figs|figures|figurines|pieces?|pcs|boxes|boxed|different|differnt|characters)\b"
    r"|\b(?:figures?|pops)\s+of\s+\d+|\bcomplete\s+(?:set|collection|\d+)|\bset\s+(?:number|no|nr)\b"
    r"|\bsets?\s+of\b|\b(?:bubdle|bundel|bundle|job\s+lot|joblot|mixed|assorted|wave\s+\d+\s+set)\b", re.I)
_NEVER_OPENED = re.compile(r"\b(?:never|not)\s+(?:been\s+)?opened\b|\bunopened\b")
_STOP = frozenset({"the", "a", "an", "of", "and", "with", "in", "on", "to", "funko", "pop", "pops", "vinyl",
                   "figure", "figures", "new", "boxed", "mint", "rare", "vaulted", "brand", "uk", "official"})
_NEW_CONDITION_IDS = frozenset({"1000"})
# Item specifics that state the box number. A bare "Number" specific that is not a number is ignored.
ASPECT_NUMBER_NAMES = ("box number", "item number", "pop number", "number")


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
    """Box numbers a raw title states by an explicit marker, and nothing else.

    Read: "#7" / "# 07", "Pop! No. 7" / "Pop Number 7" (the marker tied to Pop), the zero-padded
    "POP 07" / "Pop! 07", and a number directly after a recognised Pop! line ("Pop! Heroes 07",
    "Pop! Animation 2250:"; a year-shaped number there is a film or series title, not read).
    Never read: a bare number anywhere else (counts, sizes, ages, editions, film titles).
    """
    raw = raw or ""
    found = set(_HASH_NUMBER.findall(raw)) | set(_POP_MARKER.findall(raw)) | set(_POP_PADDED.findall(raw))
    found |= {value for value in _POP_LINE_NUMBER.findall(raw) if not _YEAR.fullmatch(value)}
    return found


def aspect_box_number(aspects: Mapping[str, str]) -> tuple[str, str | None]:
    """``(number, None)`` from the box/item number item specific ("" when absent), or ``("", refusal)``."""
    stated = set()
    for name in ASPECT_NUMBER_NAMES:
        value = aspects.get(name, "")
        if not value:
            continue
        if not re.fullmatch(r"0*[1-9]\d{0,3}", value):
            continue  # "Does not apply", "N/A", free text: states no number
        stated.add(value.lstrip("0"))
    if len(stated) > 1:
        return "", "BOX_NUMBER_CONFLICT"
    return (stated.pop() if stated else ""), None


def number_proof(raw: str, aspect_number: str, wanted: str) -> bool:
    """Is ``wanted`` the box number this listing states?

    Strong evidence only: the box/item number item specific, or an explicit title marker
    (``box_numbers``). When both are present they must agree. No evidence is no proof.
    """
    explicit = box_numbers(raw)
    if explicit and aspect_number and explicit != {aspect_number}:
        return False
    if explicit:
        return explicit == {wanted}
    return bool(aspect_number) and aspect_number == wanted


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
    if _MULTI_RE.search(_RAW_SIZE.sub(" ", re.sub(r"\bjumbo\b", " ", title))) or _COUNT.search(raw):
        return None, "MULTI_ITEM_OR_NOT_THE_FIGURE"
    if OTHER_FORMAT.search(title):
        return None, "OTHER_PRODUCT_FORMAT"
    if NOT_ONE_NEW_BOXED.search(_NEVER_OPENED.sub(" ", title)):
        return None, "NOT_ONE_NEW_BOXED_FIGURE"
    numbers = box_numbers(raw)
    if len(numbers) > 1:
        return None, "SEVERAL_BOX_NUMBERS"
    aspect_number, reason = aspect_box_number(aspects)
    if reason:
        return None, reason
    if numbers and aspect_number and numbers != {aspect_number}:
        # Title and item specific disagree: held under either number.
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


# The Browse search for one box number. A bare small number ("Funko Pop 7") returned mostly bundles,
# sizes, ages and film titles on the first real run (19 Dec: 1,318 of 1,800 listings refused for the
# number or the format). The "#" marker form asks for the way sellers write a box number. NOT MEASURED:
# api.ebay.com is not reachable from the build container, and eBay may treat "#" as punctuation, in
# which case this reads the same as the old query. One constant, so it is easy to change after a run.
SEARCH_QUERY_TEMPLATE = "Funko Pop #{number}"


def search_query(box_number: str) -> str:
    return SEARCH_QUERY_TEMPLATE.format(number=box_number)
