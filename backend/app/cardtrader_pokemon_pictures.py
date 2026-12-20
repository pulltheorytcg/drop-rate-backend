"""Blank Pokémon reference pictures from reviewed CardTrader expansions.

The TCGCSV fill (``tcgcsv_pokemon_artwork``) cannot match what is left blank:
TCGplayer puts Poké Ball / Master Ball variants and both halves of a trainer
kit under one number. CardTrader keeps those in separate expansions, and its
Japanese expansions carry the Japanese print's own picture. CardTrader
blueprint pictures are already an accepted reference source for TCGdex
Pokémon (``cardtrader_reference_artwork``, the mirror policy of
20261030142942); this module only adds a reviewed way to reach more of them.

A picture is written only when all of this holds:

* our set is tied to one CardTrader expansion by the reviewed table
  ``SET_EXPANSIONS`` (id, code and name checked against the live expansion
  list on 19 Dec 2026). A changed id, code or name, or a changed set name or
  release date on our side, skips the set;
* same language: CardTrader states the print languages a blueprint is sold
  in. A Japanese printing takes a picture only from a blueprint whose
  language defaults to Japanese and never offers English, inside an expansion
  with no English blueprint. An English printing takes one only from a
  blueprint whose language defaults to English. A blueprint that does not
  state its languages supplies nothing (CLAUDE.md section 9);
* same number: the printed number (and the printed total, when both sides
  state it) is the single candidate on both sides. Every single-card
  blueprint and every one of our printings takes part in collisions;
* same name: the names must agree. A Japanese name counts only when it can
  be checked: a Pokémon translated with the PokeAPI species table, a basic
  Energy, or a name our source already holds in English. A trainer card whose
  Japanese name cannot be checked stays blank and is counted;
* the picture address is CardTrader's own blueprint path for that blueprint
  id, and the picture downloads before anything is written;
* blank rows only (SQL guard), with ``evidence.image_reference`` provenance
  (scope REFERENCE_ONLY_NOT_APPROVED_MEDIA) and a ``tcg.reference_sync_runs``
  receipt. Reference art only: never approved store or listing media.

Source terms relied on: https://static.cardtrader.com/en/pages/terms-of-service
and the API reference https://www.cardtrader.com/en/docs/api/full/reference
(see docs/CARDTRADER_MEDIA.md and docs/CARDTRADER_REFERENCE_COVERAGE_PROBE.md).
No price, offer or marketplace listing is read.

``TCG_CARDTRADER_POKEMON_PICTURES_ENABLED`` defaults to false and gates every
write and every CardTrader request of the daily pass; the dry run writes
nothing. One pass per 24 hours by its own receipt, at most one expansion list
plus one export per mapped set that still has a blank (about 25 requests).

Picture size (20 Dec 2026, plain fix): CardTrader's export gives each
blueprint a 180-pixel ``preview_`` thumbnail as ``image_url`` and the full
upload (600 to 870 pixels for modern cards) under ``image.url``, in the same
blueprint folder. A new picture is the full upload when it downloads and
passes the display check, otherwise the thumbnail as before.
``upgrade_preview_pictures`` swaps thumbnails already stored for the full
upload of the same blueprint (``TCG_CARDTRADER_PICTURE_FULL_SIZE_ENABLED``,
default off; bounded, resumable, dry run by default).

Second pass rules (20 Dec 2026), only with
``TCG_CARDTRADER_POKEMON_PICTURES_V2_ENABLED`` (default off):

* verified numbering: a Japanese trainer whose name cannot be checked by
  machine is accepted on its exact, unique number when the expansion's
  numbering is proven by the cards we can check (at least
  ``NUMBERING_MIN_COMPARED`` compared, at most 5% disagreeing);
* reviewed Japanese-only expansions (``V2_OPTIONS``): CardTrader states no
  print language for some vintage Japanese-only sets; there a blueprint with
  no stated language counts as Japanese, but only while no blueprint in the
  expansion offers English;
* reviewed sets whose total our source states wrongly (SM7a prints /060, our
  source says /50) compare the number without the total;
* two of our sets may share one CardTrader expansion when each is held to its
  own printed total (the EX trainer kit halves filed inside the XY kit
  expansions: x/10 and x/30).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .access_control import require_platform_admin
from .database_capacity import operator_bulk_hold_requested
from .db import user_connection
from .pokemon_japanese_names import english_pokemon_name
from .recognition_images import reference_image_bytes
from .tcgcsv_pokemon_artwork import name_key, number_key, variant_free

SOURCE = "CARDTRADER_BLUEPRINT_EXPORT"
JOB = "cardtrader_pokemon_pictures"
VERIFICATION = "CARDTRADER_REVIEWED_EXPANSION_EXACT_REFERENCE_IMAGE_V1"
SCOPE = "REFERENCE_ONLY_NOT_APPROVED_MEDIA"
ENABLED_FLAG = "TCG_CARDTRADER_POKEMON_PICTURES_ENABLED"
V2_FLAG = "TCG_CARDTRADER_POKEMON_PICTURES_V2_ENABLED"
FULL_SIZE_FLAG = "TCG_CARDTRADER_PICTURE_FULL_SIZE_ENABLED"
FULL_SIZE_JOB = "cardtrader_picture_full_size"
FULL_SIZE_DAILY_LIMIT = 300
FULL_SIZE_TIMEOUT_SECONDS = 900
NUMBERING_MIN_COMPARED = 8
NUMBERING_MAX_DISAGREE_SHARE = 0.05
TERMS_URL = "https://static.cardtrader.com/en/pages/terms-of-service"
GAME_ID = 5            # CardTrader "Pokémon"
SINGLES_CATEGORY = 73  # CardTrader "Pokémon Singles"
MAX_BLUEPRINTS = 10_000
MAX_VERIFICATIONS = 600
MAX_IMAGE_BYTES = 2_000_000
REQUEST_PAUSE_SECONDS = 0.4
DAILY_TIMEOUT_SECONDS = 1200
log = logging.getLogger(__name__)


class SourceError(ValueError):
    pass


def _flag(name) -> bool:
    return os.getenv(name, "false").strip().lower() in {"1", "true", "yes"}


def enabled() -> bool:
    return _flag(ENABLED_FLAG)


def v2_enabled() -> bool:
    return _flag(V2_FLAG)


def full_size_enabled() -> bool:
    return _flag(FULL_SIZE_FLAG)


@dataclass(frozen=True)
class SetExpansion:
    language: str
    set_id: str
    set_name: str
    set_release: str
    expansion_id: int
    expansion_code: str
    expansion_name: str
    note: str = ""
    # Second pass rules (V2_FLAG only; see the module text).
    total: str = ""              # only printings and blueprints with this printed total
    compare_total: bool = True   # False: our source's total is known wrong for this set
    japanese_only: bool = False  # reviewed: the expansion was only ever printed in Japanese
    verified_numbering: bool = False


def _jp(*values, **extra):
    return SetExpansion("Japanese", *values, **extra)


def _en(*values, **extra):
    return SetExpansion("English", *values, **extra)


# Reviewed 19 Dec 2026 against GET /expansions (game 5) and tcg.reference_sets.
# One set to one expansion. Only sets with a printed number on both sides are
# listed; the notes say why the others are not.
SET_EXPANSIONS: tuple[SetExpansion, ...] = (
    _jp("SV11B", "ブラックボルト", "2025-06-06", 4188, "sv11b", "Black Bolt | sv11B",
        note="the English set is the separate expansion 4195 'Black Bolt'; ball reverse holos are 4223/4406"),
    _jp("SV11W", "ホワイトフレア", "2025-06-06", 4189, "sv11w", "White Flare | sv11W",
        note="the English set is the separate expansion 4196 'White Flare'"),
    _jp("SM1p", "サン＆ムーン", "2017-01-27", 3904, "sm1plus", "Strength Expansion Pack Sun & Moon"),
    _jp("SM4S", "覚醒の勇者", "2017-09-15", 2062, "sm4s", "Awakened Heroes"),
    _jp("SM5p", "ウルトラフォース", "2018-01-19", 3976, "sm5plus", "Ultra Force"),
    _jp("SM7a", "迅雷スパーク", "2018-08-03", 3796, "sm7a", "Thunderclap Spark"),
    _jp("SM12", "オルタージェネシス", "2019-09-06", 2073, "sm12", "Alter Genesis"),
    _jp("SM12a", "TAG TEAM GX タッグオールスターズ", "2019-10-04", 3444, "sm12a", "Tag Team GX: Tag All Stars"),
    _jp("S8b", "VMAXクライマックス", "2021-12-03", 2917, "s8b", "VMAX Climax"),
    _jp("SV-P", "スカーレット&バイオレット プロモカード", "2022-11-29", 3268, "promosv", "Scarlet & Violet Promos"),
    _jp("E1", "基本拡張パック", "2001-12-01", 1986, "ec1", "Base Expansion Pack"),
    _jp("PCG3", "ロケット団の逆襲", "2004-10-15", 1997, "rgsb", "Rocket Gang Strikes Back"),
    _jp("PCG9", "さいはての攻防", "2006-06-29", 2004, "odffe", "Offense and Defense of the Furthest Ends"),
    _jp("VS1", "ポケモンカード★VS", "2001-07-19", 1984, "pvs", "Pokémon VS"),
    _jp("M6a", "30th CELEBRATION", "2026-09-16", 4678, "m6a", "30th Celebration JP",
        note="the English set is the separate expansion 4679 '30th Celebration'"),
    _jp("MF", "30th CELEBRATION プレミアムデッキセット エーフィ・ブラッキー", "2026-09-16", 4856, "mf",
        "30th Celebration Premium Deck Set"),
    _jp("MC", "スタートデッキ100 バトルコレクション", "2025-12-19", 4368, "mc",
        "MEGA Start Deck 100 Battle Collection"),
    # English. CardTrader lists each half-deck of a trainer kit on its own.
    _en("tk-sm-l", "SM trainer Kit (Lycanroc)", "2017-04-21", 1949, "xytkl",
        "Sun & Moon Trainer Kit: Lycanroc & Alolan Raichu (Lycanroc)"),
    _en("tk-sm-r", "SM trainer Kit (Alolan Raichu)", "2017-04-21", 1950, "xytka",
        "Sun & Moon Trainer Kit: Lycanroc & Alolan Raichu (Alolan Raichu)"),
    _en("tk-xy-p", "XY trainer Kit (Pikachu Libre)", "2016-04-27", 1947, "xytkp",
        "XY Trainer Kit: Pikachu Libre & Suicune (Pikachu Libre)"),
    _en("tk-xy-su", "XY trainer Kit (Suicune)", "2016-04-27", 1948, "suicune",
        "XY Trainer Kit: Pikachu Libre & Suicune (Suicune)"),
    _en("tk-xy-latia", "XY trainer Kit (Latias)", "2015-04-29", 1933, "xytkas", "XY Trainer Kit: Latias",
        note="the expansion also holds the ten-card EX kit; only x/30 numbers can match"),
    _en("tk-xy-latio", "XY trainer Kit (Latios)", "2015-04-29", 1934, "xytkos", "XY Trainer Kit: Latios",
        note="the expansion also holds the ten-card EX kit; only x/30 numbers can match"),
    _en("tk-dp-l", "DP trainer Kit (Lucario)", "2007-09-01", 1938, "lucario", "DP Trainer Kit (Lucario)"),
    _en("tk-dp-m", "DP trainer Kit (Manaphy)", "2007-09-01", 1937, "manaphy", "DP Trainer Kit (Manaphy)"),
    _en("sve", "Scarlet & Violet Energy", "2023-03-31", 3247, "sveen", "Scarlet & Violet Energies"),
    _en("mee", "Mega Evolution Energy", "2025-09-25", 4336, "mee", "Mega Evolution Energies"),
    _en("svp", "SVP Black Star Promos", "2023-03-31", 3221, "svpromo", "SV Black Star Promos"),
    _en("mep", "MEP Black Star Promos", "2025-09-26", 4280, "mep", "MEP Black Star Promos"),
    _en("pop6", "POP Series 6", "2007-09-01", 1520, "pop6", "POP Series 6"),
)

# Reviewed and deliberately left out (reported by the dry run).
UNMAPPED_REASONS = {
    "PMCG": "CardTrader's vintage Japanese blueprints carry no card number",
    "neo": "no card numbers at the source and our names for these sets are machine translations",
    "tk-ex-": "CardTrader files the EX kit halves inside the XY kit expansions; no expansion of their own",
    "B2a": "TCG Pocket (digital) set; no physical card",
    "B1a": "TCG Pocket (digital) set; no physical card",
    "P-A": "TCG Pocket (digital) promos; no physical card",
    "xya": "no CardTrader expansion for the Yellow A alternates",
    "30th-c": "CardTrader files the classic cards under their main-set numbers",
    "cel25cc": "CardTrader prints the original card numbers, not CC numbers",
    "mfb": "CardTrader's My First Battle numbers differ from ours",
}

# Second pass (V2_FLAG). Reviewed 20 Dec 2026 against the live exports.
_JAPANESE_ONLY = ("printed only in Japanese; CardTrader states no print language here and no "
                  "blueprint in the expansion offers English (five sample pictures viewed: Japanese text)")
V2_OPTIONS: dict[tuple[str, str], dict] = {
    ("Japanese", "VS1"): dict(japanese_only=True, note=_JAPANESE_ONLY),
    ("Japanese", "E1"): dict(japanese_only=True, note=_JAPANESE_ONLY),
    ("Japanese", "PCG3"): dict(japanese_only=True, note=_JAPANESE_ONLY),
    ("Japanese", "PCG9"): dict(japanese_only=True, note=_JAPANESE_ONLY),
    ("Japanese", "SM4S"): dict(japanese_only=True, note=_JAPANESE_ONLY),
    ("Japanese", "SM7a"): dict(compare_total=False,
                               note="our source states /50 for every card; the cards and CardTrader print /060"),
    ("Japanese", "M6a"): dict(compare_total=False,
                              note="the RGB Mew cards print B, G, R over 'RGB'; our source writes /103"),
    # Shared with the EX kit halves below; each side keeps to its own printed total.
    ("English", "tk-xy-latia"): dict(total="30"),
    ("English", "tk-xy-latio"): dict(total="30"),
}
V2_SET_EXPANSIONS: tuple[SetExpansion, ...] = (
    _en("tk-ex-latia", "EX trainer Kit (Latias)", "2004-07-01", 1933, "xytkas", "XY Trainer Kit: Latias",
        total="10", note="CardTrader files the 2004 EX kit half (x/10) inside the XY kit expansion"),
    _en("tk-ex-latio", "EX trainer Kit (Latios)", "2004-07-01", 1934, "xytkos", "XY Trainer Kit: Latios",
        total="10", note="CardTrader files the 2004 EX kit half (x/10) inside the XY kit expansion"),
)


def active_entries(v2=None):
    """The reviewed table; with the second pass on, its options and extra sets."""
    if not (v2_enabled() if v2 is None else v2):
        return SET_EXPANSIONS
    out = []
    for entry in SET_EXPANSIONS:
        options = dict(V2_OPTIONS.get((entry.language, entry.set_id), {}))
        if options.get("note") and entry.note:
            options["note"] = entry.note + "; " + options["note"]
        out.append(replace(entry, verified_numbering=entry.language == "Japanese", **options))
    return tuple(out) + V2_SET_EXPANSIONS

BASIC_ENERGY = {"草": "Grass", "炎": "Fire", "水": "Water", "雷": "Lightning", "超": "Psychic",
                "闘": "Fighting", "悪": "Darkness", "鋼": "Metal", "フェアリー": "Fairy"}

READ_SQL = """select r.provider,r.system_code,r.language,r.provider_id,r.set_id,r.name,
 r.card_number,r.rarity,r.source_url,r.image_url,
 s.name as set_name,s.release_date::text as set_release
 from tcg.reference_cards r
 join tcg.reference_sets s using(provider,system_code,language,set_id)
 where r.provider='TCGdex' and r.system_code='POKEMON_TCG'
 and (r.language,r.set_id) in (select * from unnest($1::text[],$2::text[]))"""

WRITE_SQL = """
update tcg.reference_cards r set image_url=$7,
 evidence=coalesce(r.evidence,'{}'::jsonb) || jsonb_build_object('image_reference',$8::jsonb)
where (r.provider,r.system_code,r.language,r.provider_id)=('TCGdex','POKEMON_TCG',$1,$2)
 and r.language in ('English','Japanese')
 and r.set_id=$3 and r.name=$4 and r.card_number is not distinct from $5
 and r.source_url=$6
 and nullif(btrim(r.image_url),'') is null
returning r.provider_id
"""

PREVIOUS_SQL = """select status,started_at,report from tcg.reference_sync_runs
 where source=$1 order by started_at desc limit 1"""

# Migration 20261030142942_r2_cardtrader_image_filenames.sql: without it the
# R2 worker cannot record our copy of a CardTrader picture, so apply waits.
MIRROR_POLICY_SQL = """select count(*) from pg_policies
 where schemaname='tcg' and tablename='reference_image_mirrors'
 and policyname in ('reference_image_mirrors_insert','reference_image_mirrors_update')
 and with_check like '%cardtrader%uploads/blueprints/image%'"""

SKIP_RECEIPT_SQL = """insert into tcg.reference_sync_runs(source,status,finished_at,report)
 values($1,$2,now(),$3::jsonb) returning id"""


def validate_mapping(entries):
    """One set to one expansion; an expansion shared by two sets only when every
    set on it is held to its own, different printed total."""
    sets = [(e.language, e.set_id) for e in entries]
    if len(sets) != len(set(sets)):
        raise RuntimeError("CardTrader Pokémon mapping must be one set to one expansion")
    by_expansion = defaultdict(list)
    for entry in entries:
        by_expansion[entry.expansion_id].append(entry)
    for shared in by_expansion.values():
        totals = [e.total for e in shared]
        if len(shared) > 1 and (not all(totals) or len(set(totals)) != len(totals)):
            raise RuntimeError("CardTrader Pokémon mapping must be one set to one expansion")


validate_mapping(SET_EXPANSIONS)
validate_mapping(active_entries(v2=True))


def picture_url(blueprint):
    """CardTrader's own picture address for this blueprint, or None.

    The form the catalogue and the R2 mirror policy already accept.
    """
    value, blueprint_id = blueprint.get("image_url"), blueprint.get("id")
    if not isinstance(value, str) or type(blueprint_id) is not int:
        return None
    found = re.fullmatch(r"https://cardtrader[.]com/uploads/blueprints/image/([1-9][0-9]{0,11})/"
                         r"[A-Za-z0-9_.()-]{1,200}[.](?:png|webp|jpg|jpeg)", value)
    return value if found and int(found[1]) == blueprint_id else None


_PICTURE_PATH = re.compile(r"/uploads/blueprints/image/([1-9][0-9]{0,11})/([A-Za-z0-9_.()-]{1,200}[.](?:png|webp|jpg|jpeg))")


def full_picture_url(blueprint):
    """The full upload of the same blueprint picture, or None.

    Only when the export's ``image.url`` is the very file whose ``preview_``
    thumbnail is ``image_url``, in the same blueprint folder.
    """
    preview = picture_url(blueprint)
    image = blueprint.get("image")
    path = image.get("url") if isinstance(image, dict) else None
    if not preview or not isinstance(path, str):
        return None
    found = _PICTURE_PATH.fullmatch(path)
    if not found or int(found[1]) != blueprint["id"] or found[2].startswith("preview_"):
        return None
    if preview.rsplit("/", 1)[1] != "preview_" + found[2]:
        return None
    return "https://cardtrader.com" + path


def full_size_from_preview(url):
    """A stored ``preview_`` thumbnail address and its full upload in the same folder, or None."""
    if not isinstance(url, str):
        return None
    found = re.fullmatch(r"https://(?:www[.])?cardtrader[.]com" + _PICTURE_PATH.pattern, url)
    if not found or not found[2].startswith("preview_") or len(found[2]) <= len("preview_") + 4:
        return None
    full = f"https://cardtrader.com/uploads/blueprints/image/{found[1]}/{found[2][len('preview_'):]}"
    return full if _PICTURE_PATH.fullmatch(full.removeprefix("https://cardtrader.com")) else None


def blueprint_languages(blueprint):
    """(default, possible values) of the blueprint's print language, or None."""
    properties = blueprint.get("editable_properties")
    if not isinstance(properties, list):
        return None
    found = [p for p in properties if isinstance(p, dict) and p.get("name") == "pokemon_language"]
    if len(found) != 1 or not isinstance(found[0].get("possible_values"), list):
        return None
    possible = tuple(str(v) for v in found[0]["possible_values"])
    default = found[0].get("default_value")
    if not isinstance(default, str) or default not in possible:
        return None
    return default, possible


def language_agrees(language, blueprint) -> bool:
    stated = blueprint_languages(blueprint)
    if stated is None:
        return False
    default, possible = stated
    if language == "Japanese":
        return default == "jp" and "en" not in possible
    return language == "English" and default == "en"


def blueprint_number(blueprint):
    """Printed number as ``number_key`` parts; with the total when the version states it."""
    fixed = blueprint.get("fixed_properties")
    key = number_key(fixed.get("collector_number")) if isinstance(fixed, dict) else None
    if not key or len(key) == 2:
        return key   # the source may already print "01/30" here
    for token in reversed(re.findall(r"[0-9A-Za-z-]+/[0-9A-Za-z-]+", str(blueprint.get("version") or ""))):
        full = number_key(token)
        if full and len(full) == 2 and full[:1] == key:
            return full
    return key


def numbers_agree(ours, theirs) -> bool:
    return bool(ours and theirs and ours[:1] == theirs[:1]
                and (len(ours) < 2 or len(theirs) < 2 or ours[1:] == theirs[1:]))


def numbers_collide(ours, theirs) -> bool:
    """As ``numbers_agree`` but blind to a letter after the number.

    CardTrader marks a second finish with its own letter ("17/17h"), so a
    number shared that way is two candidates, not one.
    """
    return bool(ours and theirs and ours[0][:2] == theirs[0][:2]
                and (len(ours) < 2 or len(theirs) < 2 or ours[1][:2] == theirs[1][:2]))


def _comparable(name):
    # "Clair's TM 02" is how CardTrader writes "Clair's Technical Machine 02".
    key = name_key(name).replace("technicalmachine", "tm")
    # "Basic Grass Energy" and "Grass Energy" are the same printed card name.
    return key[5:] if key.startswith("basic") and key.endswith("energy") else key


def blueprint_name(blueprint):
    name = variant_free(str(blueprint.get("name") or "").strip())
    name = re.sub(r"\s+Lv[.]\s?[0-9]{1,3}$", "", name)   # DP-era level; "LV.X" is another card
    return _comparable(name.replace(" Tag Team ", " "))


def reference_name(ref):
    """The printing's name in comparable English form, or None when it cannot be checked."""
    name = unicodedata.normalize("NFKC", str(ref.get("name") or "")).strip()
    if not name:
        return None
    if ref.get("language") == "English" or name.isascii():
        return _comparable(name)
    energy = re.fullmatch(r"基本(.+)エネルギー", name)
    if energy:
        return _comparable(BASIC_ENERGY[energy[1]] + " Energy") if energy[1] in BASIC_ENERGY else None
    for suffix, english_suffix in (("(デルタ種)", " δ Delta Species"), ("V-UNION", " V-UNION")):
        if name.endswith(suffix):
            base = name[:-len(suffix)].strip()
            english = base if base.isascii() and base else english_pokemon_name(base)
            return _comparable(english + english_suffix) if english else None
    english = english_pokemon_name(name)
    return _comparable(english) if english else None


def check_expansion(entry, expansions):
    found = [e for e in expansions if isinstance(e, dict) and e.get("id") == entry.expansion_id]
    if len(found) != 1:
        return "EXPANSION_MISSING"
    if (found[0].get("game_id") != GAME_ID or found[0].get("code") != entry.expansion_code
            or found[0].get("name") != entry.expansion_name):
        return "EXPANSION_CHANGED"
    return None


def check_blueprints(blueprints, entry):
    if not isinstance(blueprints, list) or not 0 < len(blueprints) <= MAX_BLUEPRINTS:
        raise SourceError("BLUEPRINT_EXPORT_SIZE_INVALID")
    ids = set()
    for blueprint in blueprints:
        if (not isinstance(blueprint, dict) or type(blueprint.get("id")) is not int
                or blueprint["id"] <= 0 or blueprint["id"] in ids
                or blueprint.get("game_id") != GAME_ID
                or blueprint.get("expansion_id") != entry.expansion_id
                or not isinstance(blueprint.get("name"), str)):
            raise SourceError("BLUEPRINT_IDENTITY_INVALID")
        ids.add(blueprint["id"])


def _number_parts(key, entry):
    """The parts of a number key this entry compares (the number alone when its total is unreliable)."""
    return key[:1] if key and not entry.compare_total else key


def _offers_english(blueprint):
    stated = blueprint_languages(blueprint)
    return bool(stated) and (stated[0] == "en" or "en" in stated[1])


def numbering_check(entry, refs, numbered):
    """How far the expansion's numbering is proven by the names we can check.

    Every printing of the set takes part, pictured or not: one with a
    checkable name and exactly one blueprint on its number is compared.
    """
    compared = disagree = 0
    for ref in refs:
        key = _number_parts(number_key(ref.get("card_number")), entry)
        ours = reference_name(ref)
        if not key or ours is None:
            continue
        found = [b for number, b in numbered if numbers_collide(key, number)]
        if len(found) != 1 or not numbers_agree(key, _number_parts(blueprint_number(found[0]), entry)):
            continue
        compared += 1
        disagree += ours != blueprint_name(found[0])
    verified = compared >= NUMBERING_MIN_COMPARED and disagree <= compared * NUMBERING_MAX_DISAGREE_SHARE
    return {"compared": compared, "disagree": disagree, "verified": verified}


def match_set(entry, refs, blueprints):
    """Return ``(matches, stats)``; each match is ``(ref, blueprint, basis)``."""
    if entry.total:
        # A shared expansion: this set's printings and blueprints are those with its own printed total.
        def own_total(key):
            return bool(key) and len(key) == 2 and key[1] == number_key(entry.total)[0]
        refs = [r for r in refs if own_total(number_key(r.get("card_number")))]
        blueprints = [b for b in blueprints if own_total(blueprint_number(b))]
    blanks = [r for r in refs if not str(r.get("image_url") or "").strip()]
    stats = defaultdict(int, blanks=len(blanks))
    singles = [b for b in blueprints if b.get("category_id") == SINGLES_CATEGORY]
    if entry.language == "Japanese" and any(
            (blueprint_languages(b) or ("",))[0] == "en" for b in singles):
        stats["unmatched"] = len(blanks)
        return [], {**stats, "reason": "EXPANSION_NOT_JAPANESE"}
    numbered = [(_number_parts(blueprint_number(b), entry), b) for b in singles]
    ref_numbers = [_number_parts(number_key(r.get("card_number")), entry) for r in refs]
    numbering = numbering_check(entry, refs, numbered) if entry.verified_numbering else None
    japanese_only = (entry.japanese_only and entry.language == "Japanese"
                     and not any(_offers_english(b) for b in singles))
    matches, used = [], set()
    for ref in blanks:
        key = _number_parts(number_key(ref.get("card_number")), entry)
        if not key:
            stats["unmatched"] += 1
            stats["no_number"] += 1
            continue
        candidates = [b for number, b in numbered if numbers_collide(key, number)]
        if not candidates:
            stats["unmatched"] += 1
            continue
        if len(candidates) > 1:
            stats["ambiguous"] += 1
            continue
        blueprint = candidates[0]
        theirs = _number_parts(blueprint_number(blueprint), entry)
        if (sum(1 for number in ref_numbers if numbers_collide(number, theirs)) != 1
                or blueprint["id"] in used):
            stats["ambiguous"] += 1
            continue
        if not numbers_agree(key, theirs):
            stats["unmatched"] += 1
            continue
        basis = {"name": "CHECKED", "language": "STATED"}
        ours = reference_name(ref)
        if ours is None:
            if not (numbering and numbering["verified"]):
                stats["name_not_checkable"] += 1
                continue
            basis["name"] = "NOT_CHECKABLE_NUMBERING_VERIFIED"
            basis["numbering_check"] = {k: numbering[k] for k in ("compared", "disagree")}
        elif ours != blueprint_name(blueprint) or ("◇" in ref["name"]) != ("◇" in blueprint["name"]):
            stats["name_conflict"] += 1
            continue
        if not language_agrees(entry.language, blueprint):
            if not (japanese_only and blueprint_languages(blueprint) is None):
                stats["language_not_stated"] += 1
                continue
            basis["language"] = "REVIEWED_JAPANESE_ONLY_EXPANSION"
        if not blueprint.get("image_url"):
            stats["no_source_picture"] += 1
            continue
        if not picture_url(blueprint):
            stats["picture_url_invalid"] += 1
            continue
        if not entry.compare_total:
            basis["total"] = "NOT_COMPARED_REVIEWED"
        used.add(blueprint["id"])
        stats["matched_" + basis["name"].lower()] += 1
        matches.append((ref, blueprint, basis))
    stats["matched"] = len(matches)
    if numbering is not None:
        stats["numbering_check"] = numbering
    return matches, dict(stats)


def plan(refs, expansions, blueprints_by_expansion, *, entries=None):
    """Pure matching over already-fetched data; returns (matches, per-set report).

    Each match is ``(entry, ref, blueprint, basis)``. ``entries`` defaults to
    ``active_entries()`` (the second pass only with its switch on).

    Invalid data for one set skips that set only.
    """
    by_set = defaultdict(list)
    for ref in refs:
        by_set[(ref["language"], ref["set_id"])].append(ref)
    all_matches, report = [], {}
    entries = active_entries() if entries is None else entries
    validate_mapping(entries)
    for entry in entries:
        refs_here = by_set.get((entry.language, entry.set_id), [])
        blanks = sum(1 for r in refs_here if not str(r.get("image_url") or "").strip())
        row = {"language": entry.language, "expansion_id": entry.expansion_id, "blanks": blanks,
               "matched": 0, "ambiguous": 0, "unmatched": 0}
        report[f"{entry.language}:{entry.set_id}"] = row
        if not blanks:
            continue
        if any(r.get("set_name") != entry.set_name or str(r.get("set_release") or "")[:10] != entry.set_release
               for r in refs_here):
            row.update(unmatched=blanks, reason="REFERENCE_SET_CHANGED")
            continue
        reason = check_expansion(entry, expansions)
        if reason:
            row.update(unmatched=blanks, reason=reason)
            continue
        blueprints = blueprints_by_expansion.get(entry.expansion_id)
        if blueprints is None:
            row.update(unmatched=blanks, reason="EXPORT_NOT_FETCHED")
            continue
        try:
            check_blueprints(blueprints, entry)
            matches, stats = match_set(entry, refs_here, blueprints)
        except SourceError as exc:
            row.update(unmatched=blanks, reason=str(exc))
            continue
        row.update(stats)
        all_matches.extend((entry, *match) for match in matches)
    return all_matches, report


def evidence_for(entry, ref, blueprint, *, url, fetched_at, sha256, basis=None):
    basis = basis or {"name": "CHECKED", "language": "STATED"}
    match_basis = "REVIEWED_EXPANSION_EXACT_NUMBER_NAME_LANGUAGE_UNIQUE_BLUEPRINT"
    if basis.get("name") != "CHECKED" or basis.get("language") != "STATED" or basis.get("total"):
        match_basis = "REVIEWED_EXPANSION_EXACT_NUMBER_LANGUAGE_UNIQUE_BLUEPRINT_V2"
    extra = {"match_rules": basis, "second_pass_flag": V2_FLAG} if match_basis.endswith("_V2") else {}
    full = full_picture_url(blueprint)
    return {
        "verification": VERIFICATION, "scope": SCOPE, "source": SOURCE, "provider": "CardTrader",
        "image_url": url, "terms_url": TERMS_URL,
        "source_url": f"https://api.cardtrader.com/api/v2/blueprints/export?expansion_id={entry.expansion_id}",
        "blueprint_id": blueprint["id"], "expansion_id": entry.expansion_id,
        "source_expansion_code": entry.expansion_code, "source_expansion_name": entry.expansion_name,
        "source_blueprint_name": blueprint.get("name"), "source_version": blueprint.get("version"),
        "source_number": (blueprint.get("fixed_properties") or {}).get("collector_number"),
        "source_languages": list(blueprint_languages(blueprint) or ()),
        "match_basis": match_basis, **extra,
        "picture_size": "FULL" if url == full else "PREVIEW",
        **({"preview_image_url": picture_url(blueprint)} if url == full else {}),
        "reference_source_url": ref["source_url"],
        "reference_identity": {k: ref.get(k) for k in ("provider_id", "name", "set_id", "set_name",
                                                        "card_number", "rarity", "language")},
        "fetched_at": fetched_at, "content_sha256": sha256,
    }


async def fetch_exports(client, entries, refs, *, sleep=asyncio.sleep):
    """The expansion list, then one export per mapped set that still has a blank.

    A failed export leaves that set out (reported); the others carry on.
    Returns ``(expansions, {expansion_id: blueprints}, {set key: failure}, requests)``.
    """
    blank_sets = {(r["language"], r["set_id"]) for r in refs if not str(r.get("image_url") or "").strip()}
    expansions = await client.list_expansions()
    requests, exports, failures = 1, {}, {}
    for entry in entries:
        if ((entry.language, entry.set_id) not in blank_sets or check_expansion(entry, expansions)
                or entry.expansion_id in exports):
            continue  # a shared expansion is asked for once
        await sleep(REQUEST_PAUSE_SECONDS)
        requests += 1
        try:
            exports[entry.expansion_id] = await client.list_blueprints(expansion_id=entry.expansion_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failures[f"{entry.language}:{entry.set_id}"] = type(exc).__name__
            if getattr(exc, "status_code", None) in {401, 403, 429}:
                break  # the key or the rate limit: stop asking for today
    return expansions, exports, failures, requests


async def run(pool, actor, client, *, apply=False, limit=MAX_VERIFICATIONS, entries=None,
              sleep=asyncio.sleep):
    """Dry run by default (reads only). ``apply`` needs the enabled flag.

    Apply records a RUNNING receipt before its first request and refuses to
    run again within 24 hours of the previous receipt.
    """
    if apply and not enabled():
        raise RuntimeError(f"{ENABLED_FLAG} is not enabled")
    if type(limit) is not int or not 0 <= limit <= MAX_VERIFICATIONS:
        raise ValueError("invalid verification limit")
    entries = active_entries() if entries is None else entries
    now = datetime.now(timezone.utc)
    report = {"source": SOURCE, "dry_run": not apply, "second_pass": any(e.verified_numbering or e.total
                                                                          for e in entries), "requests": 0, "matched": 0, "verified": 0,
              "written": 0, "provider_failures": 0, "by_set": {}, "terms_url": TERMS_URL}
    run_id = None
    async with user_connection(pool, actor, str(uuid4())) as connection:
        await require_platform_admin(connection)
        previous = await connection.fetchrow(PREVIOUS_SQL, JOB)
        if previous and previous["started_at"] > now - timedelta(hours=24):
            report["previous_run_within_24h"] = True
            if apply:
                report["reason"] = "DAILY_LIMIT"
                return report
        if apply and await connection.fetchval(MIRROR_POLICY_SQL) != 2:
            report.update(reason="MIRROR_POLICY_MIGRATION_MISSING", status="INCOMPLETE")
            await connection.fetchval(SKIP_RECEIPT_SQL, JOB, "INCOMPLETE", json.dumps(report))
            return report
        refs = [dict(r) for r in await connection.fetch(
            READ_SQL, [e.language for e in entries], [e.set_id for e in entries])]
        if apply:
            run_id = await connection.fetchval(
                "insert into tcg.reference_sync_runs(source,status) values($1,'RUNNING') returning id", JOB)
            report["import_run_id"] = str(run_id)
    status = "INCOMPLETE"
    try:
        expansions, exports, failures, report["requests"] = await fetch_exports(
            client, entries, refs, sleep=sleep)
        matches, report["by_set"] = plan(refs, expansions, exports, entries=entries)
        for key, failure in failures.items():
            report["by_set"][key]["reason"] = "EXPORT_FAILED_" + failure
        report["provider_failures"] = len(failures)
        report["matched"] = len(matches)
        report["blanks"] = sum(r["blanks"] for r in report["by_set"].values())
        selected = sorted(matches, key=lambda m: (m[1]["language"], m[1]["provider_id"]))[:limit]
        semaphore = asyncio.Semaphore(4)
        fetched_at = datetime.now(timezone.utc).isoformat()

        async def verify(match):
            entry, ref, blueprint, basis = match
            payload = None
            # The full upload first; the 180-pixel thumbnail when the full file
            # does not download or fails the display check.
            for url in dict.fromkeys(u for u in (full_picture_url(blueprint), picture_url(blueprint)) if u):
                async with semaphore:
                    payload = await reference_image_bytes(url, max_bytes=MAX_IMAGE_BYTES, timeout_seconds=12)
                if payload is not None:
                    break
            if payload is None:
                return None
            evidence = evidence_for(entry, ref, blueprint, url=url, fetched_at=fetched_at,
                                    sha256=hashlib.sha256(payload.data).hexdigest(), basis=basis)
            return (ref["language"], ref["provider_id"], ref["set_id"], ref["name"], ref.get("card_number"),
                    ref["source_url"], url, json.dumps(evidence, ensure_ascii=False))

        if apply:
            rows = [row for row in await asyncio.gather(*(verify(m) for m in selected)) if row]
            report["verified"] = len(rows)
            for start in range(0, len(rows), 100):
                async with user_connection(pool, actor, str(uuid4())) as connection:
                    await require_platform_admin(connection)
                    for row in rows[start:start + 100]:
                        report["written"] += bool(await connection.fetchval(WRITE_SQL, *row))
        status = "COMPLETE" if not failures else "INCOMPLETE"
    except asyncio.CancelledError:
        report.update(reason="INTERRUPTED", provider_failures=report["provider_failures"] + 1)
        raise
    except Exception as exc:
        report.update(reason=str(exc) if isinstance(exc, SourceError) else type(exc).__name__,
                      provider_failures=report["provider_failures"] + 1)
    finally:
        if run_id is not None:
            async with user_connection(pool, actor, str(uuid4())) as connection:
                await connection.execute("""update tcg.reference_sync_runs set status=$2,finished_at=now(),
                    sets_loaded=$3,cards_loaded=$4,report=$5::jsonb where id=$1""",
                    run_id, status, sum(1 for r in report["by_set"].values() if r.get("matched")),
                    report["written"], json.dumps(report, ensure_ascii=False))
    report["status"] = status
    return report


async def daily_fill(pool, actor, settings):
    """Daily catalogue-pass hook. Does nothing with the flag off or without a
    CardTrader key; never raises (except cancellation)."""
    if not enabled():
        return None
    token = getattr(settings, "cardtrader_api_token", None)
    if not token:
        log.warning("CARDTRADER_POKEMON_PICTURES_SKIPPED reason=NO_API_TOKEN")
        return {"reason": "NO_API_TOKEN", "written": 0}
    try:
        if operator_bulk_hold_requested():
            log.warning("CARDTRADER_POKEMON_PICTURES_SKIPPED reason=OPERATOR_BULK_HOLD")
            return {"reason": "OPERATOR_BULK_HOLD", "written": 0}
        from .cardtrader_client import CardTraderClient
        client = CardTraderClient(api_token=token, timeout_seconds=30)
        report = await asyncio.wait_for(run(pool, actor, client, apply=True), timeout=DAILY_TIMEOUT_SECONDS)
        log.warning("CARDTRADER_POKEMON_PICTURES %s", json.dumps(
            {k: report.get(k) for k in ("status", "reason", "matched", "verified", "written", "requests")},
            sort_keys=True))
        return report
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        reason = "TIMEOUT" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__
        log.error("CARDTRADER_POKEMON_PICTURES_FAILED reason=%s", reason)
        try:
            async with user_connection(pool, actor, str(uuid4())) as connection:
                await connection.fetchval(SKIP_RECEIPT_SQL, JOB, "FAILED",
                                          json.dumps({"reason": reason, "source": SOURCE}))
        except asyncio.CancelledError:
            raise
        except Exception as receipt_exc:
            log.error("CARDTRADER_POKEMON_PICTURES_RECEIPT_FAILED %s", type(receipt_exc).__name__)
        return {"reason": reason, "written": 0}


# ------------------------------------------------------- full-size pictures for stored thumbnails
#
# 1,475 Pokémon printings (20 Dec 2026) show CardTrader's 180-pixel ``preview_``
# thumbnail. The full upload of the same blueprint sits in the same folder
# without the prefix. Same blueprint, same picture file: the identity is not
# looked at again and nothing else on the row changes. A full file that does
# not download, is not an image, or is under the 200-pixel display minimum
# (some vintage scans are 180 pixels at the source) leaves the row as it is.

FULL_SIZE_PATTERN = (r"^https://(www[.])?cardtrader[.]com/uploads/blueprints/image/[1-9][0-9]{0,11}/"
                     r"preview_[A-Za-z0-9_.()-]+[.](png|webp|jpg|jpeg)$")

FULL_SIZE_READ_SQL = f"""select r.language,r.provider_id,r.image_url,r.evidence->'image_reference' as image_reference
 from tcg.reference_cards r
 where r.provider='TCGdex' and r.system_code='POKEMON_TCG' and r.language in ('English','Japanese')
 and r.image_url ~ '{FULL_SIZE_PATTERN}'
 and (r.language,r.provider_id) > ($1::text,$2::text)
 order by r.language,r.provider_id limit $3"""

FULL_SIZE_COUNT_SQL = f"""select count(*) from tcg.reference_cards r
 where r.provider='TCGdex' and r.system_code='POKEMON_TCG' and r.image_url ~ '{FULL_SIZE_PATTERN}'"""

# Guarded on the exact thumbnail still being there: a row changed meanwhile is left alone.
FULL_SIZE_WRITE_SQL = """
update tcg.reference_cards r set image_url=$4,
 evidence=coalesce(r.evidence,'{}'::jsonb) || jsonb_build_object('image_reference',
   coalesce(r.evidence->'image_reference','{}'::jsonb) || $5::jsonb)
where (r.provider,r.system_code,r.language,r.provider_id)=('TCGdex','POKEMON_TCG',$1,$2)
 and r.image_url=$3
returning r.provider_id
"""


async def upgrade_preview_pictures(pool, actor, *, apply=False, limit=FULL_SIZE_DAILY_LIMIT,
                                   cursor=None):
    """Swap stored thumbnails for the full upload of the same blueprint.

    Dry run by default (downloads to check, writes nothing). ``apply`` needs
    ``TCG_CARDTRADER_PICTURE_FULL_SIZE_ENABLED``. Bounded by ``limit`` rows a
    pass; resumable through ``cursor`` (the last language and printing id
    looked at); idempotent (a row already upgraded no longer matches).
    """
    if apply and not full_size_enabled():
        raise RuntimeError(f"{FULL_SIZE_FLAG} is not enabled")
    if type(limit) is not int or not 0 < limit <= 1000:
        raise ValueError("invalid full-size limit")
    start = tuple(cursor) if cursor else ("", "")
    report = {"dry_run": not apply, "looked_at": 0, "full_size_found": 0, "written": 0,
              "kept_thumbnail": defaultdict(int), "cursor": list(start), "terms_url": TERMS_URL}
    async with user_connection(pool, actor, str(uuid4())) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(FULL_SIZE_READ_SQL, start[0], start[1], limit)]
        report["thumbnails_before"] = await connection.fetchval(FULL_SIZE_COUNT_SQL)
    report["looked_at"] = len(rows)
    report["cursor"] = [rows[-1]["language"], rows[-1]["provider_id"]] if len(rows) == limit else ["", ""]
    semaphore = asyncio.Semaphore(4)
    checked_at = datetime.now(timezone.utc).isoformat()

    async def check(row):
        full = full_size_from_preview(row["image_url"])
        if not full:
            report["kept_thumbnail"]["ADDRESS_NOT_UNDERSTOOD"] += 1
            return None
        async with semaphore:
            payload = await reference_image_bytes(full, max_bytes=MAX_IMAGE_BYTES, timeout_seconds=12)
        if payload is None:
            report["kept_thumbnail"]["FULL_FILE_NOT_USABLE"] += 1
            return None
        image_reference = row.get("image_reference")
        if isinstance(image_reference, str):
            image_reference = json.loads(image_reference)
        upgrade = {"image_url": full, "content_sha256": hashlib.sha256(payload.data).hexdigest(),
                   "picture_size": "FULL", "preview_image_url": row["image_url"],
                   "preview_content_sha256": (image_reference or {}).get("content_sha256"),
                   "full_size_upgraded_at": checked_at, "full_size_rule": "SAME_BLUEPRINT_FOLDER_FULL_UPLOAD"}
        return row["language"], row["provider_id"], row["image_url"], full, json.dumps(upgrade)

    upgrades = [u for u in await asyncio.gather(*(check(r) for r in rows)) if u]
    report["full_size_found"] = len(upgrades)
    if apply and upgrades:
        async with user_connection(pool, actor, str(uuid4())) as connection:
            await require_platform_admin(connection)
            for upgrade in upgrades:
                report["written"] += bool(await connection.fetchval(FULL_SIZE_WRITE_SQL, *upgrade))
    report["kept_thumbnail"] = dict(report["kept_thumbnail"])
    return report


async def full_size_daily(pool, actor):
    """Daily catalogue-pass hook for ``upgrade_preview_pictures``: off with the
    switch off; once per 24 hours by its receipt; continues from the last
    receipt's cursor; never raises (except cancellation)."""
    if not full_size_enabled():
        return None
    try:
        if operator_bulk_hold_requested():
            return {"reason": "OPERATOR_BULK_HOLD", "written": 0}
        async with user_connection(pool, actor, str(uuid4())) as connection:
            await require_platform_admin(connection)
            previous = await connection.fetchrow(PREVIOUS_SQL, FULL_SIZE_JOB)
        if previous and previous["started_at"] > datetime.now(timezone.utc) - timedelta(hours=24):
            return {"reason": "DAILY_LIMIT", "written": 0}
        last = previous["report"] if previous else None
        if isinstance(last, str):
            last = json.loads(last)
        cursor = (last or {}).get("cursor")
        cursor = cursor if isinstance(cursor, list) and len(cursor) == 2 and all(
            isinstance(v, str) for v in cursor) else None
        report = await asyncio.wait_for(upgrade_preview_pictures(pool, actor, apply=True, cursor=cursor),
                                        timeout=FULL_SIZE_TIMEOUT_SECONDS)
        status = "COMPLETE"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        report = {"reason": "TIMEOUT" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__,
                  "written": 0}
        status = "FAILED"
        log.error("CARDTRADER_PICTURE_FULL_SIZE_FAILED reason=%s", report["reason"])
    try:
        async with user_connection(pool, actor, str(uuid4())) as connection:
            await connection.fetchval(SKIP_RECEIPT_SQL, FULL_SIZE_JOB, status, json.dumps(report))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("CARDTRADER_PICTURE_FULL_SIZE_RECEIPT_FAILED %s", type(exc).__name__)
    log.warning("CARDTRADER_PICTURE_FULL_SIZE %s", json.dumps(
        {k: report.get(k) for k in ("reason", "looked_at", "full_size_found", "written")}, sort_keys=True))
    return report
