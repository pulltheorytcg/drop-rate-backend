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
from dataclasses import dataclass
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


def enabled() -> bool:
    return os.getenv(ENABLED_FLAG, "false").strip().lower() in {"1", "true", "yes"}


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


def _validate_mapping():
    expansions = [e.expansion_id for e in SET_EXPANSIONS]
    sets = [(e.language, e.set_id) for e in SET_EXPANSIONS]
    if len(expansions) != len(set(expansions)) or len(sets) != len(set(sets)):
        raise RuntimeError("CardTrader Pokémon mapping must be one set to one expansion")


_validate_mapping()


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
    key = name_key(name)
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


def match_set(entry, refs, blueprints):
    """Return ``(matches, stats)``; each match is ``(ref, blueprint)``."""
    blanks = [r for r in refs if not str(r.get("image_url") or "").strip()]
    stats = defaultdict(int, blanks=len(blanks))
    singles = [b for b in blueprints if b.get("category_id") == SINGLES_CATEGORY]
    if entry.language == "Japanese" and any(
            (blueprint_languages(b) or ("",))[0] == "en" for b in singles):
        stats["unmatched"] = len(blanks)
        return [], {**stats, "reason": "EXPANSION_NOT_JAPANESE"}
    numbered = [(blueprint_number(b), b) for b in singles]
    ref_numbers = [number_key(r.get("card_number")) for r in refs]
    matches, used = [], set()
    for ref in blanks:
        key = number_key(ref.get("card_number"))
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
        theirs = blueprint_number(blueprint)
        if (sum(1 for number in ref_numbers if numbers_collide(number, theirs)) != 1
                or blueprint["id"] in used):
            stats["ambiguous"] += 1
            continue
        if not numbers_agree(key, theirs):
            stats["unmatched"] += 1
            continue
        ours = reference_name(ref)
        if ours is None:
            stats["name_not_checkable"] += 1
            continue
        if ours != blueprint_name(blueprint) or ("◇" in ref["name"]) != ("◇" in blueprint["name"]):
            stats["name_conflict"] += 1
            continue
        if not language_agrees(entry.language, blueprint):
            stats["language_not_stated"] += 1
            continue
        if not blueprint.get("image_url"):
            stats["no_source_picture"] += 1
            continue
        if not picture_url(blueprint):
            stats["picture_url_invalid"] += 1
            continue
        used.add(blueprint["id"])
        matches.append((ref, blueprint))
    stats["matched"] = len(matches)
    return matches, dict(stats)


def plan(refs, expansions, blueprints_by_expansion, *, entries=SET_EXPANSIONS):
    """Pure matching over already-fetched data; returns (matches, per-set report).

    Invalid data for one set skips that set only.
    """
    by_set = defaultdict(list)
    for ref in refs:
        by_set[(ref["language"], ref["set_id"])].append(ref)
    all_matches, report = [], {}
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


def evidence_for(entry, ref, blueprint, *, url, fetched_at, sha256):
    return {
        "verification": VERIFICATION, "scope": SCOPE, "source": SOURCE, "provider": "CardTrader",
        "image_url": url, "terms_url": TERMS_URL,
        "source_url": f"https://api.cardtrader.com/api/v2/blueprints/export?expansion_id={entry.expansion_id}",
        "blueprint_id": blueprint["id"], "expansion_id": entry.expansion_id,
        "source_expansion_code": entry.expansion_code, "source_expansion_name": entry.expansion_name,
        "source_blueprint_name": blueprint.get("name"), "source_version": blueprint.get("version"),
        "source_number": (blueprint.get("fixed_properties") or {}).get("collector_number"),
        "source_languages": list(blueprint_languages(blueprint) or ()),
        "match_basis": "REVIEWED_EXPANSION_EXACT_NUMBER_NAME_LANGUAGE_UNIQUE_BLUEPRINT",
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
        if (entry.language, entry.set_id) not in blank_sets or check_expansion(entry, expansions):
            continue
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


async def run(pool, actor, client, *, apply=False, limit=MAX_VERIFICATIONS, entries=SET_EXPANSIONS,
              sleep=asyncio.sleep):
    """Dry run by default (reads only). ``apply`` needs the enabled flag.

    Apply records a RUNNING receipt before its first request and refuses to
    run again within 24 hours of the previous receipt.
    """
    if apply and not enabled():
        raise RuntimeError(f"{ENABLED_FLAG} is not enabled")
    if type(limit) is not int or not 0 <= limit <= MAX_VERIFICATIONS:
        raise ValueError("invalid verification limit")
    now = datetime.now(timezone.utc)
    report = {"source": SOURCE, "dry_run": not apply, "requests": 0, "matched": 0, "verified": 0,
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
            entry, ref, blueprint = match
            url = picture_url(blueprint)
            async with semaphore:
                payload = await reference_image_bytes(url, max_bytes=MAX_IMAGE_BYTES, timeout_seconds=12)
            if payload is None:
                return None
            evidence = evidence_for(entry, ref, blueprint, url=url, fetched_at=fetched_at,
                                    sha256=hashlib.sha256(payload.data).hexdigest())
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
