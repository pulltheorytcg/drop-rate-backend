"""R7c silent shadow (R7c live part 3, 12 Dec 2026): the free scanner's own recipe on live scans, after the answer.

After a founder or test account's scan answer has been sent (a background task, like the free reader's run_shadow),
the photo goes through R7c exactly as test scoring 2 scored it (backend/app/r7c.py) and the result is kept on the
scan row as ``provider_evidence.r7c_shadow``. It is never shown, never changes the answer, never raises, and stores
no read text. The founders' health card compares it with the seller's confirmed card (part 4).

Steps (each as the bench did it; scan_bench.run, "vector_data"):
  1. today's free reader first: the live free record (or, without one, the stored free_reader_shadow). When it
     answered, that is R7c's answer and nothing else runs;
  2. the read: today's strip and name texts (the live record's whole texts, or the same three cuts read again) and a
     whole-card read at detector 2000 (the reader's "card" cut) -> all_text = name | strip | whole;
  3. today's text candidates (printings of the first three numbers read, and of the name's longest words) and the
     clean numbers' printings in every game (rule 4, and the game vote's number source);
  4. THE GAME (the lead's choice, 12 Dec: "number, then vote"): the bench scored R7c on each scan's TRUE game, which a
     live scan does not carry. The game is r7c.vote_game: a cleanly read number found in one game, else a set-code
     prefix of one game, else a cleanly read name of one game, else the card's own words, else the picture (the
     photo's nearest pictures in every game's index). An uncertain picture vote (margin under VOTE_UNCERTAIN) leaves
     R7c silent. game and game_by are stored, so the health card can split by them;
  5. the reader's nearest k200 in that game, with the photo's similarity to every text and union candidate (the same
     stored vectors);
  6. r7c.candidates with top-60 agreement, r7c.answer.

Founder and listed test accounts only (live_pre_read.pre_read_allowed). TCG_R7C_SHADOW, off by default: off, nothing is
read or stored. The reader's work runs in its "shadow" lane and its nearest lane, both refused at once while a live
read runs.

20 Dec 2026 (owner's test scans: 35 of 65 shadows were READER_BUSY): an open scan camera sends the reader a pre-read
frame about every 0.4 s, so a live read is running about half the time and one try was not enough. A busy reader
call now waits and tries again (reader_call): a few short waits, then every BUSY_DELAYS_S[-1] seconds, for at most
BUSY_BUDGET_S across the whole shadow. At most MAX_WAITING shadows wait at once (each holds its photo in memory);
past that, and past the budget, the shadow records READER_BUSY as before. Only a busy reply is tried again, never
another failure. The answer was sent before any of this runs, so no seller waits for it. What happened is stored
as ``busy`` (tries again, time waited, why it gave up).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
import time
from typing import Any, Mapping, Sequence

from . import r7c
from .db import user_connection
from .settings import get_settings

log = logging.getLogger(__name__)

VERSION = "r7c-v2"
TRAINED_VERSION = "r7c-v2+t1"    # 19 Dec 2026: the same recipe with the trained number reader's read added (switch)
READ_TIMEOUT_S = 20.0
NEAREST_TIMEOUT_S = 20.0
K = 200                       # recall.VECTOR_KS max: the nearest list R7c's k200 list is cut from
FILL = 0.86                   # version_art_replay.GUIDE_FILL = free_number_reader.STRIP_FILL
WHOLE_DET = 2000              # scan_bench's whole_reader: RapidOCR(det_limit_side_len=2000, det_limit_type="max")
UNION_PER_NAME = 40           # scan_bench.UNION_PER_NAME
UNION_MAX = 80                # scan_bench.UNION_MAX
VOTE_UNCERTAIN = max(r7c.VOTE_MARGINS)   # 0.05: the most cautious threshold the bench measured; silent below it
NAME_CACHE_S = 6 * 3600
BUSY_DELAYS_S = (0.3, 0.5, 0.8, 1.2, 2.0, 3.0, 5.0)   # the wait before each further try; the last one repeats
BUSY_BUDGET_S = 60.0          # the longest one shadow waits on a busy reader, over all its calls
MAX_WAITING = 6               # shadows waiting on a busy reader at once (each holds one photo)

# scan_bench.PRINTINGS_SQL and NAME_SEARCH_SQL, unchanged.
PRINTINGS_SQL = """
select distinct on (image_url, provider_id) provider, provider_id, name, card_number as number, language, image_url, set_id,
       rarity, evidence->>'card_type' as card_type, system_code
from tcg.reference_cards
where upper(card_number) = any($1::text[])
order by image_url, provider_id
limit 40
"""
NAME_SEARCH_SQL = """
select distinct on (image_url) provider, provider_id, name, card_number as number, language, image_url, set_id, rarity,
       system_code
from tcg.reference_cards
where image_url like 'https://%' and name ilike any($1::text[])
order by image_url
limit 60
"""
# The bench's library (scan_bench.FINGERPRINTS_SQL), read only for the URLs at hand: the nearest list's rows (the
# bench kept the last fingerprint row of each URL by id) and the name cache's rows.
URL_ROWS_SQL = """
select distinct on (f.image_url) f.id, f.system_code, f.provider, f.provider_id, f.language, f.image_url,
       r.card_number, r.name, r.set_id, r.rarity
from tcg.recognition_provider_reference_fingerprints f
left join tcg.reference_cards r on r.provider = f.provider and r.provider_id = f.provider_id
where f.image_url = any($1::text[])
order by f.image_url, f.id desc
"""
NAME_KEYS_SQL = """
select distinct on (f.id) f.id, f.system_code, r.name
from tcg.recognition_provider_reference_fingerprints f
left join tcg.reference_cards r on r.provider = f.provider and r.provider_id = f.provider_id
where f.image_url like 'https://%'
order by f.id
"""
ID_ROWS_SQL = """
select distinct on (f.id) f.id, f.system_code, f.provider, f.provider_id, f.language, f.image_url,
       r.card_number, r.name, r.set_id, r.rarity
from tcg.recognition_provider_reference_fingerprints f
left join tcg.reference_cards r on r.provider = f.provider and r.provider_id = f.provider_id
where f.id = any($1::uuid[])
order by f.id
"""
GAMES_SQL = ("select distinct system_code from tcg.reference_cards "
             "where image_url like 'https://%' and system_code is not null order by 1")
STORED_SHADOW_SQL = ("select provider_evidence->'free_reader_shadow' from tcg.recognition_runs "
                     "where id=$1 and owner_id=$2")
RECORD_SQL = """
update tcg.recognition_runs
set provider_evidence=coalesce(provider_evidence,'{}'::jsonb) || jsonb_build_object('r7c_shadow',$1::jsonb)
where id=$2 and owner_id=$3
"""
READS = (PRINTINGS_SQL, NAME_SEARCH_SQL, URL_ROWS_SQL, NAME_KEYS_SQL, ID_ROWS_SQL, GAMES_SQL, STORED_SHADOW_SQL)


def enabled(settings: Any = None) -> bool:
    from .free_number_reader import enabled as reader_enabled  # noqa: PLC0415 - one rule for a usable reader
    settings = settings or get_settings()
    return bool(getattr(settings, "r7c_shadow_enabled", False)) and reader_enabled(settings)


def all_accounts(settings: Any = None) -> bool:
    """20 Dec 2026 (owner): shadow every account's scans (TCG_R7C_SHADOW_ALL_ACCOUNTS), not only founder and listed
    test accounts. Only this shadow widens; nothing else that uses pre_read_allowed changes."""
    settings = settings or get_settings()
    return bool(getattr(settings, "r7c_shadow_all_accounts", False))


# --- The library's name keys (rule 4's clean name lines), cached per process ------------------------------------------

_names: dict[str, Any] = {"at": 0.0, "keys": None}
_names_lock = threading.Lock()


def name_index(rows: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str], list[str]]:
    """scan_bench's name_rows, as fingerprint ids: (game, base name) -> the first UNION_PER_NAME ids, in id order."""
    out: dict[tuple[str, str], list[str]] = {}
    for r in rows:
        key = (r.get("system_code"), r7c.base_name(r.get("name")))
        ids = out.setdefault(key, [])
        if len(ids) < UNION_PER_NAME:
            ids.append(str(r["id"]))
    return out


async def name_keys(connection: Any, now: float | None = None) -> dict[tuple[str, str], list[str]]:
    now = time.monotonic() if now is None else now
    if _names["keys"] is None or now - _names["at"] > NAME_CACHE_S:
        rows = await connection.fetch(NAME_KEYS_SQL)
        with _names_lock:
            _names.update(keys=name_index(rows), at=now)
    return _names["keys"]


# --- Pure helpers ---------------------------------------------------------------------------------------------------


def library_row(r: Mapping[str, Any]) -> dict[str, Any]:
    """A fingerprint row as the bench's library holds it (card_number, and number for the union's rows)."""
    return {"provider": r.get("provider"), "provider_id": r.get("provider_id"), "name": r.get("name"),
            "language": r.get("language"), "image_url": r.get("image_url"), "set_id": r.get("set_id"),
            "rarity": r.get("rarity"), "system_code": r.get("system_code"), "card_number": r.get("card_number"),
            "number": r.get("card_number")}


def all_text(name_text: str, strip_text: str, whole_text: str) -> str:
    return " | ".join(t for t in (name_text, strip_text, whole_text) if t)


def trained_enabled(settings: Any) -> bool:
    return bool(getattr(settings, "r7c_trained_strip_enabled", False))


def trained_text(reply: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """The trained reader's number text from a /v1/read reply, by free_number_reader.texts_from_reply's rule (strip
    lines, then the lower part's lines the strip did not have), or (None, why it is missing)."""
    reads = reply.get("reads") or {}
    strip = reads.get(f"strip@{FILL}") or {}
    lower = reads.get(f"lower@{FILL}") or {}
    if not isinstance(strip.get("trained_lines"), list):
        return None, str(strip.get("trained_error") or "TRAINED_NOT_RETURNED")[:40]
    strip_lines = [str(x) for x in strip.get("trained_lines") or [] if str(x).strip()]
    lower_lines = lower.get("trained_lines") if isinstance(lower.get("trained_lines"), list) else []
    extra = [str(x) for x in lower_lines if str(x).strip() and str(x) not in strip_lines]
    return " | ".join(strip_lines + extra), None


def with_trained(text: str, trained: str | None) -> tuple[str, dict[str, Any]]:
    """(the text R7c decides on, what the trained read did). Fail closed: when both reads hold a clean full number
    and they share none, the reads disagree and R7c stays silent (the caller raises). Otherwise the trained read is
    added as one more line of text: its clean numbers widen rule 4's union and rule 1 checks against both reads."""
    stock = r7c.clean_numbers(text)
    note: dict[str, Any] = {"stock_numbers": sorted(stock)[:4]}
    if trained is None:
        return text, {**note, "used": False}
    mine = r7c.clean_numbers(trained)
    note.update(numbers=sorted(mine)[:4], agree=bool(stock & mine) if stock and mine else None)
    if stock and mine and not stock & mine:
        return text, {**note, "used": False, "disagree": True}
    if not trained.strip():
        return text, {**note, "used": False}
    return " | ".join(t for t in (text, trained) if t), {**note, "used": True, "added": bool(mine - stock)}


def name_words(name_text: str) -> list[str]:
    """scan_bench: the name read's three longest words of five letters or more."""
    import re  # noqa: PLC0415
    return sorted({w for w in re.findall(r"[A-Za-z]{5,}", name_text or "")}, key=len, reverse=True)[:3]


def confirmed_by(chosen: Mapping[str, Any]) -> str:
    """Which check carried R7c's confirmation: number, name or set (the largest weighted part; vector_recipe.checker)."""
    a = chosen.get("agreement") or {}
    parts = {k: r7c.WEIGHTS[k] * float(a.get(k) or 0.0) for k in ("number", "name", "set")}
    return max(parts, key=parts.get) if any(parts.values()) else "none"


def today_of(record: Mapping[str, Any] | None) -> bool:
    return bool(record) and bool(record.get("would_accept")) and bool(record.get("snapped_number"))


def choose_game(per_game: Mapping[str, Sequence[Mapping[str, Any]]], number_games: Sequence[str],
                name_games: Sequence[str], text: str) -> tuple[dict[str, Any], bool]:
    """(the vote, final?): a vote by number, prefix, name or words is final without pictures; a picture vote needs
    every game's nearest list (per_game) and is final only when certain."""
    vote = r7c.vote_game(per_game, number_games, name_games, text=text)
    return vote, not str(vote.get("by") or "").startswith("picture")


# --- The run --------------------------------------------------------------------------------------------------------


async def reader_post(settings: Any, path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
    import httpx  # noqa: PLC0415
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(str(settings.ocr_reader_url).rstrip("/") + path, json=dict(body),
                                         headers={"X-OCR-Reader-Key": str(settings.ocr_reader_secret)})
        payload = response.json() if "json" in response.headers.get("content-type", "") else {}
        return response.status_code, payload if isinstance(payload, dict) else {}
    except Exception as exc:  # noqa: BLE001 - recorded, never raised
        return 0, {"error": type(exc).__name__}


class Silent(Exception):
    """R7c could not look: the reason is stored and the shadow is silent."""


def is_busy(status: int, body: Mapping[str, Any]) -> bool:
    return status == 503 and str(body.get("error") or "").startswith("BUSY")


def _busy(status: int, body: Mapping[str, Any], what: str) -> Silent:
    if is_busy(status, body):
        return Silent("READER_BUSY")
    return Silent(f"{what}_{body.get('error') or status}")


_waiting = {"n": 0}


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def reader_call(settings: Any, path: str, body: Mapping[str, Any], timeout: float,
                      busy: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """reader_post, tried again while the reader is busy with a live read (module note, 20 Dec 2026). ``busy`` is
    this shadow's own tally, shared by its calls: one budget for the whole shadow."""
    status, reply = await reader_post(settings, path, body, timeout)
    if not is_busy(status, reply):
        return status, reply
    if _waiting["n"] >= MAX_WAITING:
        busy["gave_up"] = "QUEUE_FULL"
        return status, reply
    _waiting["n"] += 1
    try:
        while True:
            delay = BUSY_DELAYS_S[min(int(busy.get("retries") or 0), len(BUSY_DELAYS_S) - 1)]
            if float(busy.get("waited_s") or 0.0) + delay > BUSY_BUDGET_S:
                busy["gave_up"] = "TIME"
                return status, reply
            await _sleep(delay)
            busy["waited_s"] = round(float(busy.get("waited_s") or 0.0) + delay, 2)
            busy["retries"] = int(busy.get("retries") or 0) + 1
            status, reply = await reader_post(settings, path, body, timeout)
            if not is_busy(status, reply):
                return status, reply
    finally:
        _waiting["n"] -= 1


async def shadow(pool: Any, user_id: Any, request_id: str, *, owner_id: Any, run_id: Any, data: bytes,
                 record: Mapping[str, Any] | None, settings: Any = None) -> dict[str, Any] | None:
    """R7c's answer for one scan (None when the account is not a founder or test account, unless every account is
    shadowed: all_accounts). Raises only on a database
    failure; run() catches everything."""
    from .free_number_reader import _candidates, _prefixes, name_agrees, restricted_numbers, texts_from_reply  # noqa: PLC0415
    from .free_number_reader import number_forms  # noqa: PLC0415
    from .live_pre_read import pre_read_allowed  # noqa: PLC0415
    settings = settings or get_settings()
    began = time.perf_counter()
    ms: dict[str, float] = {}
    busy: dict[str, Any] = {}

    def lap(name: str, since: float) -> float:
        now = time.perf_counter()
        ms[name] = round((now - since) * 1000, 1)
        return now
    async with user_connection(pool, user_id, request_id) as connection:
        listed = bool(await pre_read_allowed(connection, settings))
        if not listed and not all_accounts(settings):
            return None
        if record is None or "would_accept" not in record:
            stored = await connection.fetchval(STORED_SHADOW_SQL, run_id, owner_id)
            record = json.loads(stored) if isinstance(stored, str) else (stored or None)
    use_trained = trained_enabled(settings)
    out: dict[str, Any] = {"version": TRAINED_VERSION if use_trained else VERSION, "by": None, "answer": None, "number": None, "confirmed_by": None,
                           "game": None, "game_by": None, "veto": None, "reason": None, "error": None,
                           "today_known": record is not None,
                           # Whose scan: a founder or listed test account, or (all accounts on) any other seller.
                           "account": "listed" if listed else "seller"}
    # 1. Today's free reader first.
    if today_of(record):
        number = str(record["snapped_number"])
        pick = record.get("picture_pick") or {}
        name = pick.get("name") if record.get("accepted_by") in ("PICTURE", "VARIANT_PICTURE") else None
        if not name:
            text = f"{record.get('name_text') or ''} | {record.get('strip_text') or ''} | {record.get('name_band_text') or ''}"
            async with user_connection(pool, user_id, request_id, readonly_snapshot=True) as connection:
                names = (await _candidates(connection, [number])).get(number) or set()
            agreeing = sorted(n for n in names if name_agrees(text, [n]))
            name = agreeing[0] if agreeing else None
        out.update(by="today", answer={"number": number, "name": name}, number=number,
                   confirmed_by=f"today:{record.get('accepted_by') or 'NAME'}",
                   ms=round((time.perf_counter() - began) * 1000, 1))
        return out
    try:
        # 2. The read: today's texts when the live record has them whole, else the same cuts again, and the card.
        mark = time.perf_counter()
        texts = (record or {}).get("_texts") if isinstance((record or {}).get("_texts"), dict) else None
        cuts = [{"name": "card", "fill": FILL, "det": WHOLE_DET}]
        if texts is None or use_trained:
            # With the trained reader on, the number cuts are read again even when today's texts are whole: the
            # stock text R7c uses is still today's (below); only the trained lines are taken from this read.
            cuts = [{"name": "strip", "fill": FILL}, {"name": "name", "fill": FILL},
                    {"name": "lower", "fill": FILL}] + cuts
            if use_trained:
                cuts[0]["trained"] = cuts[2]["trained"] = True
        status, reply = await reader_call(settings, "/v1/read", {"image_b64": base64.b64encode(data).decode("ascii"),
                                                                 "cuts": cuts, "lane": "shadow"}, READ_TIMEOUT_S, busy)
        if status != 200:
            raise _busy(status, reply, "READ")
        whole = (reply.get("reads") or {}).get(f"card@{FILL}@det{WHOLE_DET}") or {}
        whole_text = " | ".join(str(x) for x in whole.get("lines") or [])
        mark = lap("read", mark)
        async with user_connection(pool, user_id, request_id, readonly_snapshot=True) as connection:
            prefixes = await _prefixes(connection)
            if texts is None:
                got = texts_from_reply(reply, prefixes)
                texts = {"strip": got["strip_text"], "name": got["name_text"]}
            strip_text, name_text = str(texts.get("strip") or ""), str(texts.get("name") or "")
            text = all_text(name_text, strip_text, whole_text)
            if use_trained:
                extra_text, missing = trained_text(reply)
                text, note = with_trained(text, extra_text)
                out["trained"] = {**note, **({"error": missing} if missing else {})}
                if note.get("disagree"):
                    raise Silent("READS_DISAGREE")
            # 3. Today's text candidates (scan_bench pool_rows, without the hash rows) and the clean numbers' rows.
            reads = restricted_numbers(strip_text, prefixes)
            text_cands: list[dict[str, Any]] = []
            for number in dict.fromkeys(reads[:3]):
                text_cands += [{**dict(r), "source": "text_number"}
                               for r in await connection.fetch(PRINTINGS_SQL, number_forms(number))]
            words = name_words(name_text)
            if words:
                text_cands += [{**dict(r), "source": "text_name"}
                               for r in await connection.fetch(NAME_SEARCH_SQL, [f"%{w}%" for w in words])]
            all_union: list[dict[str, Any]] = []
            for clean in sorted(r7c.clean_numbers(text))[:4]:
                all_union += [dict(r) for r in await connection.fetch(PRINTINGS_SQL,
                                                                      number_forms(r7c.lookup_forms(clean)))]
            keys = await name_keys(connection)
            games = [str(r["system_code"]) for r in await connection.fetch(GAMES_SQL)]
        name_lines = {g: r7c.clean_name_lines(text, lambda k, g=g: (g, k) in keys) for g in games}
        number_games = sorted({str(r["system_code"]) for r in all_union if r.get("system_code")})
        name_games = [g for g, lines in name_lines.items() if lines]
        mark = lap("lookups", mark)
        # 4. The game: by the read alone when it can; else every game's pictures.
        vote, final = choose_game({}, number_games, name_games, text)
        b64 = base64.b64encode(data).decode("ascii")
        per_game: dict[str, list] = {}
        want_sims = [str(r.get("image_url")) for r in text_cands + all_union if r.get("image_url")]
        sims: dict[str, Any] = {}
        if not final:
            status, many = await reader_call(settings, "/v1/features/nearest", {
                "indexes": games, "k": K, "fill": FILL, "image_b64": b64}, NEAREST_TIMEOUT_S, busy)
            if status != 200:
                raise _busy(status, many, "NEAREST")
            per_game = {g: v.get("nearest") or [] for g, v in (many.get("by_index") or {}).items()
                        if v.get("status") == 200}
            vote, _ = choose_game(per_game, number_games, name_games, text)
            mark = lap("vote_nearest", mark)
        game = vote.get("voted")
        out.update(game=game, game_by=vote.get("by"), game_margin=vote.get("margin"))
        if not game:
            raise Silent("NO_GAME")
        if r7c.uncertain(vote, VOTE_UNCERTAIN):
            raise Silent("GAME_UNCERTAIN")
        # Rule 4's union in the voted game: the clean numbers' printings, then each clean name line's printings.
        union_ids = [i for key in name_lines.get(game) or () for i in keys.get((game, key), ())]
        async with user_connection(pool, user_id, request_id, readonly_snapshot=True) as connection:
            by_id = {str(r["id"]): library_row(r) for r in await connection.fetch(ID_ROWS_SQL, union_ids)} \
                if union_ids else {}
        union_rows = [r for r in all_union if r.get("system_code") == game]
        union_rows += [by_id[i] for i in union_ids if i in by_id]
        union_rows = union_rows[:UNION_MAX]
        want_sims = list(dict.fromkeys(want_sims + [str(r.get("image_url")) for r in union_rows if r.get("image_url")]))
        # 5. The voted game's nearest k200 (the list the vote already has, or one call), and the candidates' sims.
        status, near = await reader_call(settings, "/v1/features/nearest", {
            "index": game, "k": K, "fill": FILL, "image_b64": b64, "sims_for": want_sims}, NEAREST_TIMEOUT_S, busy)
        if status != 200:
            raise _busy(status, near, "NEAREST")
        nearest = near.get("nearest") or []
        sims = near.get("sims") or {}
        mark = lap("nearest", mark)
        async with user_connection(pool, user_id, request_id, readonly_snapshot=True) as connection:
            url_rows = {str(r["image_url"]): library_row(r) for r in await connection.fetch(
                URL_ROWS_SQL, [str(n.get("url")) for n in nearest])}
        # 6. R7c.
        cands = r7c.candidates(nearest, url_rows, text_cands, sims.get, r7c.live_agreement(text), None, union_rows)
        result = r7c.answer(None, cands, text)
        lap("decide", mark)
        card = result["card"]
        out.update(nearest=len(nearest), union=len(union_rows), text_cands=len(text_cands), veto=result["veto"])
        if card is None:
            out["reason"] = f"VETO_{result['veto'].upper()}" if result["veto"] else "R7C_SILENT"
        else:
            out.update(by="r7c", number=card.get("number"), confirmed_by=confirmed_by(card),
                       answer={k: card.get(k) for k in ("number", "name", "provider_id", "image_url", "system",
                                                        "source", "vrank", "sim")})
    except Silent as why:
        out["reason"] = str(why)[:60]
    if busy:
        out["busy"] = busy
    out.update(ms=round((time.perf_counter() - began) * 1000, 1), ms_parts=ms)
    return out


async def run(pool: Any, user_id: Any, request_id: str, *, owner_id: Any, run_id: Any, data: bytes,
              record: Mapping[str, Any] | None) -> None:
    """Compute and record. Never raises; never touches the answer (it was sent before this runs)."""
    began = time.perf_counter()
    try:
        out = await shadow(pool, user_id, request_id, owner_id=owner_id, run_id=run_id, data=data, record=record)
    except Exception as exc:  # noqa: BLE001 - shadow only
        out = {"version": VERSION, "by": None, "answer": None, "number": None, "confirmed_by": None,
               "error": type(exc).__name__, "ms": round((time.perf_counter() - began) * 1000, 1)}
        log.warning("R7C_SHADOW_FAILED run_id=%s code=%s", run_id, out["error"])
    if out is None:
        return
    try:
        async with user_connection(pool, user_id, request_id) as connection:
            await connection.execute(RECORD_SQL, json.dumps(out, default=str), run_id, owner_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("R7C_SHADOW_NOT_RECORDED run_id=%s code=%s", run_id, type(exc).__name__)


def schedule(background_tasks: Any, request: Any, user: Any, kept: dict[str, Any]) -> None:
    """Queue the R7c shadow after the answer is sent (and after the free reader's shadow). Never raises."""
    try:
        if background_tasks is None or not kept or not kept.get("run_id") or not enabled():
            return
        image = kept.get("image")
        if image is None or not getattr(image, "data", None):
            return
        background_tasks.add_task(run, request.app.state.db_pool, user.user_id, str(request.state.request_id),
                                  owner_id=kept["owner_id"], run_id=kept["run_id"], data=image.data,
                                  record=kept.get("free_record"))
    except Exception as exc:  # noqa: BLE001
        log.warning("R7C_SHADOW_NOT_SCHEDULED code=%s", type(exc).__name__)
