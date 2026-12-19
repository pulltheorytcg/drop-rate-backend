"""Free number reader, stage 0: shadow only (Plan 25, architecture decision 5 Dec 2026).

After a scan's answer has been sent, the photo is read by the internal OCR
reader service (no OCR library is in this API image). The read is checked
against the real set codes of every game, snapped to the nearest valid
collector number, and the name printed on the card is checked against that
number's names. The result is written onto the scan run as
``provider_evidence.free_reader_shadow``. Nothing is shown to the seller and
nothing in the scan depends on it: a timeout or an error is logged and the scan
is untouched. The seller's Right/Wrong tap or answer stays in
the feedback table (this module never reads it) and is joined to this record when
it is scored.

The accept gate it records (would_accept) is: a snapped valid number AND the
card's name agreeing with that number. The picture signal (embedding top three
within the number's set) is not measured here yet and is recorded as null.

On by default (lead, 5 Dec: the shadow log is the one flag on in production), but inert
until TCG_OCR_READER_URL and TCG_OCR_READER_SECRET are set; TCG_OCR_SHADOW_ENABLED=false turns it off.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
from collections import defaultdict
from typing import Any, Iterable, Mapping, Sequence

from .db import user_connection
from .settings import get_settings

log = logging.getLogger(__name__)

SHADOW_VERSION = "fr1"
READ_TIMEOUT_SECONDS = 12.0
STRIP_FILL = 0.86            # best single cut in benchmark run 3 (32 of 71 exact)
# Recall step 1 (6 Dec 2026): snap a read only one character away, and only to the one valid number
# that close (a number written two ways counts once). Distance 2 snapped real misreads onto other cards.
SNAP_MAX_DISTANCE = 1
PREFIX_CACHE_SECONDS = 3600

_TO_DIGIT = str.maketrans({"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "|": "1", "!": "1", "T": "7",
                           "Z": "2", "S": "5", "B": "8", "G": "6", "A": "4"})
_TO_LETTER = str.maketrans({"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z", "6": "G", "4": "A"})
_LOOSE_PREFIXED = re.compile(r"([A-Z0-9|!]{1,6})\s*[-‐-―−~=_]\s*([A-Z0-9|!]{2,4})")
_LOOSE_FRACTION = re.compile(r"([0-9OIlSBZ|]{1,3})\s*/\s*([0-9OIlSBZ|]{2,3})")
# A set code and number with only a space between ("OP05 119"); used for reading only, never to
# call a silence NOT_VALID_NUMBER, and only where the set code is a real one.
_SPACED_PREFIXED = re.compile(r"(?<![A-Z0-9])([A-Z][A-Z0-9|!]{0,5})\s+([0-9OIlSBZ|]{2,4})(?![0-9])")
# A set code run straight into its number ("P040", "OP05119"): one word, split at a real set code.
_JOINED_WORD = re.compile(r"(?<![A-Z0-9])([A-Z][A-Z0-9|!]{2,9})(?![A-Z0-9])")

# Recall step 1 (6 Dec 2026): valid numbers are the union of the card library and our catalogue, in
# every language (190 catalogue numbers, e.g. Korean-print 064/083 and 032/063, are not in the library).
PREFIXES_SQL = """
select distinct substring(upper(card_number) from '^([A-Z]{1,5}[0-9]{0,3}[A-Z]?)-[0-9]') as prefix,
       length(substring(card_number from '-([0-9]{2,4})[A-Za-z]?$')) as digits
from (select card_number from tcg.reference_cards
      union all
      select card_number from tcg.catalogue_products where product_type = 'CARD') numbers
where card_number ~ '^[A-Za-z]{1,5}[0-9]{0,3}[A-Za-z]?-[0-9]{2,4}[A-Za-z]?$'
"""
CANDIDATES_SQL = """
select distinct upper(card_number) as card_number, name
from (select card_number, name from tcg.reference_cards where upper(card_number) like $1
      union all
      select card_number, name from tcg.catalogue_products
      where product_type = 'CARD' and upper(card_number) like $1) numbers
limit 2000
"""
FRACTION_SQL = """
select distinct card_number, name
from (select card_number, name from tcg.reference_cards where card_number = any($1::text[])
      union all
      select card_number, name from tcg.catalogue_products
      where product_type = 'CARD' and card_number = any($1::text[])) numbers
limit 500
"""
# Recall step 2: the reference pictures of the cards carrying the number read (every stored form).
REFS_SQL = """
select distinct on (image_url) card_number, name, language, provider_id, image_url
from tcg.reference_cards
where upper(card_number) = any($1::text[]) and image_url like 'https://%'
order by image_url, provider_id
limit 40
"""
PICTURE_MAX_REFERENCES = 12
# Digits an OCR read confuses (12 Dec 2026: BT13-126 read as BT13-125). Used only to find a read number's neighbours.
DIGIT_CONFUSIONS = {"0": "869", "1": "74", "2": "7", "3": "859", "4": "19", "5": "638", "6": "580", "7": "12",
                    "8": "03695", "9": "8043"}


def confusable_neighbours(number: object) -> list[str]:
    """The numbers one look-alike digit away from a read number, in its card part only (after the set code's hyphen,
    or before a fraction's slash): BT13-125 -> BT13-825, BT13-725, BT13-425, BT13-175, BT13-126, BT13-123, BT13-128."""
    text = str(number or "").upper().strip()
    head, sep, tail = text.rpartition("-") if "-" in text else ("", "", text)
    part, slash, rest = tail.partition("/")
    out = []
    for i, ch in enumerate(part):
        for alt in DIGIT_CONFUSIONS.get(ch, ""):
            out.append(f"{head}{sep}{part[:i]}{alt}{part[i + 1:]}{slash}{rest}")
    return [n for n in dict.fromkeys(out) if n != text]
PICK_TIMEOUT_SECONDS = 15.0
RUN_SQL = "select ai_observation from tcg.recognition_runs where id=$1 and owner_id=$2"
RECORD_SQL = """
update tcg.recognition_runs
set provider_evidence=coalesce(provider_evidence,'{}'::jsonb) || jsonb_build_object('free_reader_shadow',$1::jsonb)
where id=$2 and owner_id=$3
"""
# 7 Dec 2026: when the free answer was shown first, the row says so (founders' health card).
LIVE_SQL = """
update tcg.recognition_runs
set provider_evidence=coalesce(provider_evidence,'{}'::jsonb) || jsonb_build_object('free_reader_live',$1::jsonb)
where id=$2 and owner_id=$3
"""

_prefix_cache: dict[str, Any] = {"at": 0.0, "shapes": None}


def enabled(settings: Any = None) -> bool:
    settings = settings or get_settings()
    key = str(getattr(settings, "ocr_reader_secret", None) or "")
    # A real key only: 32+ characters and not an unexpanded ${{...}} template (5 Dec 2026).
    usable = len(key) >= 32 and "${{" not in key and "}}" not in key
    return bool(getattr(settings, "ocr_shadow_enabled", False) and getattr(settings, "ocr_reader_url", None)
                and usable)


# --- Reading rules (pure) ----------------------------------------------------------------------

def _prefix_fits(raw: str, prefix: str) -> bool:
    if len(raw) != len(prefix):
        return False
    return all((got.translate(_TO_DIGIT) if want.isdigit() else got.translate(_TO_LETTER)) == want
               for got, want in zip(raw, prefix))


NEAR_PREFIX_MIN_LENGTH = 4


def _prefix_one_off(raw: str, prefix: str) -> bool:
    """The read set code is the real one but for exactly one LETTER ("F007" for FB07). A wrong digit
    is never guessed: it names another set ("OPC9" could be OP08 or OP09).

    Step 1 replay (7 Dec 2026): "06-007302" became OR-007, "##05-039" OR-039 and "B78-01BUC" BT8-018,
    each a real set code but the wrong card. A guess now needs a code of at least 4 characters that
    starts with a real letter as read; short or digit-led reads are never filled in."""
    if len(raw) != len(prefix) or len(raw) < NEAR_PREFIX_MIN_LENGTH or not raw[0].isalpha():
        return False
    misses = [want for got, want in zip(raw, prefix)
              if (got.translate(_TO_DIGIT) if want.isdigit() else got.translate(_TO_LETTER)) != want]
    return len(misses) == 1 and misses[0].isalpha()


def _whole_line(text: str, match: re.Match) -> bool:
    """The match is the whole of its line (lines are joined with " | " by the reader)."""
    start = text.rfind("|", 0, match.start()) + 1
    end = text.find("|", match.end())
    return text[start:end if end >= 0 else len(text)].strip() == match.group(0).strip()


def restricted_numbers(text: str, prefixes: Mapping[str, Sequence[int]], *, fractions: bool = True) -> list[str]:
    """Collector numbers read under the real set prefixes; digits forced after the hyphen.

    Replay 7 Dec 2026: a rarity printed straight after the number ("BT18-043UC", "BT18-025R") is not
    part of it, and a set code one character off counts only when exactly one real code is that close."""
    cleaned = str(text or "").upper().replace("−", "-")
    found: list[str] = []
    for match in _LOOSE_PREFIXED.finditer(cleaned):
        raw_prefix, raw_suffix = match.group(1), match.group(2)
        leading = re.match(r"\d+", raw_suffix.translate(_TO_DIGIT))
        suffix = leading.group(0) if leading else ""
        if len(suffix) < 2:
            continue
        # Step 1 replay (7 Dec 2026): effect text "CHARACTER -2000 power" was read as R-200. A short code
        # is never cut from the end of a longer word, and a number never loses a real digit.
        exact = [(start, [p for p in prefixes if _prefix_fits(raw_prefix[start:], p)
                          and not (start and raw_prefix[start - 1].isalpha() and len(p) < 3)])
                 for start in range(len(raw_prefix))]
        # Replay 7 Dec (#1426 follow-up): a doubled last digit after a real set code ("PRB02-0088") is
        # still that card; only a short code (power values in effect text) never loses a real digit.
        exact = [(start, [p for p in fits if len(p) >= 3 or all(len(raw_suffix) <= n or not raw_suffix[n].isdigit()
                                                                for n in prefixes[p] if len(suffix) >= n)])
                 for start, fits in exact]
        exact = [(start, fits) for start, fits in exact if fits]
        if not exact:
            near = [p for p in prefixes if _prefix_one_off(raw_prefix, p)]
            exact = [(0, near)] if len(near) == 1 else []
        for start, fits in exact[:1]:
            if fits:
                for prefix in fits:
                    for length in prefixes[prefix]:
                        if len(suffix) >= length and f"{prefix}-{suffix[:length]}" not in found:
                            found.append(f"{prefix}-{suffix[:length]}")
                break
    for match in _SPACED_PREFIXED.finditer(cleaned):
        raw_prefix, suffix = match.group(1), match.group(2).translate(_TO_DIGIT)
        fits = [p for p in prefixes if _prefix_fits(raw_prefix, p)
                and (len(p) > 1 or _whole_line(cleaned, match))] if suffix.isdigit() else []
        for prefix in fits:
            for length in prefixes[prefix]:
                if len(suffix) == length and f"{prefix}-{suffix}" not in found:
                    found.append(f"{prefix}-{suffix}")
    for match in _JOINED_WORD.finditer(cleaned):
        word = match.group(1)
        # A word that is itself a real set code, or is followed by a hyphen, is the code of a hyphen
        # read above (the longest real code wins: "PRB02-0088" is never PR-802).
        if word in prefixes or cleaned[match.end():match.end() + 3].lstrip().startswith(("-", "‐", "−", "~")):
            continue
        for prefix, lengths in prefixes.items():
            if len(prefix) == 1 and not _whole_line(cleaned, match):
                continue          # "P040" alone on its line, never a word in effect text
            rest = word[len(prefix):]
            # The number part must be mostly real digits, so ordinary words are never read as numbers.
            if (len(rest) in lengths and _prefix_fits(word[:len(prefix)], prefix)
                    and rest.translate(_TO_DIGIT).isdigit() and sum(c.isdigit() for c in rest) * 2 > len(rest)
                    and f"{prefix}-{rest.translate(_TO_DIGIT)}" not in found):
                found.append(f"{prefix}-{rest.translate(_TO_DIGIT)}")
    if fractions:
        for match in _LOOSE_FRACTION.finditer(cleaned):
            left, right = match.group(1).translate(_TO_DIGIT), match.group(2).translate(_TO_DIGIT)
            if left.isdigit() and right.isdigit() and f"{left}/{right}" not in found:
                found.append(f"{left}/{right}")
    return found


def _edit_distance(a: str, b: str) -> int:
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def bare(number: object) -> str:
    """A number for comparison: letters, digits and '/', leading zeros of each digit run dropped."""
    # Zeros are dropped per digit run before the separators go ("OP05-0119" and "OP05-119" agree).
    text = re.sub(r"\d+", lambda m: str(int(m.group(0))), str(number or "").upper())
    return re.sub(r"[^0-9A-Z/]", "", text)


def snap_number(reads: Sequence[str], valid: Iterable[str]) -> tuple[str | None, int | None]:
    """The valid number nearest to any read (at most SNAP_MAX_DISTANCE); None when tied or too far.

    An exact read (zero padding, case, spaces and hyphens ignored) always wins. A read one character
    away is snapped only when exactly one valid number is that close."""
    best: dict[str, int] = {}
    for read in reads:
        for number in dict.fromkeys(str(v) for v in valid if v):
            # 6 Dec 2026: compared without leading zeros, so a read "005/071" is the library's "005/71".
            distance = _edit_distance(bare(read), bare(number))
            if distance <= SNAP_MAX_DISTANCE and distance < best.get(number, 99):
                best[number] = distance
    if not best:
        return None, None
    low = min(best.values())
    winners = [n for n, d in best.items() if d == low]
    # Test 6 Dec 2026 (21:17): the library keeps one number in two forms ("019/64" and "19/64"); that
    # is one card number, not a tie. The form written like the read is returned, else the first.
    if len(winners) > 1 and len({bare(n) for n in winners}) == 1:
        written = [n for n in winners if any(re.sub(r"\s", "", r.upper()) == n.upper() for r in reads)]
        return (written or sorted(winners))[0], low
    return (winners[0], low) if len(winners) == 1 else (None, low)


def name_key(value: object) -> str:
    return re.sub(r"[^0-9a-z぀-ヿ㐀-鿿]", "", str(value or "").casefold())


_KANA = re.compile(r"[぀-ヿ]")
_HAN = re.compile(r"[㐀-鿿]")
_LATIN = re.compile(r"[A-Za-z]")
SCRIPT_MIN_CHARACTERS = 2


def name_script(text: str) -> str | None:
    """Step (e): the script of the name printed on the card, "JAPANESE" or "LATIN", or None when unsure.

    Kana is decisive for Japanese (Chinese printings use Han without kana). Latin wins only
    with no kana and no Han at all; anything else, or too little text, is left unsure."""
    text = str(text or "")
    kana, han, latin = len(_KANA.findall(text)), len(_HAN.findall(text)), len(_LATIN.findall(text))
    if kana >= SCRIPT_MIN_CHARACTERS:
        return "JAPANESE"
    if latin >= 3 and kana == 0 and han == 0:
        return "LATIN"
    return None


def name_agrees(text: str, names: Iterable[str]) -> bool:
    """One of the number's names is printed on the card (spacing and punctuation ignored)."""
    haystack = name_key(text)
    return any(len(key) >= (2 if not key.isascii() else 3) and key in haystack for key in map(name_key, names))


SILENCE_CAUSES = ("NO_STRIP_TEXT", "UNREADABLE", "NOT_VALID_NUMBER", "NO_SECOND_SIGNAL", "READER_ERROR")


def silence_cause(strip_text: str, reads: Sequence[str], snapped: str | None, names_ok: bool) -> str | None:
    """Why the free path stayed silent (owner, 5 Dec: silences must fall to 1 in 10-20); None when it would accept.

    NO_STRIP_TEXT: nothing read in the number strip. UNREADABLE: text, but nothing number-shaped.
    NOT_VALID_NUMBER: number-shaped, but no real set code or no valid number near it.
    NO_SECOND_SIGNAL: a valid number, but the printed name does not agree with it."""
    if snapped and names_ok:
        return None
    if snapped:
        return "NO_SECOND_SIGNAL"
    if reads:
        return "NOT_VALID_NUMBER"
    text = str(strip_text or "").upper()
    if not text.strip(" |"):
        return "NO_STRIP_TEXT"
    if _LOOSE_PREFIXED.search(text) or _LOOSE_FRACTION.search(text):
        return "NOT_VALID_NUMBER"
    return "UNREADABLE"


def shadow_record(*, strip_text: str, name_text: str, prefixes: Mapping[str, Sequence[int]],
                  candidates: Mapping[str, set[str]], paid_number: str | None, ms_ocr: float | None,
                  ms_total: float) -> dict[str, Any]:
    """The stored shadow result, from the reader's text and the valid numbers near the read."""
    reads = restricted_numbers(strip_text, prefixes)
    snapped, distance = snap_number(reads, candidates) if reads else (None, None)
    names_ok = bool(snapped) and name_agrees(name_text + " " + strip_text, candidates.get(snapped, ()))
    agrees = None if not (snapped and paid_number) else bare(snapped) == bare(paid_number)
    return {"version": SHADOW_VERSION, "free_number": reads[0] if reads else None, "reads": reads[:5],
            "snapped": bool(snapped), "snapped_number": snapped, "snap_distance": distance,
            "name_agrees": names_ok, "embedding_top3": None,   # picture signal: not measured in stage 0 yet
            "would_accept": bool(snapped and names_ok), "paid_number": paid_number,
            "name_script": name_script(name_text),
            "silence_cause": silence_cause(strip_text, reads, snapped, names_ok),
            "agrees_with_paid": agrees, "ms_ocr": ms_ocr, "ms_total": round(ms_total, 1), "error": None,
            # 6 Dec 2026: what the strip said (first 120 characters), to see why a read is not a valid
            # number (Dragon Ball Super Masters BT numbers are never read).
            "strip_text": str(strip_text or "")[:120],
            # 7 Dec 2026: the name band too, so a live "number + name" answer can name its card.
            "name_text": str(name_text or "")[:120]}


def number_forms(number: str) -> list[str]:
    """The stored forms of one number to look up (fractions with and without zero padding)."""
    number = str(number or "").upper()
    return list(dict.fromkeys(fraction_variants(number) if "/" in number else [number]))


PICTURE_RULE = "distinct_orb"


def picture_verdict(reply: Mapping[str, Any], refs: Sequence[Mapping[str, Any]], *, margin: float,
                    floor: float, one_card_versions: bool = False) -> dict[str, Any]:
    """The picture's answer among the same-number cards (recall step 2, rule "distinct + ORB").

    One card with that number: accepted when the whole-card similarity clears ``floor``.
    Several: the art region's best is accepted when it leads the next by ``margin``, the two best are
    different cards (never a choice between versions of one card), and ORB feature matching picks the
    same picture. Replay 7 Dec 2026: the only rule with no wrong accepts on the held-out scans
    (14 of 14 held out, 28 of 28 tuning, margin 0.08, floor 0.50)."""
    scores = [s for s in (reply.get("scores") or []) if "whole" in s and 0 <= int(s.get("index", -1)) < len(refs)]
    if not scores:
        return {"picture_references": 0, "picture_accepts": False, "picture_pick": None}
    art = sorted(scores, key=lambda s: (-float(s["art"]), int(s["index"])))
    whole = sorted(scores, key=lambda s: (-float(s["whole"]), int(s["index"])))
    same_card = orb_agrees = None
    one_card = len(scores) > 1 and len({name_key(refs[int(s["index"])].get("name")) for s in scores}) == 1
    if len(scores) == 1:
        top, lead, accepts = whole[0], None, float(whole[0]["whole"]) >= floor
    elif one_card and one_card_versions:
        # Speed check 7 Dec 2026 (behind TCG_OCR_PICTURE_ONE_CARD_VERSIONS): every reference is one card's
        # printings. The card clears the one-card floor AND the version is decided as today (the art region
        # leads the next printing by the margin, ORB agrees); replay rule "one_card_version".
        top, lead = art[0], float(art[0]["art"]) - float(art[1]["art"])
        orb_best = max(scores, key=lambda s: (int(s.get("orb") or 0), -int(s["index"])))
        orb_agrees = int(orb_best.get("orb") or 0) > 0 and int(orb_best["index"]) == int(top["index"])
        accepts = float(whole[0]["whole"]) >= floor and lead >= margin and orb_agrees
        ref = refs[int(top["index"])]
        return {"picture_references": len(scores), "picture_accepts": bool(accepts), "picture_rule": "one_card_version",
                "picture_top2_same_card": True, "picture_orb_agrees": orb_agrees, "picture_margin": round(lead, 4),
                "picture_whole_top": round(float(whole[0]["whole"]), 4), "picture_versions": len(scores),
                "picture_pick": {"provider_id": ref.get("provider_id"), "name": ref.get("name"),
                                 "card_number": ref.get("card_number"), "language": ref.get("language")}}
    else:
        top, lead = art[0], float(art[0]["art"]) - float(art[1]["art"])
        same_card = name_key(refs[int(art[0]["index"])].get("name")) == name_key(refs[int(art[1]["index"])].get("name"))
        orb_best = max(scores, key=lambda s: (int(s.get("orb") or 0), -int(s["index"])))
        orb_agrees = int(orb_best.get("orb") or 0) > 0 and int(orb_best["index"]) == int(top["index"])
        accepts = lead >= margin and not same_card and orb_agrees
    ref = refs[int(top["index"])]
    return {"picture_references": len(scores), "picture_accepts": bool(accepts), "picture_rule": PICTURE_RULE,
            "picture_top2_same_card": same_card, "picture_orb_agrees": orb_agrees,
            "picture_margin": round(lead, 4) if lead is not None else None,
            "picture_whole_top": round(float(whole[0]["whole"]), 4),
            "picture_pick": {"provider_id": ref.get("provider_id"), "name": ref.get("name"),
                             "card_number": ref.get("card_number"), "language": ref.get("language")}}


# --- Database and the reader service --------------------------------------------------------------

async def _prefixes(connection: Any) -> dict[str, list[int]]:
    now = time.monotonic()
    if _prefix_cache["shapes"] is not None and now - _prefix_cache["at"] < PREFIX_CACHE_SECONDS:
        return _prefix_cache["shapes"]
    shapes: dict[str, set[int]] = defaultdict(set)
    for row in await connection.fetch(PREFIXES_SQL):
        if row["prefix"] and row["digits"]:
            shapes[row["prefix"]].add(int(row["digits"]))
    _prefix_cache.update(at=now, shapes={k: sorted(v) for k, v in shapes.items()})
    return _prefix_cache["shapes"]


def fraction_variants(read: str) -> list[str]:
    """The ways a "N/T" number is stored: each part as read, without leading zeros, and as 3 digits.

    Phone test 6 Dec 2026: Japanese and Korean Pokémon reads "005/071" and "019/064" were correct
    but called NOT_VALID_NUMBER, because the library keeps "005/71" and "019/64". Exact text
    matches keep the lookup on the index.
    """
    left, _, right = str(read or "").partition("/")
    if not (left.isdigit() and right.isdigit()):
        return [read]
    forms = lambda part: dict.fromkeys([part, str(int(part)), str(int(part)).zfill(3)])
    return [f"{a}/{b}" for a in forms(left) for b in forms(right)]


async def _candidates(connection: Any, reads: Sequence[str]) -> dict[str, set[str]]:
    """Valid numbers (with their names) in the same set as each read, for the snap and the name check."""
    out: dict[str, set[str]] = defaultdict(set)
    prefixed = {r.split("-", 1)[0] for r in reads if "-" in r}
    for prefix in list(prefixed)[:3]:
        for row in await connection.fetch(CANDIDATES_SQL, f"{prefix}-%"):
            out[row["card_number"]].add(str(row["name"] or ""))
    fractions = [r for r in reads if "/" in r][:3]
    if fractions:
        variants = list(dict.fromkeys(v for read in fractions for v in fraction_variants(read)))
        for row in await connection.fetch(FRACTION_SQL, variants):
            out[row["card_number"]].add(str(row["name"] or ""))
    return dict(out)


# Overnight 7 Dec (#1444's replay: held-out +2, 0 wrong): the strip also read contrast-equalised,
# glare-reduced and larger, when the variant + picture branch is on.
VARIANT_CUTS = ("strip_eq", "strip_deglare", "strip_big")
# 8 Dec 2026 (NAME_PLACE replay, 123 kept scans): where two games print the name, as shares of the card box
# the reader cuts (learned on the tuning split only). One Piece stays on today's cuts: its learned band was
# nearly the whole card, a coincidental-match risk. The game comes from the number's set prefix; a prefix
# two games share (P-, ST, EB) gets no late read.
NAME_BANDS = {"DRAGON_BALL_SUPER_FUSION_WORLD": (0.526, 0.885), "DRAGON_BALL_SUPER_MASTERS": (0.027, 0.176)}
GAME_PREFIXES = (("DRAGON_BALL_SUPER_FUSION_WORLD", re.compile(r"^(?:FB|FS|FP|SB|E)\d*-")),
                 ("DRAGON_BALL_SUPER_MASTERS", re.compile(r"^(?:BT|DB|EX|TB|SD|XD)\d*-")))


def game_of_number(number: object) -> str | None:
    """The game a collector number belongs to, from its set prefix; None when unknown or shared."""
    text = str(number or "").strip().upper()
    return next((game for game, pattern in GAME_PREFIXES if pattern.match(text)), None)


WHOLE_DET = 2000


def name_band_body(data: bytes, game: str, det: str | int = "960", mode: str = "band") -> dict[str, Any]:
    """The late read's body: the name cut only, at the game's band (and the chosen detector size); or, in
    "whole" mode, the whole photo with the larger detector (the read NAME_PLACE measured the gain with)."""
    if mode == "whole":
        return {"image_b64": base64.b64encode(data).decode("ascii"), "lane": "late",
                "cuts": [{"name": "photo", "fill": STRIP_FILL, "det": WHOLE_DET}]}
    low, high = NAME_BANDS[game]
    cut: dict[str, Any] = {"name": "name", "fill": STRIP_FILL, "band": [low, high]}
    if str(det) != "960":
        cut["det"] = int(det)
    return {"image_b64": base64.b64encode(data).decode("ascii"), "cuts": [cut], "lane": "late"}
VARIANT_MAX_REFERENCES = 24


def read_request_body(data: bytes, variants: bool = False) -> dict[str, Any]:
    """The exact body sent to the reader's /v1/read (tests post it to the service itself).

    Recall step 3 (6 Dec 2026): the lower part of the card is read too, for numbers the strip misses.
    Phone test 7 Dec 2026: the variant cuts are never part of the main read. ``variants=True`` is the
    second, late read (the variant cuts only), sent only when the main read left the scan silent."""
    if variants:
        cuts = [{"name": name, "fill": STRIP_FILL} for name in VARIANT_CUTS]
    else:
        cuts = [{"name": "strip", "fill": STRIP_FILL}, {"name": "name", "fill": STRIP_FILL},
                {"name": "lower", "fill": STRIP_FILL}]
    return {"image_b64": base64.b64encode(data).decode("ascii"), "cuts": cuts, "lane": "scan"}


def variant_texts(reply: Mapping[str, Any]) -> dict[str, str]:
    """Each way's strip text (the plain strip and the variant cuts the reader returned)."""
    reads = reply.get("reads") or {}
    out = {}
    for name in ("strip", *VARIANT_CUTS):
        read = reads.get(f"{name}@{STRIP_FILL}")
        if read is not None:
            out[name] = " | ".join(str(x) for x in read.get("lines") or [])
    return out


def variant_numbers(snapped: Mapping[str, str | None]) -> list[str]:
    """Every distinct number any way snapped to (padding ignored), in reading order."""
    seen, out = set(), []
    for number in snapped.values():
        if number and bare(number) not in seen:
            seen.add(bare(number))
            out.append(number)
    return out


def texts_from_reply(reply: Mapping[str, Any], prefixes: Mapping[str, Sequence[int]] | None = None) -> dict[str, Any]:
    """The number text (strip lines, then the lower part's lines the strip did not have), the name text,
    timings, the strip's height in photo pixels, and which cut gave a number."""
    reads = reply.get("reads") or {}
    strip = reads.get(f"strip@{STRIP_FILL}") or {}
    name = reads.get(f"name@{STRIP_FILL}") or {}
    lower = reads.get(f"lower@{STRIP_FILL}") or {}
    strip_lines = [str(x) for x in strip.get("lines") or []]
    extra = [str(x) for x in lower.get("lines") or [] if str(x) not in strip_lines]
    number_from = None
    if prefixes is not None:
        if restricted_numbers(" | ".join(strip_lines), prefixes):
            number_from = "strip"
        elif restricted_numbers(" | ".join(extra), prefixes):
            number_from = "lower"
    return {"strip_text": " | ".join(strip_lines + extra), "name_text": " | ".join(name.get("lines") or []),
            "ms_ocr": round(float(strip.get("ms") or 0) + float(lower.get("ms") or 0), 1) if strip or lower else None,
            "strip_px": strip.get("px"), "number_from": number_from,
            # 7 Dec 2026 (live-speed check diagnosis): each cut's inference, the reader's queue wait and work.
            "ms_cuts": {name: (cut or {}).get("ms") for name, cut in (("strip", strip), ("name", name), ("lower", lower))},
            "ms_reader_wait": reply.get("lane_wait_ms"), "ms_reader_work": reply.get("lane_work_ms")}


def rejected_fields(response: Any) -> str:
    """For a 422: the rejected field locations only (never values or image data)."""
    try:
        detail = response.json().get("detail")
        if isinstance(detail, list):
            return ",".join(".".join(str(p) for p in (item.get("loc") or [])) for item in detail[:5]) or "-"
        return str(detail or response.json().get("error") or "-")[:60]
    except Exception:  # noqa: BLE001
        return "-"


async def _read(data: bytes, settings: Any, variants: bool = False) -> dict[str, Any]:
    return await _post_read(read_request_body(data, variants), settings)


async def _post_read(body: Mapping[str, Any], settings: Any) -> dict[str, Any]:
    import httpx  # noqa: PLC0415
    async with httpx.AsyncClient(timeout=READ_TIMEOUT_SECONDS) as client:
        response = await client.post(str(settings.ocr_reader_url).rstrip("/") + "/v1/read",
                                     json=dict(body),
                                     headers={"X-OCR-Reader-Key": str(settings.ocr_reader_secret)})
    if response.status_code != 200:
        if response.status_code == 422:
            log.warning("FREE_READER_REJECTED fields=%s", rejected_fields(response))
        raise RuntimeError(f"READER_HTTP_{response.status_code}")
    return response.json()


async def _pick(data: bytes, urls: Sequence[str], settings: Any) -> dict[str, Any]:
    import httpx  # noqa: PLC0415
    async with httpx.AsyncClient(timeout=PICK_TIMEOUT_SECONDS) as client:
        response = await client.post(str(settings.ocr_reader_url).rstrip("/") + "/v1/pick",
                                     json={"image_b64": base64.b64encode(data).decode("ascii"), "fill": STRIP_FILL,
                                           "reference_urls": list(urls)},
                                     headers={"X-OCR-Reader-Key": str(settings.ocr_reader_secret)})
    if response.status_code != 200:
        raise RuntimeError(f"PICK_HTTP_{response.status_code}")
    return response.json()


async def add_picture_signal(record: dict[str, Any], data: bytes, connection_factory, settings: Any) -> dict[str, Any]:
    """Recall step 2 on a shadow record with a valid number: ask the picture, and let it answer when
    the name did not. Never raises; a failure is recorded and leaves the record as it was."""
    picture_on = getattr(settings, "ocr_picture_signal_enabled", False) or getattr(
        settings, "ocr_free_first_number_picture", False)
    if not (picture_on and record.get("snapped_number")):
        return record
    began = time.perf_counter()
    try:
        async with connection_factory() as connection:
            refs = [dict(r) for r in await connection.fetch(REFS_SQL, number_forms(record["snapped_number"]))]
        refs = refs[:PICTURE_MAX_REFERENCES]
        if not refs:
            return {**record, "picture_references": 0, "picture_accepts": False}
        reply = await _pick(data, [r["image_url"] for r in refs], settings)
        verdict = picture_verdict(reply, refs, margin=settings.ocr_picture_margin_bps / 10000,
                                  floor=settings.ocr_picture_floor_bps / 10000,
                                  one_card_versions=getattr(settings, "ocr_picture_one_card_versions", False))
    except Exception as exc:  # noqa: BLE001 - shadow only
        return {**record, "picture_error": type(exc).__name__ if not isinstance(exc, RuntimeError) else str(exc)[:40]}
    out = {**record, **verdict, "ms_picture": round((time.perf_counter() - began) * 1000, 1),
           # Where the picture time went (reader's own figures; the live-speed check reports them).
           **{f"ms_pick_{part}": reply.get(f"ms_{part}") for part in ("fetch", "embed", "orb")},
           "pick_cache_hits": reply.get("cache_hits"), "pick_cache_misses": reply.get("cache_misses")}
    # 12 Dec 2026 (TCG_FREE_FIRST_PICTURE_EXACT_NUMBER, off by default): a number snapped from a one-character misread
    # (BT13-125 for BT13-126) is not confirmed by the picture alone; the scan stays with the paid answer.
    inexact = bool(getattr(settings, "ocr_picture_exact_number", False)) and (record.get("snap_distance") or 0) != 0
    if verdict["picture_accepts"] and not record.get("would_accept") and not inexact \
            and getattr(settings, "ocr_picture_neighbour_check", False):
        try:
            beaten = await _neighbours_beaten(record, refs, data, connection_factory, settings)
        except Exception as exc:  # noqa: BLE001 - shadow only; when the check cannot run, the picture does not answer
            beaten = {"ok": False, "neighbours": None, "error": type(exc).__name__}
            out["picture_neighbour_error"] = type(exc).__name__
        out["picture_neighbours"] = beaten["neighbours"]
        if not beaten["ok"]:
            verdict = {**verdict, "picture_accepts": False}
            out["silence_cause"] = "PICTURE_NEIGHBOUR_NOT_BEATEN"
            out["picture_neighbour_pick"] = beaten.get("pick")
    if verdict["picture_accepts"] and not record.get("would_accept") and inexact:
        out["silence_cause"] = "PICTURE_NUMBER_NOT_EXACT"
    elif verdict["picture_accepts"] and not record.get("would_accept"):
        out["would_accept"] = True
        out["accepted_by"] = "PICTURE"
        out["silence_cause"] = None
    elif record.get("would_accept"):
        out["accepted_by"] = "NAME"
    return out


async def _neighbours_beaten(record: Mapping[str, Any], refs: Sequence[Mapping[str, Any]], data: bytes,
                             connection_factory, settings: Any) -> dict[str, Any]:
    """Does the read number's card beat its look-alike-digit neighbours' cards? The picture is asked again over both,
    with the same rule; it passes only when its pick is the read number. No neighbour in the library: passes."""
    number = record["snapped_number"]
    forms = [f for n in confusable_neighbours(number) for f in number_forms(n)]
    if not forms:
        return {"ok": True, "neighbours": 0}
    async with connection_factory() as connection:
        near = [dict(r) for r in await connection.fetch(REFS_SQL, forms)]
    near = [r for r in near if bare(r.get("card_number")) != bare(number)]
    if not near:
        return {"ok": True, "neighbours": 0}
    both = list(refs)[:PICTURE_MAX_REFERENCES] + near[:max(1, PICTURE_MAX_REFERENCES - len(refs))]
    reply = await _pick(data, [r["image_url"] for r in both], settings)
    verdict = picture_verdict(reply, both, margin=settings.ocr_picture_margin_bps / 10000,
                              floor=settings.ocr_picture_floor_bps / 10000)
    pick = verdict.get("picture_pick") or {}
    ok = bool(verdict["picture_accepts"]) and bare(pick.get("card_number")) == bare(number)
    return {"ok": ok, "neighbours": len(near), "pick": pick.get("card_number")}


async def add_variant_picture(record: dict[str, Any], reply: Mapping[str, Any], data: bytes, connection_factory,
                              settings: Any, prefixes: Mapping[str, Sequence[int]]) -> dict[str, Any]:
    """Branch "variant + picture" on a scan nothing else answered: every distinct number any strip way
    snapped to is a candidate, and the picture decides among all their cards (distinct + ORB, the
    production thresholds). Never raises; a failure is recorded and leaves the record as it was."""
    if not getattr(settings, "ocr_free_first_variant_picture", False) or record.get("would_accept"):
        return record
    began = time.perf_counter()
    try:
        # Phone test 7 Dec 2026: the variant cuts come from a second, late read, only for this silent scan.
        late = await _read(data, settings, variants=True)
        reply = {**reply, "reads": {**(reply.get("reads") or {}), **(late.get("reads") or {})}}
        way_reads = {name: restricted_numbers(text, prefixes) for name, text in variant_texts(reply).items()}
        all_reads = list(dict.fromkeys(r for reads in way_reads.values() for r in reads))
        if not all_reads:
            return {**record, "variant_numbers": 0}
        async with connection_factory() as connection:
            candidates = await _candidates(connection, all_reads)
            snapped = {name: (snap_number(reads, candidates)[0] if reads and candidates else None)
                       for name, reads in way_reads.items()}
            numbers = variant_numbers(snapped)
            refs, seen = [], set()
            for number in numbers:
                for ref in await connection.fetch(REFS_SQL, number_forms(number)):
                    if ref["image_url"] not in seen:
                        seen.add(ref["image_url"])
                        refs.append(dict(ref))
        refs = refs[:VARIANT_MAX_REFERENCES]
        if not refs:
            return {**record, "variant_numbers": len(numbers)}
        verdict = picture_verdict(await _pick(data, [r["image_url"] for r in refs], settings), refs,
                                  margin=settings.ocr_picture_margin_bps / 10000,
                                  floor=settings.ocr_picture_floor_bps / 10000)
    except Exception as exc:  # noqa: BLE001
        return {**record, "variant_error": type(exc).__name__ if not isinstance(exc, RuntimeError) else str(exc)[:40]}
    out = {**record, "variant_numbers": len(numbers), "variant_picture": {
        k: verdict.get(k) for k in ("picture_references", "picture_accepts", "picture_margin", "picture_pick")},
        "ms_variant": round((time.perf_counter() - began) * 1000, 1)}
    if verdict["picture_accepts"] and verdict.get("picture_pick"):
        out.update(would_accept=True, accepted_by="VARIANT_PICTURE", silence_cause=None,
                   snapped_number=verdict["picture_pick"].get("card_number"), picture_pick=verdict["picture_pick"])
    return out


async def add_name_band(record: dict[str, Any], data: bytes, settings: Any, *, prefixes: Mapping[str, Sequence[int]],
                        candidates: Mapping[str, set[str]], strip_text: str, name_text: str,
                        post=None) -> dict[str, Any]:
    """A scan whose number snapped but whose name did not agree, in a game that prints its name elsewhere:
    one late, small read of the name where that game prints it, and the same number + name rule again.
    Never raises; a failure is recorded and leaves the record as it was. Off unless its setting is on."""
    if (not getattr(settings, "free_reader_name_band_enabled", False) or record.get("would_accept")
            or not record.get("snapped_number")):
        return record
    game = game_of_number(record["snapped_number"])
    if game is None:
        return record
    began = time.perf_counter()
    try:
        body = name_band_body(data, game, getattr(settings, "free_reader_name_band_det", "960"),
                              getattr(settings, "free_reader_name_band_mode", "band"))
        reply = await (post or _post_read)(body, settings)
        band_text = " | ".join(str(line) for read in (reply.get("reads") or {}).values()
                               for line in (read or {}).get("lines") or [])
    except Exception as exc:  # noqa: BLE001 - never stops the read
        return {**record, "name_band_game": game,
                "name_band_error": type(exc).__name__ if not isinstance(exc, RuntimeError) else str(exc)[:40]}
    out = with_name_band(record, band_text, prefixes=prefixes, candidates=candidates, strip_text=strip_text,
                         name_text=name_text)
    return {**out, "name_band_game": game, "ms_name_band": round((time.perf_counter() - began) * 1000, 1)}


def with_name_band(record: Mapping[str, Any], band_text: str, *, prefixes: Mapping[str, Sequence[int]],
                   candidates: Mapping[str, set[str]], strip_text: str, name_text: str) -> dict[str, Any]:
    """The number + name rule again with the late name read added (the CI gate replays this too): accepted
    only when the same number snaps and its name now agrees."""
    retry = shadow_record(strip_text=strip_text, name_text=f"{name_text} | {band_text}", prefixes=prefixes,
                          candidates=candidates, paid_number=None, ms_ocr=None, ms_total=0.0)
    # The stored text (120 characters) keeps the lines that carry the number's name first, so a whole-photo
    # read still names its card for the live display (free_first.choose).
    names = candidates.get(record.get("snapped_number") or "", ())
    lines = [line for line in str(band_text or "").split(" | ") if line.strip()]
    named = [line for line in lines if name_agrees(line, names)]
    out = {**record, "name_band_text": " | ".join(named + [line for line in lines if line not in named])[:120]}
    if (not record.get("would_accept") and retry.get("would_accept")
            and retry.get("snapped_number") == record.get("snapped_number")):
        out.update(would_accept=True, name_agrees=True, accepted_by="NAME_BAND", silence_cause=None)
    return out


async def free_read(pool: Any, user_id: Any, request_id: str, data: bytes, settings: Any = None,
                    progress: dict[str, Any] | None = None, late_name_read: bool = True) -> dict[str, Any]:
    """The free reader's whole answer for one photo: read, valid number, name, picture. Raises on a
    reader or database failure (callers decide: the shadow records it, the live path ignores it).
    ``progress["reader_replied"]`` is set once the reader has answered (free_first.wait uses it)."""
    began = time.perf_counter()
    settings = settings or get_settings()
    reply = await _read(data, settings)
    if progress is not None:
        progress["reader_replied"] = True
    async with user_connection(pool, user_id, request_id) as connection:
        prefixes = await _prefixes(connection)
        texts = texts_from_reply(reply, prefixes)
        strip_text, name_text = texts["strip_text"], texts["name_text"]
        candidates = await _candidates(connection, restricted_numbers(strip_text, prefixes))
    record = shadow_record(strip_text=strip_text, name_text=name_text, prefixes=prefixes,
                           candidates=candidates, paid_number=None,
                           ms_ocr=texts["ms_ocr"], ms_total=(time.perf_counter() - began) * 1000)
    record.update(strip_px=texts["strip_px"], number_from=texts["number_from"], ms_cuts=texts.get("ms_cuts"),
                  ms_reader_wait=texts.get("ms_reader_wait"), ms_reader_work=texts.get("ms_reader_work"))
    if record.get("would_accept"):
        record["accepted_by"] = "NAME"
    # 12 Dec 2026 (R7c live part 3): the whole read, in memory only, for the R7c shadow (the stored record keeps 120
    # characters); run_shadow drops it before anything is written.
    record["_texts"] = {"strip": strip_text, "name": name_text}
    # 8 Dec 2026: the late name read runs on the live read only (founder and listed test accounts, beside the
    # paid reader, cancelled when the paid answer is shown); the shadow's own read for other accounts skips it.
    if late_name_read:
        record = await add_name_band(record, data, settings, prefixes=prefixes, candidates=candidates,
                                     strip_text=strip_text, name_text=name_text)
    connect = lambda: user_connection(pool, user_id, request_id)  # noqa: E731
    record = await add_picture_signal(record, data, connect, settings)
    return await add_variant_picture(record, reply, data, connect, settings, prefixes)


class _RecordedFailure(Exception):
    """The live read already failed: record that, do not read again."""


async def run_shadow(pool: Any, user_id: Any, request_id: str, *, owner_id: Any, run_id: Any,
                     data: bytes, record: dict[str, Any] | None = None) -> None:
    """Read (or take the live path's read), judge and record. Never raises; never touches the answer.
    Phone test 7 Dec 2026: a live read that failed or was late is recorded as it was, never read again
    (the second read doubled the load on an overloaded reader)."""
    began = time.perf_counter()
    settings = get_settings()
    try:
        if record is not None and record.get("from_live_failure"):
            record = {k: v for k, v in record.items() if k != "from_live_failure"}
            raise _RecordedFailure()
        record = dict(record) if record is not None else await free_read(pool, user_id, request_id, data, settings,
                                                                         late_name_read=False)
        record.pop("_texts", None)                 # the whole read is never stored (R7c shadow, memory only)
        async with user_connection(pool, user_id, request_id) as connection:
            observation = await connection.fetchval(RUN_SQL, run_id, owner_id)
            observation = json.loads(observation) if isinstance(observation, str) else (observation or {})
            paid = (observation or {}).get("card_number")
            record.update(paid_number=paid, agrees_with_paid=None if not (record.get("snapped_number") and paid)
                          else bare(record["snapped_number"]) == bare(paid))
            # 8 Dec 2026 (Fable, R6): founder and test scans only, silent, TCG_PAID_CHECK_SHADOW_ENABLED.
            from . import paid_check_shadow  # noqa: PLC0415
            await paid_check_shadow.attach(connection, record, run_id, settings)
    except _RecordedFailure:
        pass
    except Exception as exc:  # noqa: BLE001 - shadow only
        record = {"version": SHADOW_VERSION, "would_accept": False, "silence_cause": "READER_ERROR",
                  "error": type(exc).__name__ if not isinstance(exc, RuntimeError)
                  else str(exc)[:40], "ms_total": round((time.perf_counter() - began) * 1000, 1)}
        log.warning("FREE_READER_SHADOW_FAILED run_id=%s code=%s", run_id, record["error"])
    try:
        async with user_connection(pool, user_id, request_id) as connection:
            live = record.pop("live", None) if isinstance(record, dict) else None
            await connection.execute(RECORD_SQL, json.dumps(record), run_id, owner_id)
            if live:
                await connection.execute(LIVE_SQL, json.dumps(live), run_id, owner_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("FREE_READER_SHADOW_NOT_RECORDED run_id=%s code=%s", run_id, type(exc).__name__)


def schedule_shadow(background_tasks: Any, request: Any, user: Any, kept: dict[str, Any]) -> None:
    """Queue the shadow read after the answer is sent, for a run made by this request. Never raises."""
    try:
        if background_tasks is None or not kept or not kept.get("run_id") or not enabled():
            return
        image = kept.get("image")
        if image is None or not getattr(image, "data", None):
            return
        background_tasks.add_task(run_shadow, request.app.state.db_pool, user.user_id,
                                  str(request.state.request_id), owner_id=kept["owner_id"],
                                  run_id=kept["run_id"], data=image.data, record=kept.get("free_record"))
    except Exception as exc:  # noqa: BLE001
        log.warning("FREE_READER_SHADOW_NOT_SCHEDULED code=%s", type(exc).__name__)
