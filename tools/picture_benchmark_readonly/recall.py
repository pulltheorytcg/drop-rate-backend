"""Shortlist recall experiments, (a) of Fable's second round (8 Dec 2026). DEV SCANS ONLY.

R2's real top-20 held the true card on 60/90 scans (printing 45/90, parallels 1/5). These variants ask what puts it
there. Every variant starts from ONE picture ranking of the whole library (the quick index's fingerprint distance,
`order`, nearest first) and ends with the same vector re-rank to a top-20, so they differ only in the pool:

    base           picture top-60 + the text candidates (today's R2 shortlist)
    game_vote      picture top-60 within the game the picture's top-10 votes for (and how often that game is wrong)
    game_truth     the same within the true game: the ceiling of knowing the game (frame / card back)
    text_filter    picture order restricted to library pictures matching a readable fragment (set prefix OP06 / BT18,
                   set total /198, a name word), top-60
    text_boost     picture top-200 re-ordered fragment-matches first (picture order within), top-60
    union          text candidates (uncut) together with base's picture top-20: recall of the union, and its size
    k100 / k200    picture top-K kept only where the read text agrees at all (number, name or set), then top-20

`audit` says, for the true printing, whether it is missing from the gallery, has no picture, is ranked low by the
fingerprint (not in the top-60), or is in a pool but ranked low by the vector.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any, Callable, Iterable, Mapping, Sequence

POOL = 60
TOP = 20
VOTE_K = 10
BOOST_K = 200
KS = (100, 200)
VARIANTS = ("base", "game_vote", "game_truth", "text_filter", "text_boost", "union", "k100", "k200",
            # 9 Dec 2026: the first stage replaced. The reader's picture vector over the true game's WHOLE gallery
            # (/v1/features/nearest), its top K taken as the shortlist (vector-ranked already).
            "vector_k20", "vector_k60", "vector_k200")
VECTOR_KS = (20, 60, 200)

PREFIX = re.compile(r"\b((?:OP|ST|EB|PRB|BT|SB|FB|FS|FP|EX|SD|TB|DB|P)\d{1,2})\s*[-–]", re.I)
TOTAL = re.compile(r"\b\d{1,3}\s*/\s*(\d{2,3})\b")
WORD = re.compile(r"[A-Za-z]{4,}")
STOP = {"this", "that", "your", "with", "from", "when", "card", "cards", "turn", "each", "into", "draw", "deck",
        "attack", "damage", "pokemon", "trainer", "energy", "basic", "stage", "leader", "character", "event",
        "battle", "extra", "power", "counter", "effect", "ability", "weakness", "resistance", "retreat", "illus",
        "once", "play", "rest", "main", "activate", "opponent", "until", "then", "active", "life", "trigger"}


def fragments(text: str, name_text: str = "") -> dict[str, set[str]]:
    """The readable pieces of the text: set prefixes, set totals, and name words (from the name band first)."""
    words = {w.lower() for w in WORD.findall(name_text or "")} - STOP
    if not words:
        words = {w.lower() for w in WORD.findall(text or "")[:12]} - STOP
    return {"prefixes": {p.upper().replace("–", "-") for p in PREFIX.findall(text or "")},
            "totals": {t.lstrip("0") for t in TOTAL.findall(text or "")},
            "words": words}


def matches(ref: Mapping[str, Any], frags: Mapping[str, set[str]]) -> bool:
    number = str(ref.get("card_number") or ref.get("number") or "").upper()
    name = str(ref.get("name") or "").lower()
    if any(number.startswith(p + "-") or number.startswith(p) for p in frags["prefixes"]):
        return True
    if "/" in number and number.split("/")[-1].lstrip("0") in frags["totals"]:
        return True
    return any(w in name for w in frags["words"] if len(w) >= 4)


def vote_game(order: Sequence[str], library: Mapping[str, Mapping[str, Any]], k: int = VOTE_K) -> str | None:
    games = Counter(library[i].get("system_code") for i in order[:k] if i in library and library[i].get("system_code"))
    return games.most_common(1)[0][0] if games else None


def _key(ref: Mapping[str, Any]) -> str:
    return str(ref.get("image_url") or "")


def pools(order: Sequence[str], library: Mapping[str, Mapping[str, Any]], text_cands: Sequence[Mapping[str, Any]],
          frags: Mapping[str, set[str]], truth_game: str | None, agrees: Callable[[Mapping[str, Any]], bool]) -> dict[str, Any]:
    """Each variant's pool (library rows, deduplicated by picture), before the vector re-rank."""
    def take(ids: Iterable[str], n: int = POOL) -> list[dict]:
        out, seen = [], set()
        for i in ids:
            ref = library.get(i)
            if ref is None or not _key(ref) or _key(ref) in seen:
                continue
            seen.add(_key(ref))
            out.append({**ref, "number": ref.get("card_number")})
            if len(out) >= n:
                break
        return out

    def plus_text(pool: list[dict], game: str | None = None) -> list[dict]:
        seen = {_key(r) for r in pool}
        extra = [dict(t) for t in text_cands if _key(t) and _key(t) not in seen
                 and (game is None or t.get("system_code") in (None, game))]
        return pool + extra

    voted = vote_game(order, library)
    out = {"base": plus_text(take(order)),
           "game_vote": plus_text(take(i for i in order if library.get(i, {}).get("system_code") == voted), voted),
           "game_truth": plus_text(take(i for i in order if library.get(i, {}).get("system_code") == truth_game), truth_game),
           "text_filter": take(i for i in order if i in library and matches(library[i], frags))
           if any(frags.values()) else None,
           "text_boost": take(sorted(order[:BOOST_K], key=lambda i: not (i in library and matches(library[i], frags))))}
    for k in KS:
        out[f"k{k}"] = [r for r in take(order[:k], k) if agrees(r)] + [dict(t) for t in text_cands]
    return {"pools": out, "voted_game": voted, "game_wrong": None if voted is None or truth_game is None else voted != truth_game}


def ranked(pool: Sequence[Mapping[str, Any]] | None, sim: Callable[[Mapping[str, Any]], float | None], top: int = TOP) -> list:
    if pool is None:
        return []
    scored = [(s, r) for r in pool if (s := sim(r)) is not None]
    return [r for _, r in sorted(scored, key=lambda pair: -pair[0])[:top]]


def found(rows: Sequence[Mapping[str, Any]], truth: Mapping[str, Any], same_number, names_match) -> tuple[bool, bool]:
    card = any(same_number(r.get("number") or r.get("card_number"), truth["number"])
               and names_match(r.get("name"), truth["name"]) is not False for r in rows)
    printing = any(str(r.get("provider_id")) in truth["ids"] or _key(r) in truth["urls"] for r in rows)
    return card, printing


def audit(order: Sequence[str], library: Mapping[str, Mapping[str, Any]], truth: Mapping[str, Any],
          in_pool_top: Mapping[str, tuple[bool, bool]]) -> dict[str, Any]:
    """Where the true printing is lost: not in the gallery, no picture, low fingerprint rank, or low vector rank."""
    places = [n for n, i in enumerate(order) if i in library and (str(library[i].get("provider_id")) in truth["ids"]
                                                                  or _key(library[i]) in truth["urls"])]
    rank = places[0] if places else None
    if not truth["ids"] and not truth["urls"]:
        verdict = "truth_printing_unknown"
    elif rank is None:
        verdict = "missing_from_gallery"
    elif in_pool_top.get("base", (False, False))[1]:
        verdict = "found_in_top20"
    elif rank >= POOL:
        verdict = "fingerprint_ranked_low"
    else:
        verdict = "vector_ranked_low"
    return {"fingerprint_rank": rank, "verdict": verdict}


def report(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Card and printing recall per variant, per game, and for parallels alone, over the rows given (dev)."""
    def table(group):
        out = {}
        for v in VARIANTS:
            have = [r["recall"]["variants"][v] for r in group if r.get("recall") and r["recall"]["variants"].get(v)]
            out[v] = {"scans": len(have), "card": sum(1 for h in have if h["card"]),
                      "printing": sum(1 for h in have if h["printing"]),
                      "pool_p50": sorted(h["pool"] for h in have)[len(have) // 2] if have else None}
        return out
    with_recall = [r for r in rows if r.get("recall")]
    games = sorted({r.get("game") or "?" for r in with_recall})
    votes = [r["recall"] for r in with_recall if r["recall"].get("game_wrong") is not None]
    return {"scans": len(with_recall), "all": table(with_recall),
            "by_game": {g: table([r for r in with_recall if (r.get("game") or "?") == g]) for g in games},
            "parallels": table([r for r in with_recall if r.get("card_kind") != "standard"]),
            "game_vote": {"scans": len(votes), "wrong": sum(1 for v in votes if v["game_wrong"])},
            "audit": dict(Counter(r["recall"]["audit"]["verdict"] for r in with_recall)),
            "audit_parallels": dict(Counter(r["recall"]["audit"]["verdict"] for r in with_recall
                                            if r.get("card_kind") != "standard"))}
