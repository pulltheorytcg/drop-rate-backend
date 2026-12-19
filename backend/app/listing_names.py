"""English card and set names for listing text (owner decision 15 Dec 2026: "Yes, English titles").

Every builder of customer-facing listing text (Shopify title, handle, description, tags, SEO text and
metafields in ``shopify_completeness``; the eBay and Whatnot titles, descriptions and eBay aspects)
reads the card through ``listing_view``. It shows the English card name and a seller-readable English
set name whenever an exact one exists, and changes nothing else: the language is still stated by
every builder from the copy's own language (a Japanese card reads "Eevee 078/066 Holofoil – Crimson
Haze – Japanese – PSA 10", never as an English card; CLAUDE.md §9).

Where each English name comes from, in order, exact identity only (never a translation or a guess):

1. the catalogue row's own text when it is already English (no Japanese script);
2. the row's verified library printing (``library``, read by ``LIBRARY_SQL``):
   * One Piece / Fusion World: the English record with the SAME printing id in any library, when
     the libraries give exactly one name (card_pages, 14 Dec); else the English twin by number
     (reference_asking_estimator.english_twin, the eBay asking code's rule: every English record
     with the same number agrees on one name; its release title only from the card's own release);
   * Japanese Pokémon: card_pages.japanese_pokemon_name (PokeAPI species table and the official
     trainer-owner names); the set from card_pages.JP_POKEMON_SET_NAMES (TCGdex set id); the number
     in its printed form (card_pages.printed_number: "078/066", not the library's "078/66");
3. the English display text stored for that library printing (english_display, 19 Dec 2026; attached
   as ``library["display"]`` by english_display.attach_listing_text when TCG_ENGLISH_DISPLAY_ENABLED
   is on): exact sources first there too, then the reviewed translation table (the owner approved
   translation on 19 Dec: "That should be 100%"). A display row only counts while it was read from the
   library's current text, and a bare set-and-number label (``UNIDENTIFIED_SET_AND_NUMBER``) never
   becomes a listing title (basis ``ENGLISH_DISPLAY_TEXT``);
4. otherwise the stored text is kept and ``listing_names`` says so (basis ``KEPT_NO_EXACT_ENGLISH``).

Set wording: an official shouted Bandai title ("BOOSTER PACK -WISH FOR SHENRON- [FB07]") reads as its
title in words ("Wish for Shenron"), by card_pages.set_title (the card pages' rule) without the code
(the listing title already carries the card number). Any other set name is unchanged.

Printing: a row linked to a parallel printing (``_p1``, ``_p2`` ...) says so when its name does not:
"(Parallel)" for ``_p1`` (the wording on existing listings), "(Parallel 2)" for ``_p2``; a reprint
(``_r1``) "(Reprint)". Never added twice (unlinked_stock_links.read_name reads the existing markers).

Nothing here writes anywhere or calls Shopify; a live listing changes only when it is next created,
relisted or deliberately re-synced.
"""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Mapping

RULE = "ENGLISH_LISTING_NAMES_20261215"
LEGACY = "CATALOGUE_AS_STORED"  # item["listing_rule"] = LEGACY: today's text, for the founder report

_JAPANESE = re.compile(r"[　-ヿ㐀-鿿＀-￯]")
_LATIN = re.compile(r"[A-Za-z]")
_SUFFIX = re.compile(r"_([pr])(\d+)$")

# The row's one verified library printing (no finish key), with what the English lookups need.
# ``p`` is the catalogue_products alias of the calling query. Null when the row has no such link or
# more than one.
LIBRARY_SQL = """(select jsonb_build_object(
    'provider', rc.provider, 'system_code', rc.system_code, 'language', rc.language,
    'provider_id', rc.provider_id, 'name', rc.name, 'card_number', rc.card_number, 'set_id', rc.set_id,
    'set_name', rs.name,
    'english_same_id', case when rc.language <> 'English' and rc.system_code <> 'POKEMON_TCG' then (
        select jsonb_agg(distinct en.name)
          from (select distinct provider from tcg.reference_sets
                 where system_code = rc.system_code and language = 'English') pv
          join tcg.reference_cards en on en.provider = pv.provider and en.system_code = rc.system_code
           and en.language = 'English' and en.provider_id = rc.provider_id) end,
    'english_twins', case when rc.language <> 'English'
        and rc.system_code in ('ONE_PIECE_CARD_GAME','DRAGON_BALL_SUPER_FUSION_WORLD') then (
        select jsonb_agg(distinct jsonb_build_object('name', e.name, 'set_name', es.name))
          from tcg.reference_cards e
          join tcg.reference_sets es using (provider, system_code, language, set_id)
         where e.system_code = rc.system_code and e.language = 'English'
           and e.number_key = rc.number_key and e.card_number = rc.card_number) end)
  from tcg.provider_catalogue_mappings m
  join tcg.reference_cards rc on (rc.provider, rc.system_code, rc.language, rc.provider_id)
     = (m.source_provider, m.system_code, m.provider_language, m.provider_id)
  left join tcg.reference_sets rs on (rs.provider, rs.system_code, rs.language, rs.set_id)
     = (rc.provider, rc.system_code, rc.language, rc.set_id)
 where m.catalogue_id = p.id and m.provider_entity_type = 'CARD_PRINTING' and m.match_status = 'VERIFIED'
   and m.provider_variant_key = ''
   and (select count(*) from tcg.provider_catalogue_mappings m2
         where m2.catalogue_id = p.id and m2.provider_entity_type = 'CARD_PRINTING'
           and m2.match_status = 'VERIFIED' and m2.provider_variant_key = '') = 1)"""
LIBRARY_COLUMN = LIBRARY_SQL + " as library"


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def is_english_text(value: object) -> bool:
    text = unicodedata.normalize("NFKC", _text(value))
    return bool(text) and bool(_LATIN.search(text)) and not _JAPANESE.search(text)


def _library(item: Mapping[str, Any]) -> dict[str, Any] | None:
    value = item.get("library")
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return dict(value) if isinstance(value, Mapping) else None


def _as_list(value: object) -> list:
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return list(value) if isinstance(value, list) else []


def readable_set_name(name: object) -> str:
    """"Wish for Shenron" for "BOOSTER PACK -WISH FOR SHENRON- [FB07]" and for "WISH FOR SHENRON";
    any set name that is not an all-capitals official title is returned unchanged."""
    from .card_pages import set_code, set_title

    text = _text(name)
    letters = re.sub(r"[^A-Za-z]", "", text)
    if not letters or not letters.isupper() or _JAPANESE.search(text):
        return text
    code = set_code(text)
    title = set_title(text)
    if code and title.endswith(f" ({code})"):
        title = title[: -len(code) - 3]
    return _text(title) or text


def printing_marker(provider_id: object, name: object, card_number: object) -> str:
    """"(Parallel)" / "(Parallel 2)" / "(Reprint)" when the printing is one and the name does not say so."""
    from .unlinked_stock_links import read_name

    match = _SUFFIX.search(_text(provider_id))
    if not match:
        return ""
    _, treatment, _ = read_name(name, card_number)
    if match.group(1) == "p":
        if treatment == "PARALLEL" or re.search(r"\b(parallel|alternate art|alt art)\b", _text(name), re.I):
            return ""
        return "(Parallel)" if match.group(2) == "1" else f"(Parallel {match.group(2)})"
    if treatment == "REPRINT" or re.search(r"\breprint\b", _text(name), re.I):
        return ""
    return "(Reprint)"


def _display(library: Mapping[str, Any], field: str, source: str, current: str) -> str | None:
    """The attached English display word for ``field`` while it was read from the library's current text."""
    display = library.get("display")
    if not isinstance(display, Mapping):
        return None
    value = _text(display.get(field))
    if (not value or not is_english_text(value) or display.get(source) != library.get(current)
            or (field == "name_en" and display.get("name_basis") == "UNIDENTIFIED_SET_AND_NUMBER")):
        return None
    return value


def english_names(item: Mapping[str, Any]) -> dict[str, Any]:
    """{name, set_name, card_number, name_basis, set_basis, number_basis} for listing text. Pure."""
    from .card_pages import JP_POKEMON_SET_NAMES, english_set_name, japanese_pokemon_name, printed_number
    from .reference_asking_estimator import english_twin

    name, set_name, number = _text(item.get("name")), _text(item.get("set_name")), _text(item.get("card_number"))
    out = {"name": name, "set_name": set_name, "card_number": number, "name_basis": "CATALOGUE_ROW",
           "set_basis": "CATALOGUE_ROW", "number_basis": "CATALOGUE_ROW"}
    library = _library(item)
    lib_language = _text((library or {}).get("language"))
    system = _text((library or {}).get("system_code"))
    exact = library is not None and lib_language and lib_language != "English"

    if not is_english_text(name) and name:
        english = None
        if exact and system == "POKEMON_TCG":
            english = japanese_pokemon_name({"name": library.get("name"), "provider": library.get("provider"),
                                             "provider_id": library.get("provider_id")}, {})
            basis = "POKEMON_SPECIES_TABLE"
        elif exact:
            same_id = {_text(n) for n in _as_list(library.get("english_same_id")) if is_english_text(n)}
            if len(same_id) == 1:
                english, basis = next(iter(same_id)), "LIBRARY_SAME_PRINTING_ID"
            else:
                english, _ = english_twin({**library, "english_twins": _as_list(library.get("english_twins"))})
                basis = "LIBRARY_ENGLISH_TWIN_BY_NUMBER"
        if english and is_english_text(english):
            out.update(name=_text(english), name_basis=basis)
        elif exact and _display(library, "name_en", "source_name", "name"):
            out.update(name=_display(library, "name_en", "source_name", "name"), name_basis="ENGLISH_DISPLAY_TEXT")
        else:
            out["name_basis"] = "KEPT_NO_EXACT_ENGLISH"
    if library is not None and is_english_text(out["name"]):
        marker = printing_marker(library.get("provider_id"), out["name"], number)
        if marker:
            out["name"] = f'{out["name"]} {marker}'
            out["name_basis"] += "+PRINTING_MARKER"

    if set_name and not is_english_text(set_name):
        english_set = None
        if exact and system == "POKEMON_TCG":
            english_set, basis = JP_POKEMON_SET_NAMES.get(_text(library.get("set_id"))), "JP_POKEMON_SET_TABLE"
        elif exact:
            _, titles = english_twin({**library, "english_twins": _as_list(library.get("english_twins"))})
            if len(titles) == 1:
                english_set, basis = readable_set_name(titles[0]), "LIBRARY_ENGLISH_TWIN_RELEASE"
            else:
                words = english_set_name(set_name)
                if is_english_text(words):
                    english_set, basis = words, "BANDAI_JAPANESE_PRODUCT_WORDS"
        if english_set and is_english_text(english_set):
            out.update(set_name=english_set, set_basis=basis)
        elif exact and _display(library, "set_name_en", "set_source_name", "set_name"):
            out.update(set_name=_display(library, "set_name_en", "set_source_name", "set_name"),
                       set_basis="ENGLISH_DISPLAY_TEXT")
        else:
            out["set_basis"] = "KEPT_NO_EXACT_ENGLISH"
    elif set_name:
        readable = readable_set_name(set_name)
        if readable != set_name:
            out.update(set_name=readable, set_basis="OFFICIAL_TITLE_IN_WORDS")

    if exact and system == "POKEMON_TCG":
        printed = printed_number(number)
        if printed != number:
            out.update(card_number=printed, number_basis="PRINTED_JAPANESE_NUMBER")
    return out


def listing_view(item: Mapping[str, Any]) -> Mapping[str, Any]:
    """The item as listing text shows it (cards only). Idempotent; LEGACY items are returned unchanged."""
    if (not isinstance(item, Mapping) or item.get("listing_rule") in (LEGACY, RULE)
            or _text(item.get("product_type")) != "CARD"):
        return item
    names = english_names(item)
    view = dict(item)
    view.update(name=names["name"], set_name=names["set_name"], card_number=names["card_number"],
                catalogue_name=item.get("name"), catalogue_set_name=item.get("set_name"),
                catalogue_card_number=item.get("card_number"), listing_rule=RULE,
                listing_names={k: v for k, v in names.items() if k.endswith("_basis")})
    return view


def legacy(item: Mapping[str, Any]) -> dict[str, Any]:
    """The item as builders read it before 15 Dec (for the founder blast-radius report)."""
    return {**dict(item), "listing_rule": LEGACY}
