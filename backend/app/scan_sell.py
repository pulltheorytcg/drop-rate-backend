"""Plan 27 (Fable approved 11 Dec 2026): "Sell for £X" on the phone scanner's result tile. Server side.

The seller's tap on the tile adds the card and puts it on sale through the existing routes (scanner intake, then
POST /api/v1/owner/inventory/{id}/sell with origin "SCAN_SELL"). Nothing about selling rules, money, ownership,
allocation, prices, listing text or pictures changes. This module only answers, read only, whether the tile may
offer that one tap, and keeps a small trail so every listing made this way can be traced to its scan.

POST /api/v1/owner/scan-sell/ready  {run_id, catalogue_id, version_tapped}
    offer:
      SELL      one tap may sell: the price comes from the owner's one-price rule and is on the button
      VERSIONS  several printings, none certain: the Sell button still shows and opens the printings in place, each
                with its own price (versions[]); a tapped printing is asked again with version_tapped and sells.
                likely_catalogue_id names one only when the scan's picture clearly separates them (owner, 11 Dec)
      ADD_ONLY  Add only, no Sell (graded slab, Korean, the silent paid-answer check flagged the answer)
      OFF       the switch is off for this account
    missing:  facts the tile asks for inline before Sell (price, finish, language), never a founder queue
    picture:  READY, or NONE ("Sell when ready": the card goes on sale and lists once Drop Rate adds the picture)

Printing-level confidence (Fable, 11 Dec): Sell is offered directly only when the card has a single printing, the
seller tapped a version tile, or both readers agree on the printing (the free reader's live answer is the paid
reader's first card). Otherwise the version tiles come first. If R6 (the silent paid-answer check) flagged the
answer: Add and version tiles, never Sell.

POST /api/v1/owner/scan-sell/events  the tile's trail: OFFERED, TAPPED, UNDONE, LIVE, STOPPED, FAILED
GET  /api/v1/founder/scan-sell/report  how often Sell was offered, tapped, undone, stopped within a minute,
     and the seconds from scan to live

Behind TCG_SCAN_SELL_ENABLED (default off), for founders and the owners in TCG_SCAN_SELL_OWNER_IDS. With
TCG_SCAN_SELL_ALL_SELLERS also on (default off; owner's yes 11 Dec 2026, switched on only after Sunny's own real scan
works), every seller account gets the tile. Widening who sees it changes nothing else: the same offer rules apply
(slab, Korean, flagged answer: no Sell), and the tap still goes through the ordinary add and /sell routes with every
listing check, the one-price rule and the database's Korean guard.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_owner_portal_request, require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .language import clean_language
from .settings import get_settings

log = logging.getLogger(__name__)

GRACE_SECONDS = 10
CONDITION_DEFAULT = "Near Mint"
KOREAN = "korean"
KNOWN_FINISHES = {"normal", "holofoil", "reverse holofoil", "foil"}
EVENTS = ("OFFERED", "TAPPED", "UNDONE", "LIVE", "STOPPED", "FAILED")

PRODUCT_SQL = """
select p.id, p.product_type, p.game, p.name, p.set_name, p.card_number, p.variant, p.language,
       -- A printing is a set and language; finishes of one printing are asked as chips, not as versions.
       -- Counted in the catalogue and in the reference library (which holds printings no seller has added
       -- yet); the larger count wins, so a card is never called "single printing" too early.
       greatest(
         (select count(distinct (lower(btrim(coalesce(o.set_name,''))), lower(btrim(coalesce(o.language,'')))))
            from tcg.catalogue_products o
           where o.product_type='CARD' and o.game=p.game
             and nullif(upper(btrim(o.card_number)),'')=upper(btrim(p.card_number))
             and lower(btrim(o.name))=lower(btrim(p.name))),
         (select count(distinct (r.set_id, lower(btrim(coalesce(r.language,'')))))
            from tcg.provider_catalogue_mappings m
            join tcg.reference_cards rc on rc.provider=m.source_provider and rc.provider_id=m.provider_id
             and rc.language=m.provider_language
            join tcg.reference_cards r on r.system_code=rc.system_code and r.number_key=rc.number_key
             and lower(btrim(r.name))=lower(btrim(rc.name))
           where m.catalogue_id=p.id and m.match_status='VERIFIED'))::int as printings
  from tcg.catalogue_products p where p.id=$1
"""

# The same card's other versions (finish or language), so a missing finish or language is asked as chips and the
# tile adds the chosen version's own catalogue entry with its own price. Same game, set, number and name.
SIBLINGS_SQL = """
select o.id, o.variant, o.language
  from tcg.catalogue_products p
  join tcg.catalogue_products o on o.product_type='CARD' and o.game=p.game
   and lower(btrim(coalesce(o.set_name,'')))=lower(btrim(coalesce(p.set_name,'')))
   and nullif(upper(btrim(o.card_number)),'')=upper(btrim(p.card_number))
   and lower(btrim(o.name))=lower(btrim(p.name))
 where p.id=$1
 order by o.variant, o.language, o.id
 limit 40
"""

# The card's printings for the VERSIONS answer (owner's ruling, 11 Dec 2026: the Sell button is always there; with
# several printings a tap opens them in place, each with its own price). One entry per set and language (the
# scanned finish preferred), never Korean (kept, never sold), with the picture match this scan gave that entry.
VERSIONS_SQL = """
select distinct on (lower(btrim(coalesce(o.set_name,''))), lower(btrim(coalesce(o.language,''))))
       o.id, o.product_type, o.game, o.name, o.set_name, o.card_number, o.variant, o.language,
       (select max(nullif(c.signals->'visual'->>'match','')::float8) from tcg.recognition_candidates c
         where c.run_id=$2 and c.catalogue_id=o.id and coalesce(c.signals->'visual'->>'available','true')<>'false')
         as visual
  from tcg.catalogue_products p
  join tcg.catalogue_products o on o.product_type='CARD' and o.game=p.game
   and nullif(upper(btrim(o.card_number)),'')=upper(btrim(p.card_number))
   and lower(btrim(o.name))=lower(btrim(p.name))
   and lower(btrim(coalesce(o.language,''))) <> 'korean'
 where p.id=$1
 order by lower(btrim(coalesce(o.set_name,''))), lower(btrim(coalesce(o.language,''))),
          (lower(btrim(coalesce(o.variant,'')))=lower(btrim(coalesce(p.variant,'')))) desc, o.id
 limit 12
"""

# "We think it's this one": only when the scan's picture match clearly separates the printings, by the same rule
# that lets the scanner accept a printing on its own (recognition_auto_accept: top at least 0.90, ahead by 0.08).
LIKELY_MIN_VISUAL = 0.90
LIKELY_MIN_GAP = 0.08

RUN_SQL = """
select r.id, r.top_catalogue_id, r.ai_observation->>'object_type' as object_type,
       r.provider_evidence->'free_reader_live' as free_live,
       coalesce(r.provider_evidence->'free_reader_shadow'->'paid_check',
                r.provider_evidence->'paid_check') as paid_check
  from tcg.recognition_runs r where r.id=$1 and r.owner_id=$2
"""

# 13 Dec 2026 (owner's live test, run eca684f6, ST26-005): a catalogue row with no language (27 One Piece cards held)
# asked "Which language?" with no choices, so Sell could never be tapped. The copy Sell adds is saved in the language
# of the scan's candidate for that card (scanner-flow freeze: card.language), so that is the card's language here; else
# the language the scan read off the card.
LANGUAGE_HINT_SQL = """
select coalesce(
         (select nullif(c.candidate_snapshot->>'language', '') from tcg.recognition_candidates c
           where c.run_id = r.id and c.catalogue_id = $3 order by c.rank nulls last limit 1),
         nullif(r.ai_observation->>'language', ''))
  from tcg.recognition_runs r where r.id = $1 and r.owner_id = $2
"""

PICTURE_SQL = """
select exists(select 1 from tcg.media_assets
 where catalogue_id=$1 and scope='CANONICAL_CARD' and side='FRONT'
   and rights_tier='STOREFRONT_ALLOWED' and source_status='ACTIVE' and revoked_at is null
   and approval_status<>'REJECTED'
   and lower(btrim(coalesce(media_language,'')))=lower(btrim($2))
   and lower(btrim(coalesce(media_variant,'')))=lower(btrim($3)))
"""

# A LIVE event without seconds (the tile does not know when the shutter was pressed) is timed from the scan's own
# start on the server: the photo reaching the reader, a little after the shutter.
EVENT_SQL = """insert into tcg.scan_sell_events(owner_id,run_id,inventory_id,event,seconds,price_minor,offer,created_by_user_id)
values($1,$2,$3,$4,
  coalesce($5, case when $4='LIVE' then (select least(3600, greatest(0, extract(epoch from clock_timestamp()
    - coalesce(r.started_at, r.created_at))))::int from tcg.recognition_runs r where r.id=$2 and r.owner_id=$1) end),
  $6,$7,$8)"""

REPORT_SQL = """
with e as (select * from tcg.scan_sell_events where created_at >= now() - make_interval(hours => $1))
select
  count(distinct run_id) filter (where event='OFFERED')::int as offered,
  count(distinct run_id) filter (where event='TAPPED')::int as tapped,
  count(distinct run_id) filter (where event='UNDONE')::int as undone,
  count(distinct run_id) filter (where event='LIVE')::int as live,
  count(distinct run_id) filter (where event='FAILED')::int as failed,
  (select count(distinct s.run_id)::int from e s join e l on l.run_id=s.run_id and l.event='LIVE'
    where s.event='STOPPED' and s.created_at <= l.created_at + interval '1 minute') as stopped_within_a_minute,
  percentile_cont(0.5) within group (order by seconds) filter (where event='LIVE') as median_seconds_scan_to_live,
  percentile_cont(0.9) within group (order by seconds) filter (where event='LIVE') as p90_seconds_scan_to_live
from e
"""


def allowed_owner(settings: Any, owner_id: Any, founder: bool) -> bool:
    from .pilot_access import founders_automatic  # noqa: PLC0415 - Plan 32 step 2: TCG_PILOTS_LIST_ONLY

    if not getattr(settings, "scan_sell_enabled", False):
        return False
    if founder and founders_automatic(settings):
        return True
    if getattr(settings, "scan_sell_all_sellers", False):
        return True                                     # every seller; the offer rules and /sell checks still apply
    listed = {str(o).lower() for o in (getattr(settings, "scan_sell_owner_ids", ()) or ())}
    return str(owner_id).lower() in listed


def _flag_kind(paid_check: Any) -> str | None:
    """None (no flag), "PRINTING" (only the picture step's printing disagreed) or "BLOCK" (anything else).

    Lead's ruling, 12 Dec 2026 (Sunny's scans: the shown answer was the paid reader's own printing four times, and
    only the picture step leaned elsewhere): a printing-only doubt asks the seller to choose the version, never
    preselected; a number or card disagreement, or a flag that does not say what disagreed, blocks Sell."""
    if isinstance(paid_check, str):
        try:
            paid_check = json.loads(paid_check)
        except ValueError:
            return None
    if not isinstance(paid_check, dict) or not paid_check.get("flag"):
        return None
    disagreed = paid_check.get("disagreed")
    if isinstance(disagreed, list) and disagreed and set(disagreed) == {"picture_printing"}:
        return "PRINTING"
    return "BLOCK"


def _flagged(paid_check: Any) -> bool:
    return _flag_kind(paid_check) is not None


def _readers_agree(run: dict, catalogue_id: Any) -> bool:
    live = run.get("free_live")
    if isinstance(live, str):
        try:
            live = json.loads(live)
        except ValueError:
            live = None
    if not isinstance(live, dict) or not live.get("used"):
        return False
    return str(live.get("candidate_id")) == str(catalogue_id) == str(run.get("top_catalogue_id"))


def library_enabled() -> bool:
    """Sell on a library printing with no catalogue card yet (Fable, 12 Dec 2026; run 78d9d0ae): the tap creates the
    catalogue card through the existing add-from-library path (tcg.materialize_reference_printing, idempotent), then
    sells. TCG_SCAN_SELL_LIBRARY_ENABLED, off by default; off, such a printing says NOT_IN_CATALOGUE."""
    import os  # noqa: PLC0415
    return (os.getenv("TCG_SCAN_SELL_LIBRARY_ENABLED") or "").strip().casefold() in {"1", "true", "yes", "on"}


# The library printing itself, released, with its certain finish (as the add-from-library path would record it) and
# how many printings of the same card the library holds (same number and name, by set and language).
LIBRARY_SQL = """
select c.name, c.card_number, c.rarity, c.language, s.name as set_name,
       tcg.reference_certain_finish(c.provider, c.system_code, c.language, c.provider_id) as finish,
       (select count(distinct (o.set_id, lower(btrim(o.language))))
          from tcg.reference_cards o
         where o.system_code=c.system_code and o.number_key=c.number_key
           and lower(btrim(o.name))=lower(btrim(c.name)))::int as printings
  from tcg.reference_cards c
  join tcg.reference_sets s on s.provider=c.provider and s.system_code=c.system_code and s.language=c.language
   and s.set_id=c.set_id
 where c.provider=$1 and c.system_code=$2 and c.language=$3 and c.provider_id=$4
   and btrim(c.card_number)<>'' and (s.release_date is null or s.release_date<=current_date)
"""
# Duplicate guard: catalogue cards from any source with the same game, number and language. Exactly one, of the same
# finish, is the card itself (answered as it); several, or one of another finish, are left to the seller (Add and
# search), never a new card beside them.
EXISTING_SQL = """
select p.id, p.variant
  from tcg.catalogue_products p
  join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
 where p.product_type='CARD' and pr.system_code=$1
   and upper(btrim(p.card_number))=upper(btrim($2)) and lower(btrim(p.language))=lower(btrim($3))
 limit 5
"""
GAME_BY_SYSTEM = {"POKEMON_TCG": "Pokemon", "ONE_PIECE_CARD_GAME": "One Piece",
                  "DRAGON_BALL_SUPER_MASTERS": "Dragon Ball Super Masters",
                  "DRAGON_BALL_SUPER_FUSION_WORLD": "Dragon Ball Super Fusion World"}


async def library_answer(connection, ref: "ReferenceSelection") -> tuple[dict | None, Any, str | None]:
    """(virtual product, existing catalogue id, reason) for a library printing with no verified catalogue card."""
    if ref.system_code not in GAME_BY_SYSTEM:
        return None, None, "NOT_IN_CATALOGUE"
    row = await connection.fetchrow(LIBRARY_SQL, ref.provider, ref.system_code, ref.language or "", ref.provider_id)
    if row is None:
        return None, None, "NOT_IN_CATALOGUE"
    lib = dict(row)
    finish = (lib.get("finish") or "Unknown").strip()
    existing = [dict(r) for r in await connection.fetch(EXISTING_SQL, ref.system_code, lib["card_number"], lib["language"])]
    if existing:
        same = [r for r in existing if str(r.get("variant") or "").strip().casefold() == finish.casefold()]
        if len(existing) == 1 and same:
            return None, same[0]["id"], None
        return None, None, "CHECK_EXISTING_CARD"
    product = {"id": None, "product_type": "CARD", "game": GAME_BY_SYSTEM[ref.system_code], "name": lib["name"],
               "set_name": lib["set_name"], "card_number": lib["card_number"], "variant": finish,
               "language": lib["language"], "printings": int(lib.get("printings") or 1)}
    return product, None, None


def picture_as_at_sell_enabled() -> bool:
    """12 Dec 2026 (owner's live test, run 116620f7, ST26-005): the tile said "No shop picture" for a card whose
    listing picture exists or is made at Sell. TCG_SCAN_SELL_PICTURE_AS_AT_SELL, off by default."""
    import os  # noqa: PLC0415
    return (os.getenv("TCG_SCAN_SELL_PICTURE_AS_AT_SELL") or "").strip().casefold() in {"1", "true", "yes", "on"}


# The card's shop picture in the language the seller chose on the chips, or in any language while the card's own
# language is still unknown (the catalogue row has none), for the same finish.
PICTURE_ANY_LANGUAGE_SQL = """
select exists(select 1 from tcg.media_assets
 where catalogue_id=$1 and scope='CANONICAL_CARD' and side='FRONT'
   and rights_tier='STOREFRONT_ALLOWED' and source_status='ACTIVE' and revoked_at is null
   and approval_status<>'REJECTED'
   and lower(btrim(coalesce(media_variant,'')))=lower(btrim($2)))
"""


async def picture_at_sell(connection, product: dict, chosen_language: str | None) -> bool:
    """Will this card have a listing picture when it is sold? The same question Sell answers
    (stock_listing_image.ensure_stock_image): its shop picture in the copy's language, or the one verified library
    picture of that printing, which Sell makes into the stock picture (owner rule 29 Nov 2026). Never raises."""
    try:
        variant = str(product.get("variant") or "")
        language = clean_language(product.get("language")) or clean_language(chosen_language) or ""
        if language:
            if await connection.fetchval(PICTURE_SQL, product["id"], language, variant):
                return True
        elif await connection.fetchval(PICTURE_ANY_LANGUAGE_SQL, product["id"], variant):
            return True
        from .stock_listing_image import _reference_url  # noqa: PLC0415
        return bool(await _reference_url(connection, {"id": "scan-sell", "catalogue_id": product["id"],
                                                      "language": language or None}))
    except Exception as exc:  # noqa: BLE001 - the tile falls back to "no shop picture yet"
        log.warning("SCAN_SELL_PICTURE_CHECK_FAILED catalogue_id=%s type=%s", product.get("id"), type(exc).__name__)
        return False


def slabs_enabled() -> bool:
    """Sell on a slab scan (12 Dec 2026): TCG_SCAN_SELL_SLABS_ENABLED and option A (a matching PSA/ACE record
    verifies the slab, TCG_SLAB_CERT_VERIFIES_ENABLED) must both be on. Off by default."""
    import os  # noqa: PLC0415
    from . import slab_cert_verify  # noqa: PLC0415
    own = (os.getenv("TCG_SCAN_SELL_SLABS_ENABLED") or "").strip().casefold() in {"1", "true", "yes", "on"}
    return own and slab_cert_verify.enabled()


def decide(product: dict | None, run: dict | None, *, version_tapped: bool, price_minor: int | None,
           price_label: str | None, picture: bool, slabs: bool = False) -> dict[str, Any]:
    """The tile's offer for one scanned card. Pure: everything it needs is passed in."""
    answer: dict[str, Any] = {"offer": "ADD_ONLY", "reasons": [], "missing": [], "price_minor": None,
                              "price_label": None, "condition": CONDITION_DEFAULT,
                              "picture": "READY" if picture else "NONE", "grace_seconds": GRACE_SECONDS}
    if product is None or run is None:
        answer["reasons"].append("NOT_FOUND")
        return answer
    if product.get("product_type") != "CARD":
        answer["reasons"].append("NOT_A_CARD")
        return answer
    if str(run.get("object_type") or "").upper() == "GRADED_CARD":
        if not slabs or (clean_language(product.get("language")) or "").casefold() == KOREAN:
            answer["reasons"].append("GRADED_SLAB" if not slabs else "KOREAN")  # Part 4b; Korean never sold
            return answer
        # 12 Dec 2026: a slab is identified by its certificate, not by printing tiles. Sell is offered; the slab
        # is verified at Add by its grader's record (option A) and the tile sells it only if it came back
        # VERIFIED_GRADED (scan-sell.js reads it back). A raw card's Near Mint price never stands for a slab:
        # the seller sets the slab's price. The grader's photo saved at Add is its listing picture.
        answer.update({"offer": "SELL", "graded": True, "condition": None, "picture": "READY"})
        answer["reasons"].append("SLAB_VERIFIED_AT_ADD")
        answer["missing"].append("price")
        return answer
    if (clean_language(product.get("language")) or "").casefold() == KOREAN:
        answer["reasons"].append("KOREAN")              # owner rule 7 Dec: kept, never sold
        return answer
    flag = _flag_kind(run.get("paid_check"))
    if flag == "BLOCK":
        answer["reasons"].append("PAID_CHECK_FLAGGED")  # R6: number or card disagreed: Add and version tiles only
        return answer
    single = int(product.get("printings") or 0) <= 1
    # A printing-only flag: the readers' agreement no longer settles the printing; the seller's tap does.
    agree = _readers_agree(run, product.get("id")) and flag != "PRINTING"
    if not (single or version_tapped or agree):
        answer["offer"] = "VERSIONS"
        answer["reasons"].append("PRINTING_FLAGGED" if flag == "PRINTING" else "PRINTING_NOT_CERTAIN")
        return answer
    answer["reasons"].append("SINGLE_PRINTING" if single else "VERSION_TAPPED" if version_tapped else "READERS_AGREE")
    if str(product.get("variant") or "").strip().casefold() not in KNOWN_FINISHES:
        answer["missing"].append("finish")
    if not clean_language(product.get("language")):
        answer["missing"].append("language")
    if isinstance(price_minor, int) and price_minor >= 100 and "finish" not in answer["missing"]:
        answer["price_minor"], answer["price_label"] = price_minor, price_label
    else:
        answer["missing"].append("price")
        if "finish" not in answer["missing"] and under_minimum(price_minor):
            answer["guide_minor"] = under_minimum(price_minor)   # "Guide £0.13 (under £1 minimum): set your price"
    answer["offer"] = "SELL"
    return answer


async def _price(connection, product: dict, owner_id: Any) -> tuple[int | None, str | None]:
    """The value the Sell sheet would pre-fill for a Near Mint copy of this card (the one-price rule)."""
    from .inventory_reference_values import add_shared_reference_values  # noqa: PLC0415
    item = {"id": None, "owner_id": owner_id, "catalogue_id": product["id"], "product_type": "CARD",
            "variant": product.get("variant"), "language": product.get("language"),
            "catalogue_language": product.get("language"), "condition": CONDITION_DEFAULT,
            "grading_company": None, "grade": None, "seal_status": None, "name": product.get("name"),
            "set_name": product.get("set_name"), "card_number": product.get("card_number")}
    try:
        await add_shared_reference_values(connection, [item])
    except Exception as exc:  # noqa: BLE001 - no price shown, the seller types one
        log.warning("SCAN_SELL_PRICE_FAILED catalogue_id=%s type=%s", product.get("id"), type(exc).__name__)
        return None, None
    value = item.get("market_value_minor")
    label = (item.get("reference_value") or {}).get("label") if isinstance(item.get("reference_value"), dict) else None
    return (int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None), label


class ReferenceSelection(BaseModel):
    """A library printing the scanner shows (a paid-run provider row or a search pick): its supplier identity."""
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(min_length=1, max_length=80)
    system_code: str = Field(min_length=1, max_length=80)
    language: str = Field(default="", max_length=40)
    provider_id: str = Field(min_length=1, max_length=160)


# 12 Dec 2026 (owner's Garp OP12-056 scan, run 78d9d0ae): every pick on the sheet was a library printing with no
# catalogue id, so no Sell and no reason was shown, though the printing has a catalogue card it is verified to. The
# library printing is answered as the catalogue card it is verified to; read only, nothing is created here (Add still
# links it as before).
REFERENCE_CATALOGUE_SQL = """
select m.catalogue_id
from tcg.provider_catalogue_mappings m
where m.source_provider=$1 and m.system_code=$2 and m.provider_id=$3
  and m.provider_entity_type='CARD_PRINTING' and m.match_status='VERIFIED'
  and (m.provider_language='' or m.provider_language=$4)
order by (m.provider_variant_key='') desc, m.verified_at desc nulls last, m.id
limit 1
"""


class ReadyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID
    catalogue_id: UUID | None = None
    reference: ReferenceSelection | None = None
    version_tapped: bool = False
    # The seller's chip choice when the finish or the language was missing (asked on the tile).
    finish: str | None = Field(default=None, max_length=40)
    language: str | None = Field(default=None, max_length=40)


def under_minimum(price_minor: Any) -> int | None:
    """A guide price that exists but is under the £1 selling minimum (shown, never pre-filled; 11 Dec 2026)."""
    if isinstance(price_minor, int) and not isinstance(price_minor, bool) and 0 < price_minor < 100:
        return price_minor
    return None


def likely_version(versions: list[dict]) -> str | None:
    """The printing the picture clearly points at, or None (then none is preselected: never a silent pick)."""
    scored = sorted((float(v["visual"]), str(v["catalogue_id"])) for v in versions
                    if isinstance(v.get("visual"), (int, float)) and not isinstance(v.get("visual"), bool))
    if len(versions) < 2 or not scored:
        return None
    top_visual, top_id = scored[-1]
    runner_up = scored[-2][0] if len(scored) > 1 else 0.0
    return top_id if top_visual >= LIKELY_MIN_VISUAL and top_visual - runner_up >= LIKELY_MIN_GAP else None


def version_label(row: dict) -> str:
    parts = [str(row.get(k) or "").strip() for k in ("set_name", "language", "variant")]
    return " · ".join(p for p in parts if p)


def chosen_sibling(product: dict, siblings: list[dict], *, finish: str | None, language: str | None) -> dict | None:
    """The version of this card with the chosen finish and/or language, or None when there is no such entry."""
    want_finish = (finish or product.get("variant") or "").strip().casefold()
    want_language = (clean_language(language) or clean_language(product.get("language")) or "").casefold()
    for row in siblings:
        if (str(row.get("variant") or "").strip().casefold() == want_finish
                and (clean_language(row.get("language")) or "").casefold() == want_language):
            return row
    return None


def chip_options(product: dict, siblings: list[dict]) -> dict[str, list[str]]:
    """The finishes and languages this card exists in (known values only), for the tile's chips."""
    finishes = sorted({str(r.get("variant")).strip() for r in siblings
                       if str(r.get("variant") or "").strip().casefold() in KNOWN_FINISHES})
    languages = sorted({clean_language(r.get("language")) for r in siblings if clean_language(r.get("language"))
                        and (clean_language(r.get("language")) or "").casefold() != KOREAN})
    return {"finish": finishes, "language": languages}


class SellEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID
    event: Literal["OFFERED", "TAPPED", "UNDONE", "LIVE", "STOPPED", "FAILED"]
    inventory_id: UUID | None = None
    seconds: int | None = Field(default=None, ge=0, le=3600)
    price_minor: int | None = Field(default=None, ge=0, le=100_000_000)
    offer: Literal["SELL", "VERSIONS", "ADD_ONLY"] | None = None


router = APIRouter(tags=["scan-sell"])


@router.post("/api/v1/owner/scan-sell/ready")
async def ready(payload: ReadyRequest, request: Request,
                user: Annotated[AuthenticatedUser, Depends(require_user)],
                access: Annotated[dict, Depends(require_owner_portal_request)]) -> dict[str, Any]:
    from .access_control import is_founder  # noqa: PLC0415
    settings = get_settings()
    owner_id = access["owner_id"]
    if not allowed_owner(settings, owner_id, is_founder(access)):
        # SWITCHED_OFF: off for everyone (the tile shows nothing). NOT_FOR_THIS_ACCOUNT: on, but not yet for this
        # seller (the tile says so, 11 Dec 2026).
        reason = "NOT_FOR_THIS_ACCOUNT" if getattr(settings, "scan_sell_enabled", False) else "SWITCHED_OFF"
        return {"offer": "OFF", "reasons": [reason], "missing": [], "grace_seconds": GRACE_SECONDS}
    options: dict[str, list[str]] = {"finish": [], "language": []}
    if payload.catalogue_id is None and payload.reference is None:
        raise HTTPException(422, "catalogue_id or reference is required")
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        catalogue_id = payload.catalogue_id
        if catalogue_id is None:
            ref = payload.reference
            catalogue_id = await connection.fetchval(REFERENCE_CATALOGUE_SQL, ref.provider, ref.system_code,
                                                     ref.provider_id, ref.language or "")
            library = None
            if catalogue_id is None and library_enabled():
                library, catalogue_id, why_not = await library_answer(connection, ref)
            else:
                why_not = None if catalogue_id is not None else "NOT_IN_CATALOGUE"
            if catalogue_id is None and library is None:
                # The tile says why (owner rule): this printing has no catalogue card to sell yet.
                return {"offer": "ADD_ONLY", "reasons": [why_not or "NOT_IN_CATALOGUE"], "missing": [],
                        "catalogue_id": None, "options": options, "grace_seconds": GRACE_SECONDS}
            if library is not None:
                # No catalogue card yet: the tap creates it (add-from-library) and then sells. It has no market
                # snapshot until the pricing run reaches it, so the seller sets the price (the tile says so).
                run_row = await connection.fetchrow(RUN_SQL, payload.run_id, owner_id)
                answer = decide(library, dict(run_row) if run_row else None, version_tapped=payload.version_tapped,
                                price_minor=None, price_label=None, picture=True, slabs=slabs_enabled())
                if answer["offer"] == "VERSIONS":       # no catalogue versions to list: the tap of the pick decides
                    answer.update({"offer": "ADD_ONLY", "reasons": ["NOT_IN_CATALOGUE"]})
                answer.update({"catalogue_id": None, "options": options, "creates_catalogue_card": True,
                               "no_value_yet": True})
                return answer
        product_row = await connection.fetchrow(PRODUCT_SQL, catalogue_id)
        run_row = await connection.fetchrow(RUN_SQL, payload.run_id, owner_id)
        product = dict(product_row) if product_row else None
        price_minor = price_label = None
        picture = False
        if product is not None and product.get("product_type") == "CARD":
            siblings = [dict(r) for r in await connection.fetch(SIBLINGS_SQL, product["id"])]
            options = chip_options(product, siblings)
            if payload.finish or payload.language:
                chosen = chosen_sibling(product, siblings, finish=payload.finish, language=payload.language)
                if chosen is not None and str(chosen["id"]) != str(product["id"]):
                    sibling_row = await connection.fetchrow(PRODUCT_SQL, chosen["id"])
                    if sibling_row is not None:
                        product = dict(sibling_row)
            if not clean_language(product.get("language")):
                hint = clean_language(await connection.fetchval(LANGUAGE_HINT_SQL, payload.run_id, owner_id,
                                                                product["id"])) or clean_language(payload.language)
                if hint:
                    product = {**product, "language": hint}
            price_minor, price_label = await _price(connection, product, owner_id)
            language = clean_language(product.get("language")) or ""
            picture = bool(await connection.fetchval(PICTURE_SQL, product["id"], language,
                                                     str(product.get("variant") or "")))
            if not picture and picture_as_at_sell_enabled():
                picture = await picture_at_sell(connection, product, payload.language)
    # A finish or language chip never stands in for the version choice: it is only offered once Sell is.
    answer = decide(product, dict(run_row) if run_row else None,
                    version_tapped=payload.version_tapped,
                    price_minor=price_minor, price_label=price_label, picture=picture, slabs=slabs_enabled())
    answer["catalogue_id"] = str(product["id"]) if product else None
    answer["options"] = options
    if answer["offer"] == "VERSIONS" and product is not None:
        answer["versions"] = await _versions(request, user, product, payload.run_id, owner_id)
        # A printing the picture check doubted is never preselected (12 Dec 2026).
        answer["likely_catalogue_id"] = (None if "PRINTING_FLAGGED" in answer["reasons"]
                                         else likely_version(answer["versions"]))
    return answer


async def _versions(request: Request, user: AuthenticatedUser, product: dict, run_id: UUID,
                    owner_id: Any) -> list[dict[str, Any]]:
    """Each printing of the card with its own price and picture, for the tile's in-place version tiles."""
    out: list[dict[str, Any]] = []
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        for row in [dict(r) for r in await connection.fetch(VERSIONS_SQL, product["id"], run_id)]:
            price_minor, price_label = await _price(connection, row, owner_id)
            language = clean_language(row.get("language")) or ""
            picture = bool(await connection.fetchval(PICTURE_SQL, row["id"], language, str(row.get("variant") or "")))
            out.append({"catalogue_id": str(row["id"]), "label": version_label(row), "set_name": row.get("set_name"),
                        "card_number": row.get("card_number"), "language": row.get("language"),
                        "variant": row.get("variant"), "picture": picture,
                        "price_minor": price_minor if isinstance(price_minor, int) and price_minor >= 100 else None,
                        "guide_minor": under_minimum(price_minor),
                        "price_label": price_label,
                        "visual": float(row["visual"]) if row.get("visual") is not None else None})
    return out


@router.post("/api/v1/owner/scan-sell/events", status_code=202)
async def record_event(payload: SellEvent, request: Request,
                       user: Annotated[AuthenticatedUser, Depends(require_user)],
                       access: Annotated[dict, Depends(require_owner_portal_request)]) -> dict[str, Any]:
    """One step of the tile's trail. Never blocks selling: the tile ignores failures."""
    async with user_connection(request.app.state.db_pool, user.user_id,
                               getattr(request.state, "request_id", None) or f"scan-sell:{uuid4()}") as connection:
        await connection.execute(EVENT_SQL, access["owner_id"], payload.run_id, payload.inventory_id, payload.event,
                                 payload.seconds, payload.price_minor, payload.offer, user.user_id)
    return {"kept": 1}


@router.get("/api/v1/founder/scan-sell/report", dependencies=[Depends(require_platform_admin_request)])
async def report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                 hours: int = Query(default=168, ge=1, le=2160)) -> dict[str, Any]:
    """How "Sell for £X" is used: offered, tapped, undone, stopped within a minute, seconds from scan to live."""
    async with user_connection(request.app.state.db_pool, user.user_id,
                               getattr(request.state, "request_id", None) or f"scan-sell-report:{uuid4()}") as connection:
        await require_platform_admin(connection)
        row = await connection.fetchrow(REPORT_SQL, hours)
    return {"hours": hours, "at": datetime.now(timezone.utc).isoformat(), **(dict(row) if row else {})}
