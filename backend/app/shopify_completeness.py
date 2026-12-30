from __future__ import annotations

import re
import unicodedata
from html import escape
from html.parser import HTMLParser
from typing import Any, Mapping

from .brands import brand_for_game
from .postage_profiles import is_standard_funko_pop
from .language import clean_language, parse_title_language
from .listing_names import listing_view
from .tcg_series import (
    card_series,
    game_full_name,
    game_short_name,
    rarity_long_name,
)
from .media_resolver import (
    DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR,
    FIRST_PARTY_CAPTURE,
    STOREFRONT_ALLOWED,
    physical_photo_policy,
)


CARD_CATEGORY_GID = "gid://shopify/TaxonomyCategory/ae-2-2-3-3"
CARD_CATEGORY_NAME = "Non-Sports Trading Cards"
COMIC_CATEGORY_GID = "gid://shopify/TaxonomyCategory/ae-2-2-12"
COMIC_CATEGORY_NAME = "Comic Books"
DEFAULT_THEME_TEMPLATE = "default"
BASE_COLLECTION = "Trading Cards"
SEALED_COLLECTION = "Sealed"
COMIC_COLLECTION = "Comics"
MANGA_COLLECTION = "Manga"
SEALED_PRODUCT_TYPE = "Sealed TCG Product"
# Shopify uses the SEO title as the page <title>; search results show about
# 70 characters and Shopify's admin counts 70. Publishing reads the title back
# and requires an exact match, so the title is kept within 70 and the fuller
# wording (game, series, rarity, condition) goes in the SEO description.
SEO_TITLE_MAX = 70
# Shopify Help Center: the meta description field takes up to 320 characters.
SEO_DESCRIPTION_MAX = 320
PRODUCT_TITLE_MAX = 255


def _text(value: object) -> str:
    return " ".join(str(value or "").strip().split())


# Catalogue placeholders mean "not known yet". They are never product facts,
# so storefront copy omits them instead of printing "Rarity: Unknown".
_PLACEHOLDERS = {"unknown", "n/a", "na", "none", "null", "-", "?"}


def _known(value: object) -> str:
    text = _text(value)
    return "" if text.casefold() in _PLACEHOLDERS else text


class _DescriptionParser(HTMLParser):
    """Compare HTML content without Shopify's entity/indentation rewrites."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tokens: list[tuple[Any, ...]] = []

    def handle_starttag(self, tag, attrs):
        self.tokens.append(("start", tag, tuple(sorted(attrs))))

    def handle_endtag(self, tag):
        self.tokens.append(("end", tag))

    def handle_data(self, data):
        value = _text(data)
        if value:
            self.tokens.append(("text", value))

    def handle_comment(self, data):
        self.tokens.append(("comment", data))

    def handle_decl(self, decl):
        self.tokens.append(("declaration", decl))

    def handle_pi(self, data):
        self.tokens.append(("instruction", data))


def _description_tokens(value: object) -> list[tuple[Any, ...]]:
    parser = _DescriptionParser()
    parser.feed(str(value or ""))
    parser.close()
    return parser.tokens


def _trim(value: str, limit: int) -> str:
    text = " ".join(value.strip().split())
    if len(text) <= limit:
        return text
    shortened = text[: max(1, limit - 1)].rstrip(" ,.;:-")
    return shortened + "…"


def _listing_text(builder):
    """Listing text reads the card through listing_names.listing_view (English names, 15 Dec 2026)."""
    import functools

    @functools.wraps(builder)
    def wrapped(item, *args, **kwargs):
        return builder(listing_view(item), *args, **kwargs)
    return wrapped



def _language(item: Mapping[str, Any]) -> str:
    return _known(clean_language(item.get("language") or item.get("catalogue_language")))


def _storefront_brand(game: object) -> str:
    brand = brand_for_game(_text(game))
    if brand == "Pokemon":
        return "Pokémon"
    return brand


def _condition_label(item: Mapping[str, Any]) -> str:
    grading_company = _text(item.get("grading_company"))
    grade = _text(item.get("grade"))
    if grading_company and grade:
        return f"{grading_company} {grade}"
    return _text(item.get("condition"))


def _is_sealed_product(item: Mapping[str, Any]) -> bool:
    return _text(item.get("product_type")) in {"SEALED", "COLLECTION"}


def _is_comic(item: Mapping[str, Any]) -> bool:
    return _text(item.get("product_type")) == "COMIC"


def _is_manga(item: Mapping[str, Any]) -> bool:
    return _is_comic(item) and _text(item.get("game")).casefold() == "manga"


def _book_label(item: Mapping[str, Any]) -> str:
    return "manga volume" if _is_manga(item) else "comic book"


TITLE_SEP = " – "
# Shopify allows 255; a readable address is kept far shorter than that.
HANDLE_MAX = 120
HANDLE_SHORT_ID_LENGTH = 6
LEGACY_HANDLE_PREFIX = "drop-rate-"


def _plain_name(item: Mapping[str, Any]) -> str:
    """The product name without a trailing "· EN" style language marker."""

    base, _ = parse_title_language(item.get("name"))
    return _text(base)


def _title_finish(item: Mapping[str, Any]) -> str:
    # "Normal" only says "not foil"; it is noise in a heading.
    finish = _known(item.get("variant"))
    return "" if finish.casefold() == "normal" else finish


@_listing_text
def product_title(item: Mapping[str, Any]) -> str:
    """The page heading and the product name Google reads.

    Plan 30 (12 Dec 2026): ``Name Number – Set – Language – Condition or Grade``
    with whole words ("Japanese", not "JP"). The finish is kept next to the
    number when it is not plain "Normal", because it tells printings apart.
    """

    language = _language(item)
    name = _plain_name(item)
    if _is_sealed_product(item):
        set_name = _known(item.get("set_name"))
        return _trim(TITLE_SEP.join(part for part in (
            name,
            _not_in(set_name, name),
            language,
            "Sealed" if _text(item.get("seal_status")).upper() == "SEALED" else "",
        ) if part), PRODUCT_TITLE_MAX)
    if _is_comic(item):
        return _trim(TITLE_SEP.join(part for part in (
            name,
            _known(item.get("variant")),
            language,
            _condition_label(item),
        ) if part), PRODUCT_TITLE_MAX)
    number = _not_in(_known(item.get("card_number")), name)
    finish = _not_in(_title_finish(item), name)
    parts = [
        _words(name, number, finish),
        _known(item.get("set_name")),
        language,
        _condition_label(item),
    ]
    return _trim(TITLE_SEP.join(part for part in parts if part), PRODUCT_TITLE_MAX)


def _slug(value: object) -> str:
    text = unicodedata.normalize("NFKD", _text(value))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold().replace("&", " and ").replace("'", "").replace("’", "")
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def _cut_slug(slug: str, limit: int) -> str:
    if len(slug) <= limit:
        return slug
    cut = slug[:limit]
    if "-" in cut and slug[limit:limit + 1] != "-":
        cut = cut.rsplit("-", 1)[0]
    return cut.strip("-")


def legacy_product_handle(inventory_code: object) -> str:
    """The address every listing had before Plan 30 (``drop-rate-inv-<hex>``)."""

    clean = _text(inventory_code)
    if not clean:
        raise ValueError("Inventory code is required")
    return f"{LEGACY_HANDLE_PREFIX}{clean.casefold().replace('_', '-').replace(' ', '-')}"


def handle_short_id(inventory_code: object) -> str:
    """A few characters of the inventory code, so two copies never clash."""

    code = _slug(inventory_code)
    if code.startswith("inv-"):
        code = code[4:]
    code = code.replace("-", "")
    if not code:
        raise ValueError("Inventory code is required")
    return code[:HANDLE_SHORT_ID_LENGTH]


@_listing_text
def product_handle(item: Mapping[str, Any]) -> str:
    """Readable Shopify address: ``name-number-set-language[-grade]-shortid``.

    Example: ``basil-hawkins-op07-029-prb02-one-piece-card-the-best-vol-2-japanese-0570a3``.
    Deterministic for one physical item; the short id from the inventory code
    keeps copies of the same card apart. Parts already in the name are not
    repeated. Never empty: with no usable words it is ``card-<shortid>``.
    """

    short_id = handle_short_id(item.get("inventory_code"))
    name = _slug(_plain_name(item))
    language = _slug(_language(item))
    if _is_sealed_product(item):
        parts = [name, _slug(_not_in(_known(item.get("set_name")), _plain_name(item))), language, "sealed"]
    elif _is_comic(item):
        parts = [name, _slug(_known(item.get("variant"))), language, _slug(_seo_condition(item))]
    else:
        grading_company = _known(item.get("grading_company"))
        grade = _known(item.get("grade"))
        parts = [
            name,
            _slug(_not_in(_known(item.get("card_number")), _plain_name(item))),
            _cut_slug(_slug(_known(item.get("set_name"))), 48),
            language,
            _slug(f"{grading_company} {grade}") if grading_company and grade else "",
        ]
    words: list[str] = []
    for part in parts:
        if part and part not in words:
            words.append(part)
    body = _cut_slug("-".join(words), HANDLE_MAX - len(short_id) - 1)
    return f"{body or 'card'}-{short_id}"


# Plain-English meaning of the grading words sellers pick, for buyers who do
# not know the abbreviations. Unknown words are shown as they are.
_CONDITION_WORDS = {
    "mint": "Mint: no visible wear.",
    "near mint": "Near Mint: looks unplayed, at most a tiny mark under close inspection.",
    "excellent": "Excellent: light wear such as minor edge or corner whitening.",
    "lightly played": "Lightly Played: light wear such as minor edge or corner whitening.",
    "good": "Good: visible wear on edges, corners or surface.",
    "moderately played": "Moderately Played: visible wear on edges, corners or surface.",
    "played": "Played: clear wear; still a complete card.",
    "heavily played": "Heavily Played: heavy wear; still a complete card.",
    "poor": "Poor: heavy wear or damage.",
    "damaged": "Damaged: heavy wear or damage.",
}


def condition_in_words(item: Mapping[str, Any]) -> str:
    grading_company = _known(item.get("grading_company"))
    grade = _known(item.get("grade"))
    if grading_company and grade:
        return f"Graded {grading_company} {grade}, sealed in the grader's case."
    condition = _known(item.get("condition"))
    if not condition:
        return ""
    return _CONDITION_WORDS.get(condition.casefold(), f"{condition}.")


# Graded slabs only: a slab is unique and shown with our own photo.
SINGLE_COPY_NOTE = "You are buying one physical card: this exact copy, posted from the UK."
# Ungraded singles (30 Dec 2026): usually shown with the official reference
# picture, and a pooled listing can hold several copies, so the text must not
# promise "this exact copy" beside the picture.
RAW_PICTURE_NOTE = (
    "Picture: this may be the official reference picture of the card, not a photo of the copy "
    "you will receive. The copy you receive is in the condition stated above."
)
RAW_COPY_NOTE = "You are buying one physical card in the condition stated, posted from the UK."
SEALED_NOTE = "You are buying one factory-sealed product: this exact item, posted from the UK."


@_listing_text
def product_description_html(item: Mapping[str, Any]) -> str:
    """Buyer-facing description. Plan 30: facts in plain words, no internal text.

    The inventory id lives only in the ``drop_rate.inventory_id`` metafield.
    """

    sealed = _is_sealed_product(item)
    comic = _is_comic(item)
    facts = _card_facts(item)
    rows_source = (
        [
            ("Game", facts["game_full"]),
            ("Series", facts["series"]),
            ("Set", _known(item.get("set_name"))),
            ("Language", _language(item)),
            ("Seal status", _known(item.get("seal_status")).capitalize()),
        ]
        if sealed
        else [
            ("Publisher / category", _text(item.get("game"))),
            ("Series", _text(item.get("set_name"))),
            ("Issue / volume", _text(item.get("card_number"))),
            ("Printing / cover variant", _text(item.get("variant"))),
            ("Language", _language(item)),
            ("Condition", condition_in_words(item) if _known(item.get("grading_company")) else _condition_label(item)),
        ] if comic
        else [
            ("Game", facts["game_full"]),
            ("Series", card_series(item.get("game"), _language(item), _known(item.get("set_name")))),
            ("Set", _known(item.get("set_name"))),
            ("Card number", _known(item.get("card_number"))),
            ("Rarity", rarity_long_name(item.get("game"), _known(item.get("rarity"))) if _known(item.get("rarity")) else ""),
            ("Finish", _title_finish(item)),
            ("Language", _language(item)),
            ("Condition", condition_in_words(item)),
        ]
    )
    rows = "".join(
        f"<li><strong>{escape(label)}:</strong> {escape(value)}</li>"
        for label, value in rows_source
        if value
    )
    name = escape(_plain_name(item))
    if sealed:
        lead = seo_description_lead(item)
        return (
            f"<p>{escape(lead)}</p>"
            f"<ul>{rows}</ul>"
            f"<p>{escape(SEALED_NOTE)}</p>"
        )
    if comic:
        return (
            f"<p><strong>{name}</strong>: one physical {escape(_book_label(item))}, "
            "the exact copy listed, posted from the UK.</p>"
            f"<ul>{rows}</ul>"
        )
    reference_image_note = ""
    set_name = _text(item.get("set_name")).casefold()
    name_text = _text(item.get("name")).casefold()
    if "pre-release" in set_name:
        reference_image_note = (
            "<p><strong>Image note:</strong> The official reference image may show "
            "the base artwork. The physical item is the Pre-Release printing; "
            "event/pre-release markings may differ from the reference image.</p>"
        )
    elif (
        _text(item.get("game")).casefold() == "one piece"
        and (
            "release event" in set_name
            or "promotion cards" in set_name
            or "round 1 promo" in name_text
            or "treasure campaign pack" in name_text
            or "regional" in name_text
        )
    ):
        reference_image_note = (
            "<p><strong>Image note:</strong> An official card reference image may be "
            "shown for this promotional/event printing. The physical promotional "
            "printing or event markings may differ from the reference image.</p>"
        )
    graded = _known(item.get("grading_company")) and _known(item.get("grade"))
    closing_notes = (SINGLE_COPY_NOTE,) if graded else (RAW_PICTURE_NOTE, RAW_COPY_NOTE)
    closing = "".join(f"<p>{escape(note)}</p>" for note in closing_notes)
    return (
        f"<p>{escape(seo_description_lead(item))}</p>"
        f"<ul>{rows}</ul>"
        f"{reference_image_note}"
        f"{closing}"
    )


def google_condition(item: Mapping[str, Any]) -> str:
    """Google Shopping condition: factory-sealed is new, every opened single is used.

    Google: "used" covers items whose original packaging was opened, which is
    every single pulled from a pack and every graded slab.
    """

    if _is_sealed_product(item) and _text(item.get("seal_status")).upper() == "SEALED":
        return "new"
    return "used"


@_listing_text
def google_metafields(item: Mapping[str, Any]) -> list[dict[str, str]]:
    """Product metafields Shopify's Google & YouTube channel reads."""

    return [{
        "namespace": "mm-google-shopping",
        "key": "condition",
        "type": "single_line_text_field",
        "value": google_condition(item),
    }]


def _seo_condition(item: Mapping[str, Any]) -> str:
    """Grade for slabs ("PSA 10"), else the known raw condition."""

    grading_company = _known(item.get("grading_company"))
    grade = _known(item.get("grade"))
    if grading_company and grade:
        return f"{grading_company} {grade}"
    return _known(item.get("condition"))


def _seo_finish(item: Mapping[str, Any]) -> str:
    # "Normal" only says "not foil"; shoppers never search for it.
    finish = _known(item.get("variant"))
    return "" if finish.casefold() == "normal" else finish


def _not_in(value: str, text: str) -> str:
    return "" if not value or value.casefold() in text.casefold() else value


def _card_facts(item: Mapping[str, Any]) -> dict[str, str]:
    name = _known(item.get("name"))
    game = _text(item.get("game"))
    language = _language(item)
    set_name = _known(item.get("set_name"))
    return {
        "name": name,
        "number": _not_in(_known(item.get("card_number")), name),
        "rarity": _not_in(_known(item.get("rarity")), name),
        "finish": _not_in(_seo_finish(item), name),
        "set": set_name,
        "series": _not_in(card_series(game, language, set_name), set_name),
        "game_short": game_short_name(game) if game else "",
        "game_full": game_full_name(game) if game else "",
        "language": language,
        "condition": _seo_condition(item),
    }


def _trim_words(value: str, limit: int) -> str:
    """Cut at a word boundary (only when one required part is itself too long)."""

    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    room = max(1, limit - 1)
    cut = text[:room]
    if " " in cut and text[room:room + 1] != " ":
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:-|") + "…"


def _fit_title(slots: list[tuple[int, str, str]], limit: int) -> str:
    """Fit a title from ``(priority, separator, text)`` slots in display order.

    Priority 0 is required. Optional slots are added in priority order (1 is
    most useful) only while the whole title still fits; a part that does not
    fit is dropped whole, never cut mid-word.
    """

    present = [index for index, (_, _, text) in enumerate(slots) if text]

    def render(chosen: set[int]) -> str:
        out = ""
        for index in sorted(chosen):
            _, separator, text = slots[index]
            out = f"{out}{separator}{text}" if out else text
        return out

    chosen = {index for index in present if slots[index][0] == 0}
    required = render(chosen)
    if len(required) > limit:
        return _trim_words(required, limit)
    for index in sorted(
        (index for index in present if slots[index][0] > 0),
        key=lambda index: slots[index][0],
    ):
        if len(render(chosen | {index})) <= limit:
            chosen.add(index)
    return render(chosen)


def _words(*values: str) -> str:
    return " ".join(value for value in values if value)


SEP = " | "


@_listing_text
def seo_title(item: Mapping[str, Any]) -> str:
    """Page title and (if the Google channel uses it) Google Shopping title.

    Within ``SEO_TITLE_MAX``: card name and number always; then game, grade
    (slabs), language, set, series, rarity and raw condition, each added only
    if it still fits. Google already shows the shop name, so it is not
    repeated. Fuller wording is in ``seo_description``.
    """

    language = _language(item)
    if _is_comic(item):
        return _fit_title([
            (0, "", _known(item.get("name"))),
            (1, SEP, _known(item.get("variant"))),
            (2, SEP, language),
            (3, SEP, _seo_condition(item)),
        ], SEO_TITLE_MAX)
    facts = _card_facts(item)
    if _is_sealed_product(item):
        sealed = "Sealed" if _text(item.get("seal_status")).upper() == "SEALED" else ""
        return _fit_title([
            (0, "", facts["name"]),
            (4, SEP, _not_in(facts["set"], facts["name"])),
            (5, SEP, facts["series"]),
            (1, SEP, _not_in(facts["game_short"], facts["name"])),
            (2, SEP, language),
            (3, SEP, sealed),
        ], SEO_TITLE_MAX)
    graded = bool(_known(item.get("grading_company")) and _known(item.get("grade")))
    name, number = facts["name"], facts["number"]
    if number and len(_words(name, number)) > SEO_TITLE_MAX:
        # Only a very long name is ever cut, at a word, so the number stays.
        name = _trim_words(name, max(1, SEO_TITLE_MAX - len(number) - 1))
    return _fit_title([
        (0, "", _words(name, number)),
        (6, " ", facts["rarity"]),
        (4, SEP, facts["set"]),
        (5, SEP, facts["series"]),
        (1, SEP, _not_in(facts["game_short"], facts["name"])),
        (3, SEP, language),
        (2 if graded else 7, SEP, facts["condition"]),
    ], SEO_TITLE_MAX)


def _article(text: str) -> str:
    return "an" if text[:1].casefold() in {"a", "e", "i", "o", "u"} else "a"


def _origin_phrase(facts: Mapping[str, str]) -> str:
    """"from the X set in the Y series of the Z" with unknown parts left out."""

    parts: list[str] = []
    if facts["set"]:
        # "from The World's Strongest…", never "from the The World's…".
        the = "" if facts["set"].casefold().startswith("the ") else "the "
        parts.append(f"from {the}{facts['set']} set")
    if facts["series"]:
        parts.append(f"in the {facts['series']} series")
    if facts["game_full"]:
        parts.append(f"of the {facts['game_full']}" if parts else f"for the {facts['game_full']}")
    return " ".join(parts)


def _fit_description(sentences: list[str], trailer: str) -> str:
    body = " ".join(sentence for sentence in sentences if sentence)
    with_trailer = f"{body} {trailer}".strip()
    if len(with_trailer) <= SEO_DESCRIPTION_MAX:
        return with_trailer
    return _trim(body, SEO_DESCRIPTION_MAX)


@_listing_text
def seo_description_lead(item: Mapping[str, Any]) -> str:
    """The first sentence of the SEO description: what the item is and where it is from."""

    facts = _card_facts(item)
    if _is_sealed_product(item):
        kind = f"sealed {facts['game_full']} product" if facts["game_full"] else "sealed product"
        origin = " ".join(
            part for part in (
                f"from the {facts['set']} set" if _not_in(facts["set"], facts["name"]) else "",
                f"in the {facts['series']} series" if facts["series"] else "",
            ) if part
        )
        return f"{_words(_plain_name(item), 'is a ' + kind, origin)}."
    rarity = rarity_long_name(item.get("game"), facts["rarity"]) if facts["rarity"] else ""
    kind = _words(rarity, facts["finish"])
    lead = _words(_plain_name(item), facts["number"])
    card = f"is {_article(kind)} {kind} card" if kind else "is a trading card"
    return f"{_words(lead, card, _origin_phrase(facts))}."


@_listing_text
def seo_description(item: Mapping[str, Any]) -> str:
    """Google Shopping / meta description in plain sentences.

    States game, series, set, number, rarity, finish, language and
    condition or grade, so Merchant Center can read "Game" and "Series".
    Facts come first because search engines show about 160 characters.
    """

    condition = _condition_label(item)
    language = _language(item)
    if _is_comic(item):
        details = ", ".join(part for part in (
            _text(item.get("name")), _text(item.get("variant")),
            condition, language,
        ) if part)
        return _trim(f"{details}. Individually tracked {_book_label(item)} from Drop Rate.", SEO_DESCRIPTION_MAX)
    facts = _card_facts(item)
    origin = _origin_phrase(facts)
    if _is_sealed_product(item):
        kind = f"sealed {facts['game_full']} product" if facts["game_full"] else "sealed product"
        lead = f"{facts['name']} is a {kind}"
        origin = " ".join(
            part for part in (
                f"from the {facts['set']} set" if _not_in(facts["set"], facts["name"]) else "",
                f"in the {facts['series']} series" if facts["series"] else "",
            ) if part
        )
        seal = _known(item.get("seal_status"))
        return _fit_description([
            f"{_words(lead, origin)}.",
            f"{language} language." if language else "",
            f"Seal status: {seal.capitalize()}." if seal else "",
        ], "Individually tracked sealed TCG product from Drop Rate.")
    rarity = rarity_long_name(item.get("game"), facts["rarity"]) if facts["rarity"] else ""
    kind = _words(rarity, facts["finish"])
    lead = _words(facts["name"], facts["number"])
    card = f"is {_article(kind)} {kind} card" if kind else "is a trading card"
    graded = _known(item.get("grading_company")) and _known(item.get("grade"))
    condition_text = (
        f"graded {facts['condition']}" if graded and facts["condition"]
        else f"{facts['condition']} condition" if facts["condition"] else ""
    )
    details = ", ".join(part for part in (
        f"{language} language" if language else "", condition_text,
    ) if part)
    return _fit_description([
        f"{_words(lead, card, origin)}.",
        f"{details[:1].upper()}{details[1:]}." if details else "",
    ], "Individually tracked single card from Drop Rate.")


@_listing_text
def product_tags(item: Mapping[str, Any]) -> list[str]:
    brand = brand_for_game(_text(item.get("game")))
    language = _language(item)
    condition = _condition_label(item)
    grading_company = _text(item.get("grading_company"))
    grade = _text(item.get("grade"))
    if _is_comic(item):
        values = [
            "Drop Rate", "Manga" if _is_manga(item) else "Comic Books",
            _text(item.get("game")), _text(item.get("set_name")),
            f"Language:{language}" if language else "",
            f"Condition:{condition}" if condition else "",
            f"Edition:{_text(item.get('variant'))}" if _text(item.get("variant")) else "",
            f"Grader:{grading_company}" if grading_company else "",
            f"Grade:{grade}" if grade else "",
        ]
        return list(dict.fromkeys(value for value in values if value))
    sealed = _is_sealed_product(item)
    card_kind = (
        "Sealed Product"
        if sealed
        else "Graded Card"
        if grading_company and grade
        else "Raw Card"
    )
    values = [
        "Drop Rate",
        "TCG",
        "Trading Card" if not sealed else "",
        "Sealed Product" if sealed else "",
        brand,
        _text(item.get("game")),
        _text(item.get("set_name")),
        f"Language:{language}" if language else "",
        f"Condition:{condition}" if condition and not sealed else "",
        (
            f"Rarity:{_known(item.get('rarity'))}"
            if _known(item.get("rarity")) and not sealed
            else ""
        ),
        (
            f"Variant:{_text(item.get('variant'))}"
            if _text(item.get("variant")) and not sealed
            else ""
        ),
        f"Grader:{grading_company}" if grading_company else "",
        f"Grade:{grade}" if grade else "",
        card_kind,
    ]
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        clean = _text(value)
        if not clean:
            continue
        key = clean.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(clean)
    return result


@_listing_text
def product_metafields(item: Mapping[str, Any]) -> list[dict[str, str]]:
    sealed = _is_sealed_product(item)
    if _is_comic(item):
        values = {
            "inventory_id": _text(item.get("inventory_code")),
            "catalogue_id": _text(item.get("catalogue_id")),
            "product_type": "COMIC",
            "publisher": _text(item.get("game")),
            "series": _text(item.get("set_name")),
            "issue_number": _text(item.get("card_number")),
            "edition": _text(item.get("variant")),
            "language": _language(item),
            "condition": _text(item.get("condition")),
            "grading_company": _text(item.get("grading_company")),
            "grade": _text(item.get("grade")),
        }
        return [dict(namespace="drop_rate", key=key, type="single_line_text_field", value=value)
                for key, value in values.items() if value]
    values = {
        "inventory_id": _text(item.get("inventory_code")),
        "catalogue_id": _text(item.get("catalogue_id")),
        "game": _text(item.get("game")),
        "set_name": _text(item.get("set_name")),
        "card_number": "" if sealed else _text(item.get("card_number")),
        "language": _language(item),
        "condition": "" if sealed else _text(item.get("condition")),
        "rarity": "" if sealed else _text(item.get("rarity")),
        "variant": "" if sealed else _text(item.get("variant")),
        "grading_company": "" if sealed else _text(item.get("grading_company")),
        "grade": "" if sealed else _text(item.get("grade")),
        "product_type": _text(item.get("product_type")),
        "seal_status": _text(item.get("seal_status")) if sealed else "",
    }
    return [
        {
            "namespace": "drop_rate",
            "key": key,
            "type": "single_line_text_field",
            "value": value,
        }
        for key, value in values.items()
        if value
    ]


def required_collection_titles(item: Mapping[str, Any]) -> list[str]:
    brand = _storefront_brand(item.get("game"))
    if _is_comic(item):
        result = [MANGA_COLLECTION if _is_manga(item) else COMIC_COLLECTION]
        if brand and brand != result[0]:
            result.append(brand)
        return result
    result = [SEALED_COLLECTION] if _is_sealed_product(item) else [BASE_COLLECTION]
    if brand:
        result.append(brand)
    return result


def shipping_profile_key(item: Mapping[str, Any]) -> str:
    product_type = _text(item.get("product_type"))
    if product_type == "CARD":
        if _text(item.get("grading_company")) and _text(item.get("grade")):
            return "GRADED_CARD"
        return "RAW_CARD"
    if product_type == "COMIC":
        if _text(item.get("grading_company")) and _text(item.get("grade")):
            # A slabbed book is a rigid case several times the weight of the
            # book: it never goes in the raw comic's or manga's packaging.
            return "GRADED_COMIC"
        return "MANGA_BOOK" if _is_manga(item) else "COMIC_BOOK"
    if product_type == "FIGURE" and is_standard_funko_pop(item.get("figure_details")):
        # Only the standard boxed Pop has a packaging standard. Larger
        # figures stay unsupported until they have their own.
        return "FUNKO_POP_BOX"
    if product_type in {"SEALED", "COLLECTION"}:
        catalogue_key = _text(item.get("catalogue_id")).replace("-", "").upper()
        if (
            len(catalogue_key) == 32
            and all(char in "0123456789ABCDEF" for char in catalogue_key)
        ):
            # Sealed formats vary too widely for one generic weight. Keep the
            # shipping profile owner-scoped, but key it to the canonical product
            # so copies of the same exact sealed SKU share verified dimensions
            # and weight without leaking those values across unrelated products.
            return f"SEALED_{catalogue_key}"
        return "UNSUPPORTED_SEALED_PRODUCT_ID"
    return f"UNSUPPORTED_{product_type or 'PRODUCT'}"


def normalise_shipping_profile(
    profile: Mapping[str, Any] | None,
    *,
    expected_key: str,
) -> dict[str, Any] | None:
    if not isinstance(profile, Mapping):
        return None
    if not bool(profile.get("active")):
        return None
    key = _text(profile.get("profile_key"))
    if key != expected_key:
        return None
    try:
        weight_value = float(profile.get("weight_value"))
    except (TypeError, ValueError):
        return None
    weight_unit = _text(profile.get("weight_unit"))
    if weight_value <= 0 or weight_unit not in {
        "GRAMS", "KILOGRAMS", "OUNCES", "POUNDS"
    }:
        return None
    return {
        "profileKey": key,
        "label": _text(profile.get("label")),
        "weight": {
            "value": weight_value,
            "unit": weight_unit,
        },
        "shippingPackageId": _text(profile.get("shipping_package_gid")) or None,
    }


def media_policy(
    item: Mapping[str, Any],
    *,
    threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR,
) -> str:
    return str(
        physical_photo_policy(item, threshold_minor=threshold_minor)["mediaPolicy"]
    )


def media_completeness(
    media_policy_name: str,
    assets: list[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compatibility completeness helper with fail-closed rights-tier rules.

    Production Shopify resolution uses media_resolver.resolve_storefront_media
    because exact language/variant validation requires the inventory item.
    """

    ready_assets = [
        asset
        for asset in assets
        if _text(asset.get("approval_status")) == "APPROVED"
        and _text(asset.get("rights_status")) == "VERIFIED"
        and _text(asset.get("source_status") or "ACTIVE") == "ACTIVE"
        and not asset.get("revoked_at")
        and _text(asset.get("shopify_file_status")) == "READY"
        and _text(asset.get("media_kind") or "IMAGE") == "IMAGE"
        and _text(asset.get("shopify_file_gid"))
    ]

    blockers: list[str] = []
    if media_policy_name == "PHYSICAL_ITEM_REQUIRED":
        selected = [
            asset
            for asset in ready_assets
            if _text(asset.get("scope")) == "INVENTORY_ITEM"
            and _text(asset.get("rights_tier")) == FIRST_PARTY_CAPTURE
        ]
        sides = {_text(asset.get("side")) for asset in selected}
        if "FRONT" not in sides:
            blockers.append("approved first-party physical front image")
        if "BACK" not in sides:
            blockers.append("approved first-party physical back image")
        contexts = {
            _text(asset.get("capture_context"))
            for asset in selected
            if _text(asset.get("side")) in {"FRONT", "BACK"}
        }
        if "" in contexts or not contexts:
            blockers.append("capture context for physical-item media")
    else:
        first_party = [
            asset
            for asset in ready_assets
            if _text(asset.get("scope")) == "INVENTORY_ITEM"
            and _text(asset.get("rights_tier")) == FIRST_PARTY_CAPTURE
        ]
        canonical = [
            asset
            for asset in ready_assets
            if _text(asset.get("scope")) == "CANONICAL_CARD"
            and _text(asset.get("rights_tier")) == STOREFRONT_ALLOWED
        ]
        first_party_sides = {_text(asset.get("side")) for asset in first_party}
        if "FRONT" in first_party_sides:
            selected = first_party
        else:
            selected = canonical
            canonical_sides = {_text(asset.get("side")) for asset in canonical}
            if "FRONT" not in canonical_sides:
                blockers.append("exact storefront-allowed canonical front image")

    file_ids = [
        _text(asset.get("shopify_file_gid"))
        for asset in selected
        if _text(asset.get("shopify_file_gid"))
    ]
    return {
        "complete": not blockers,
        "blockers": list(dict.fromkeys(blockers)),
        "approvedMediaCount": len(selected),
        "shopifyFileIds": list(dict.fromkeys(file_ids)),
        "mediaPolicy": media_policy_name,
    }


def verify_remote_product(
    plan: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    *,
    expected_price: str,
    expected_sku: str,
    expected_collection_titles: set[str],
    expected_media_file_ids: set[str],
    expected_quantity: int,
    expected_status: str,
    expected_shipping_spec: Mapping[str, Any],
) -> dict[str, Any]:
    blockers: list[str] = []

    expected_template = _text(plan.get("template"))
    actual_template = _text(snapshot.get("templateSuffix")) or DEFAULT_THEME_TEMPLATE

    checks = {
        "title": (_text(snapshot.get("title")), _text(plan.get("title"))),
        "description": (
            _description_tokens(snapshot.get("descriptionHtml")),
            _description_tokens(plan.get("descriptionHtml")),
        ),
        "vendor": (_text(snapshot.get("vendor")), _text(plan.get("vendor"))),
        "product type": (
            _text(snapshot.get("productType")),
            _text(plan.get("productType")),
        ),
        "theme template": (actual_template, expected_template),
    }
    for label, (actual, expected) in checks.items():
        if actual != expected:
            blockers.append(f"remote {label}")

    category = snapshot.get("category")
    actual_category = (
        _text(category.get("id")) if isinstance(category, Mapping) else ""
    )
    if actual_category != _text(plan.get("category")):
        blockers.append("remote category")

    actual_tags = {_text(tag) for tag in snapshot.get("tags", []) if _text(tag)}
    expected_tags = {_text(tag) for tag in plan.get("tags", []) if _text(tag)}
    if actual_tags != expected_tags:
        blockers.append("remote tags")

    actual_seo = snapshot.get("seo")
    expected_seo = plan.get("seo")
    if not isinstance(actual_seo, Mapping) or not isinstance(expected_seo, Mapping):
        blockers.append("remote SEO")
    else:
        if _text(actual_seo.get("title")) != _text(expected_seo.get("title")):
            blockers.append("remote SEO title")
        if _text(actual_seo.get("description")) != _text(
            expected_seo.get("description")
        ):
            blockers.append("remote SEO description")

    metafields = snapshot.get("metafields")
    nodes = metafields.get("nodes") if isinstance(metafields, Mapping) else None
    actual_metafields = {
        _text(node.get("key")): _text(node.get("value"))
        for node in nodes or []
        if isinstance(node, Mapping)
    }
    expected_metafields = {
        _text(row.get("key")): _text(row.get("value"))
        for row in plan.get("metafields", [])
        if isinstance(row, Mapping)
    }
    for key, value in expected_metafields.items():
        if actual_metafields.get(key) != value:
            blockers.append(f"remote metafield: {key}")

    collections = snapshot.get("collections")
    collection_nodes = (
        collections.get("nodes") if isinstance(collections, Mapping) else None
    )
    actual_collections = {
        _text(node.get("title"))
        for node in collection_nodes or []
        if isinstance(node, Mapping) and _text(node.get("title"))
    }
    if not expected_collection_titles.issubset(actual_collections):
        blockers.append("remote collections")

    variants = snapshot.get("variants")
    variant_nodes = variants.get("nodes") if isinstance(variants, Mapping) else None
    if (
        not isinstance(variant_nodes, list)
        or len(variant_nodes) != 1
        or not isinstance(variant_nodes[0], Mapping)
    ):
        blockers.append("remote single variant")
    else:
        variant = variant_nodes[0]
        if _text(variant.get("price")) != expected_price:
            blockers.append("remote price")
        if _text(variant.get("inventoryPolicy")) != "DENY":
            blockers.append("remote oversell protection")
        try:
            inventory_quantity = int(variant.get("inventoryQuantity"))
        except (TypeError, ValueError):
            inventory_quantity = -1
        if inventory_quantity != expected_quantity:
            blockers.append("remote inventory quantity")
        inventory_item = variant.get("inventoryItem")
        if not isinstance(inventory_item, Mapping):
            blockers.append("remote inventory item")
        else:
            if _text(inventory_item.get("sku")) != expected_sku:
                blockers.append("remote SKU")
            if inventory_item.get("tracked") is not True:
                blockers.append("remote inventory tracking")
            if inventory_item.get("requiresShipping") is not True:
                blockers.append("remote shipping requirement")

            measurement = inventory_item.get("measurement")
            weight = (
                measurement.get("weight")
                if isinstance(measurement, Mapping)
                else None
            )
            expected_weight = expected_shipping_spec.get("weight")
            if not isinstance(weight, Mapping) or not isinstance(
                expected_weight, Mapping
            ):
                blockers.append("remote shipping weight")
            else:
                try:
                    actual_weight_value = float(weight.get("value"))
                    expected_weight_value = float(expected_weight.get("value"))
                except (TypeError, ValueError):
                    blockers.append("remote shipping weight")
                else:
                    if abs(actual_weight_value - expected_weight_value) > 0.000001:
                        blockers.append("remote shipping weight")
                if _text(weight.get("unit")) != _text(expected_weight.get("unit")):
                    blockers.append("remote shipping weight unit")

    media = snapshot.get("media")
    media_nodes = media.get("nodes") if isinstance(media, Mapping) else None
    actual_media_ids = {
        _text(node.get("id"))
        for node in media_nodes or []
        if isinstance(node, Mapping) and _text(node.get("id"))
    }
    # The approved selection is the entire storefront gallery. An extra file
    # may be stale, unrelated or off-brand even when the correct image is there.
    if actual_media_ids != expected_media_file_ids:
        blockers.append("remote media")

    if _text(snapshot.get("status")) != expected_status:
        blockers.append(f"remote status: {expected_status}")

    unique = list(dict.fromkeys(blockers))
    return {"complete": not unique, "blockers": unique}


@_listing_text
def build_shopify_product_plan(
    item: Mapping[str, Any],
    *,
    physical_photo_threshold_minor: int = DEFAULT_PHYSICAL_PHOTO_THRESHOLD_MINOR,
) -> dict[str, Any]:
    product_type = _text(item.get("product_type"))
    sealed = _is_sealed_product(item)
    category_id = (COMIC_CATEGORY_GID if _is_comic(item) else
                   CARD_CATEGORY_GID if product_type == "CARD" or sealed else None)
    vendor = _storefront_brand(item.get("game"))
    return {
        "title": product_title(item),
        "descriptionHtml": product_description_html(item),
        "category": category_id,
        "categoryName": (COMIC_CATEGORY_NAME if _is_comic(item) else
                         CARD_CATEGORY_NAME if category_id else None),
        "vendor": vendor,
        "productType": (
            "Trading Card"
            if product_type == "CARD"
            else SEALED_PRODUCT_TYPE
            if sealed
            else "Manga" if _is_manga(item)
            else "Comic Book" if _is_comic(item)
            else product_type
        ),
        "tags": product_tags(item),
        "seo": {
            "title": seo_title(item),
            "description": seo_description(item),
        },
        "template": DEFAULT_THEME_TEMPLATE,
        "requiredCollections": required_collection_titles(item),
        "metafields": product_metafields(item),
        # Written with the product, not compared by verify_remote_product
        # (which reads the drop_rate namespace only).
        "googleMetafields": google_metafields(item),
        "mediaPolicy": media_policy(
            item,
            threshold_minor=physical_photo_threshold_minor,
        ),
        "shippingProfileKey": shipping_profile_key(item),
        "requiresShipping": True,
        "inventoryTracked": True,
        "inventoryPolicy": "DENY",
        "statusBeforePublish": "DRAFT",
        "statusAfterPublish": "ACTIVE",
    }


def product_create_input(plan: Mapping[str, Any], *, handle: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "title": plan["title"],
        "descriptionHtml": plan["descriptionHtml"],
        "handle": handle,
        "status": plan["statusBeforePublish"],
        "vendor": plan["vendor"],
        "productType": plan["productType"],
        "tags": plan["tags"],
        "seo": plan["seo"],
        "metafields": [*plan["metafields"], *plan.get("googleMetafields", [])],
    }
    if plan.get("category"):
        payload["category"] = plan["category"]
    # Shopify's default product template is represented by no templateSuffix.
    # The plan still records "default" so completeness is explicit/auditable.
    return payload


def product_completeness(
    plan: Mapping[str, Any],
    *,
    store_price_minor: int | None,
    inventory_code: str | None,
    approved_media_count: int,
    existing_collection_titles: set[str],
    publication_configured: bool,
    location_configured: bool,
    shipping_profile: Mapping[str, Any] | None,
    media_blockers: list[str] | None = None,
) -> dict[str, Any]:
    blockers: list[str] = []

    required_text = {
        "title": plan.get("title"),
        "description": plan.get("descriptionHtml"),
        "category": plan.get("category"),
        "vendor": plan.get("vendor"),
        "product type": plan.get("productType"),
        "SEO title": (plan.get("seo") or {}).get("title"),
        "SEO description": (plan.get("seo") or {}).get("description"),
        "theme template": plan.get("template"),
    }
    for label, value in required_text.items():
        if not _text(value):
            blockers.append(label)

    if store_price_minor is None or store_price_minor < 0:
        blockers.append("price")
    if not _text(inventory_code):
        blockers.append("SKU / Inventory ID")
    if not plan.get("inventoryTracked"):
        blockers.append("inventory tracking")
    if not plan.get("requiresShipping"):
        blockers.append("shipping requirement")

    shipping_key = _text(plan.get("shippingProfileKey"))
    shipping_spec = normalise_shipping_profile(
        shipping_profile,
        expected_key=shipping_key,
    )
    if shipping_key.startswith("UNSUPPORTED_"):
        blockers.append(f"supported shipping profile mapping: {shipping_key}")
    elif shipping_spec is None:
        blockers.append(f"shipping profile: {shipping_key}")
    if plan.get("inventoryPolicy") != "DENY":
        blockers.append("oversell protection")
    if not plan.get("metafields"):
        blockers.append("product metafields")
    if not plan.get("tags"):
        blockers.append("tags")

    required_collections = {
        _text(value) for value in plan.get("requiredCollections", []) if _text(value)
    }
    missing_collections = sorted(required_collections - existing_collection_titles)
    if missing_collections:
        blockers.extend(f"collection: {name}" for name in missing_collections)

    if media_blockers:
        blockers.extend(media_blockers)
    elif approved_media_count <= 0:
        blockers.append("approved media")
    if not publication_configured:
        blockers.append("Shopify publication")
    if not location_configured:
        blockers.append("Shopify inventory location")

    unique_blockers = list(dict.fromkeys(blockers))
    return {
        "complete": not unique_blockers,
        "blockers": unique_blockers,
        "requiredCollections": sorted(required_collections),
        "missingCollections": missing_collections,
        "approvedMediaCount": approved_media_count,
        "mediaPolicy": plan.get("mediaPolicy"),
        "shippingProfileKey": shipping_key,
        "shippingSpec": shipping_spec,
    }
