"""Recipes R7 / R7u "vector shortlist" (Plan 25, 11 Dec 2026; Fable's decisions on the 6bb5860 run). DEV ONLY.

R7  = the reader's nearest search as the shortlist (k60, k200) -> R2's closed-set text agreement over it (number with
      partials and confusions, name in the candidate's language, set code), with a margin over the best candidate of a
      DIFFERENT number (> 0, chosen by cross-validation); scan references RAISE-ONLY; printing left to the tiles.
R7u = today's free reader first; R7 only where today is silent.

The 6bb5860 run: the reader's nearest search over the whole game's library puts the true card in its top 200 on 29 of
34 dev scans (top 60: 25), against 17 for today's fingerprint shortlist. Here that shortlist feeds today's R2 decision
unchanged: candidates ordered by picture similarity, the best-agreeing one with the text among the top k accepted if
it clears the floor and leads the best candidate with a different number by the margin (recipes.r2_decide). k now
also takes 60 and 200, so the deeper shortlist can be used.

    vector_k60 / vector_k200   the reader's top K plus today's text candidates (number and name searches)
    ..._raise_card / _session  the same, with the owner's other dev scans as RAISE-ONLY references: a scan reference
                               may lift a candidate already on the shortlist (its similarity becomes the best of its own
                               and its references'), never add one. Leave-one-card-out (unseen cards: the hard case) and
                               leave-one-session-out (earlier sessions' scans stay: the live case).

Each variant is fitted and scored as R2 is (recipes.cross_validate over the dev folds: held-out right / wrong /
answered), alone and as "today first" (today's free reader answers when it answers; the variant only fills its
silences), split by game and blurred / sharp, with worse_than_today and the added time (the reader's round trip).
"""
from __future__ import annotations

from collections import Counter

import re
from typing import Any, Callable, Iterable, Mapping, Sequence

KS = (60, 200)
TOP_SCORED = 60      # (the lead, 11 Dec) live scores agreement only for the reader's top 60 + text + union candidates
DECIDE_KS = (5, 10, 20, 60, 200)
RAISE_MODES = ("card", "session")
# Per-game confirming check (the lead, 11 Dec, after 561b498): Pokémon and Masters print a clear collector number, so
# the number must agree; One Piece and Fusion World may confirm by name alone, at a stricter name floor.
NUMBER_GAMES = {"POKEMON_TCG", "DRAGON_BALL_SUPER_MASTERS"}
NUMBER_MINS = (0.6, 0.8, 1.0)
NAME_FLOORS = (0.8, 0.9, 1.0)

# The three rules from the named dev wrongs of 746a468 (the lead, 11 Dec):
#  1 CONTRADICTION VETO: the read text holds a clean, well-formed full number (Pokémon NNN/NNN, XX00-000) and the chosen
#    card's number is not among them: abstain (Pokémon 71b6cabe: "136/187" read cleanly twice, 020/187 confirmed by
#    "last digits 020" from "020#X305X-0").
#  2 OCR TAIL: a read number that starts with a candidate's full number, with stray digits after it, is a near-full
#    match, above a one-digit-off match (One Piece c177ce1d: "OP06-0072" scored OP06-012 0.8 and OP06-007 0.25).
#  3 NAME-ONLY: a card confirmed by its name with no number read only if that name has ONE number in the game's
#    catalogue, or every same-name number is on the shortlist and the picture separates them by the margin (One Piece
#    24248231: Jewelry Bonney OP08-105 confirmed by name; the truth was OP12-118, not on the shortlist).
CLEAN_FRACTION = re.compile(r"(?<![0-9/])([0-9]{1,3})/([0-9]{2,3})(?![0-9/])")
CLEAN_PREFIXED = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,4}[0-9]{1,2})-([0-9]{3})(?![0-9])")
TAIL_PREFIXED = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,4}[0-9]{1,2})\s*[-‐–—]\s*([0-9]{4,5})(?![0-9])")
TAIL_SCORE = 0.95
NAME_ONLY_BELOW = 0.5          # a number agreement under this is "no number read" (prefix alone, or nothing)
PREFIX_ONLY = 0.25             # recipes.number_agreement's score for the set prefix alone


def norm_number(number: object) -> str | None:
    """A card number in the clean form the veto compares: "136/187" -> "136/187", "OP06-007" -> "OP06-7"."""
    text = str(number or "").upper().replace(" ", "")
    fraction = re.fullmatch(r"0*([0-9]{1,3})/0*([0-9]{2,3})", text)
    if fraction:
        return f"{int(fraction.group(1))}/{int(fraction.group(2))}"
    prefixed = re.fullmatch(r"([A-Z]{1,4}[0-9]{1,2})-0*([0-9]{1,3})", text)
    if prefixed:
        return f"{prefixed.group(1)}-{int(prefixed.group(2))}"
    return None


def clean_numbers(text: str) -> set[str]:
    out = {f"{int(m.group(1))}/{int(m.group(2))}" for m in CLEAN_FRACTION.finditer(text or "")}
    out |= {f"{m.group(1).upper()}-{int(m.group(2))}" for m in CLEAN_PREFIXED.finditer(text or "")}
    return out


def lookup_forms(clean: str) -> str:
    """A clean number as the catalogue stores it: "136/187" stays; "OP06-7" -> "OP06-007"."""
    if "/" in clean:
        return clean
    prefix, _, digits = clean.partition("-")
    return f"{prefix}-{int(digits):03d}"


def clean_name_lines(text: str, known: Callable[[str], bool], min_len: int = 4) -> list[str]:
    """Rule 4's cleanly read names: a line of the read that is, letter for letter, a catalogue name of the game."""
    out = []
    for line in str(text or "").split("|"):
        key = base_name(line)
        if len(key) >= min_len and known(key) and key not in out:
            out.append(key)
    return out


def contradicted(text: str, chosen: Mapping[str, Any]) -> bool:
    """Rule 1: clean full numbers were read, of the chosen card's kind, and none is the chosen card's."""
    mine = norm_number(chosen.get("number"))
    if mine is None:
        return False
    kind = "/" in mine
    read = {n for n in clean_numbers(text) if ("/" in n) == kind}
    return bool(read) and mine not in read


def tail_score(text: str, number: object) -> float:
    """Rule 2: a read like OP06-0072 for OP06-007 (the full number, then stray digits)."""
    mine = str(number or "").upper().replace(" ", "")
    if "-" not in mine:
        return 0.0
    prefix, _, digits = mine.partition("-")
    digits = re.sub(r"[^0-9]", "", digits)
    for m in TAIL_PREFIXED.finditer(text or ""):
        if m.group(1).upper() == prefix and digits and m.group(2).startswith(digits):
            return TAIL_SCORE
    return 0.0


def base_name(name: object) -> str:
    """A name as the catalogue repeats it across numbers: "Jewelry Bonney (118)" -> "jewelrybonney"."""
    text = re.sub(r"\s*[(（][^)）]*[)）]", "", str(name or ""))
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def name_only_ok(chosen: Mapping[str, Any], shortlist_: Sequence[Mapping[str, Any]], margin: float) -> bool:
    """Rule 3 for a name-only confirmation."""
    numbers = int(chosen.get("name_numbers") or 0)
    if numbers <= 1:
        return True
    mine = norm_number(chosen.get("number")) or str(chosen.get("number"))
    same = {}
    for c in shortlist_:
        if base_name(c.get("name")) == base_name(chosen.get("name")):
            key = norm_number(c.get("number")) or str(c.get("number"))
            same[key] = max(same.get(key, -1.0), float(c.get("sim") or 0.0))
    if len(same) < numbers:
        return False                     # a same-name card is missing from the shortlist: the picture cannot rule it out
    others = [v for k, v in same.items() if k != mine]
    return not others or float(chosen.get("sim") or 0.0) - max(others) >= margin


def candidates(nearest: Sequence[Mapping[str, Any]], url_rows: Mapping[str, Mapping[str, Any]],
               text_cands: Sequence[Mapping[str, Any]], text_sim: Callable[[str], float | None],
               agreement: Callable[[Mapping[str, Any]], Mapping[str, Any]],
               name_numbers: Callable[[Mapping[str, Any]], int] | None = None,
               union_rows: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """One scan's candidates: the reader's nearest (in its order, its similarity) and today's text candidates not among
    them (similarity from the same pinned picture model), each with its agreement score; best similarity first."""
    out, seen = [], set()
    for rank, near in enumerate(nearest):
        row = url_rows.get(str(near.get("url")))
        if row is None or near["url"] in seen:
            continue
        seen.add(near["url"])
        out.append(_compact(row, float(near.get("sim") or 0.0), rank, "vector"))
    for row in text_cands:
        url = str(row.get("image_url") or "")
        sim = text_sim(url) if url else None
        if not url or url in seen or sim is None:
            continue
        seen.add(url)
        out.append(_compact(row, sim, None, "text"))
    for row in union_rows:                 # rule 4: every card whose cleanly read number or name it carries
        url = str(row.get("image_url") or "")
        sim = text_sim(url) if url else None
        if not url or url in seen or sim is None:
            continue
        seen.add(url)
        out.append(_compact(row, sim, None, "union"))
    for c in out:
        a = agreement(c)
        c["agreement"] = {k: float(a.get(k) or 0.0) for k in ("score", "number", "name", "set")}
        c["why"] = dict(a.get("why") or {})
        if name_numbers is not None:
            c["name_numbers"] = name_numbers(c)
    return sorted(out, key=lambda c: -c["sim"])


def _compact(row: Mapping[str, Any], sim: float, rank: int | None, source: str) -> dict[str, Any]:
    return {"number": row.get("number") or row.get("card_number"), "name": row.get("name"),
            "provider_id": row.get("provider_id"), "image_url": row.get("image_url"), "set_id": row.get("set_id"),
            "system": row.get("system_code"),
            "sim": round(sim, 4), "vrank": rank, "source": source}


def shortlist(cands: Sequence[Mapping[str, Any]], k: int, union: bool = False) -> list[Mapping[str, Any]]:
    """The reader's top k plus every text candidate (and, with rule 4, every union candidate), best similarity first."""
    return [c for c in cands if c["source"] == "text" or (union and c["source"] == "union")
            or (c["vrank"] is not None and c["vrank"] < k)]


def raised(cands: Sequence[Mapping[str, Any]], photo_vec, refs: Sequence[Mapping[str, Any]], card_key, sim) -> list[dict]:
    """RAISE-ONLY: a candidate whose card has scan references takes the best of its own similarity and theirs. No
    reference adds a candidate; the order is re-sorted, nothing else changes."""
    best: dict[str, float] = {}
    for ref in refs:
        key = card_key({"number": ref["number"], "name": ref["name"]})
        value = sim(photo_vec, ref["vec"])
        if value > best.get(key, -1.0):
            best[key] = value
    out = []
    for c in cands:
        lift = best.get(card_key(c))
        out.append({**c, "sim": max(c["sim"], lift), "raised": True} if lift is not None and lift > c["sim"] else dict(c))
    return sorted(out, key=lambda c: -c["sim"])


def variant_lists(rows: Sequence[Mapping[str, Any]], scan_refs, card_key_row, recipes) -> None:
    """Fills row["_vlists"][variant] = the ordered candidate list for every variant (dev rows with vector data)."""
    # Raise-only scan references were dropped from R7 (the lead, 11 Dec: they added 1-2 wrongs under R7u on 561b498);
    # raised() stays for a later look.
    for row in rows:
        data = row.get("_vector")
        if not data:
            continue
        text = str(data.get("text") or "")
        lists = {}
        for k in KS:
            for union in (False, True):
                base = shortlist(data["cands"], k, union)
                key = f"vector_k{k}" + ("_u" if union else "")
                lists[key] = base
                lists[key + "_t"] = rescored(base, text, recipes.WEIGHTS)
        row["_vlists"] = lists


def rescored(cands: Sequence[Mapping[str, Any]], text: str, weights: Mapping[str, float]) -> list[dict[str, Any]]:
    """Rule 2 applied: a candidate's number agreement is at least its OCR-tail score; the total is recomputed."""
    out = []
    for c in cands:
        tail = tail_score(text, c.get("number"))
        a = dict(c.get("agreement") or {})
        if tail > float(a.get("number") or 0.0):
            a["number"] = tail
            a["score"] = round(sum(weights[k] * float(a.get(k) or 0.0) for k in ("number", "name", "set")), 4)
            c = {**c, "agreement": a, "why": {**(c.get("why") or {}), "number": "read with stray digits after it"}}
        out.append(c)
    return out


def variants() -> list[str]:
    # 12 Dec (lead): "_rules_numreq": rules 1, 2 and 4, and rule 5 (a number must confirm; never the name alone).
    return [f"R7_k{k}{suffix}" for k in KS
            for suffix in ("", "_rules", "_rules_numreq", "_rules_prefixreq") + tuple(f"_rules_no{i}" for i in (1, 2, 3, 4))]


def rules_of(variant: str) -> set[int]:
    """Which of rules 1-4 a variant uses: none, all ("_rules"), or all but one ("_rules_noN": the ablation)."""
    if "_rules" not in variant:
        return set()
    if variant.endswith("_rules_numreq"):
        return {1, 2, 4, 5}
    if variant.endswith("_rules_prefixreq"):
        return {1, 2, 4, 6}
    off = {int(variant[-1])} if "_rules_no" in variant else set()
    return {1, 2, 3, 4} - off


def _list_name(variant: str) -> str:
    k = variant.split("_")[1]           # "k60"
    on = rules_of(variant)
    return f"vector_{k}" + ("_u" if 4 in on else "") + ("_t" if 2 in on else "")


def per_game_ok(chosen: Mapping[str, Any], game: str | None, number_min: float, name_floor: float) -> bool:
    """Pokémon and Masters: the number must agree. One Piece and Fusion World: the number, or the name at name_floor."""
    a = chosen.get("agreement") or {}
    number, name = float(a.get("number") or 0.0), float(a.get("name") or 0.0)
    if (chosen.get("system") or game) in NUMBER_GAMES:
        return number >= number_min
    return number >= number_min or name >= name_floor


def rule_veto(row: Mapping[str, Any], chosen: Mapping[str, Any], shortlist_: Sequence[Mapping[str, Any]],
              margin: float, on=frozenset({1, 3})) -> str | None:
    """Rules 1 and 3 (those of them on) on a chosen card: the reason it is vetoed, or None."""
    text = str((row.get("_vector") or {}).get("text") or "")
    if 1 in on and contradicted(text, chosen):
        return "contradiction"
    if 3 in on and float((chosen.get("agreement") or {}).get("number") or 0.0) < NAME_ONLY_BELOW \
            and not name_only_ok(chosen, shortlist_, margin):
        return "name_only"
    # Rule 5 (12 Dec, the lead, after 7249026: all 4 of R7c's dev wrongs were confirmed by the name alone): a number
    # must confirm the answer; a name never does on its own.
    if 5 in on and float((chosen.get("agreement") or {}).get("number") or 0.0) < NAME_ONLY_BELOW:
        return "no_number"
    # Rule 6: the same, but the set prefix alone (0.25) is enough; the name alone (0) never is.
    if 6 in on and float((chosen.get("agreement") or {}).get("number") or 0.0) < PREFIX_ONLY:
        return "no_number"
    return None


def _vetoes(dev, folds, fold_of, lists, recipes, on=frozenset({1, 3})) -> dict[str, Any]:
    """At each fold's fitted point, which scans rules 1 and 3 silenced, and whether the vetoed card was right."""
    out: dict[str, Any] = {"contradiction": [], "name_only": [], "no_number": []}
    for fold in folds:
        if fold["point"] is None:
            continue
        k, floor, margin = fold["point"][:3]
        for row in (r for r in dev if fold_of(r) == fold["fold"]):
            chosen = recipes.r2_decide(row["_vlists"][lists], k, floor, margin)
            why = chosen and rule_veto(row, chosen, row["_vlists"][lists], margin, on)
            if why:
                out[why].append({"run": str(row["run"]), "game": row.get("game"), "vetoed": chosen.get("number"),
                                 "vetoed_was_truth": str(norm_number(chosen.get("number"))) == str(norm_number(row.get("truth_number")))})
    return out


def wrong_detail(row: Mapping[str, Any], chosen: Mapping[str, Any], shortlist_: Sequence[Mapping[str, Any]],
                 number_key) -> dict[str, Any]:
    """A dev wrong answer, named (dev scans may be looked at; never a test scan)."""
    others = [c for c in shortlist_ if number_key(c) != number_key(chosen)]
    runner = max(others, key=lambda c: c["agreement"]["score"], default=None)
    truth_rank = next((i for i, c in enumerate(shortlist_) if str(c.get("number")) == str(row.get("truth_number"))), None)
    return {"run": str(row.get("run")), "game": row.get("game"),
            "truth": {"number": row.get("truth_number"), "name": row.get("truth_name"), "rank_in_shortlist": truth_rank},
            "chosen": {k: chosen.get(k) for k in ("number", "name", "set_id", "system", "source", "vrank", "sim")}
            | {"agreement": chosen.get("agreement"), "why": chosen.get("why")},
            "runner_up_other_number": None if runner is None else
            {k: runner.get(k) for k in ("number", "name", "sim")} | {"agreement": runner.get("agreement")},
            "read_text": str((row.get("_vector") or {}).get("text") or "")[:400]}


def _quant(values: Sequence[float]) -> dict[str, Any]:
    ordered = sorted(v for v in values if v is not None)
    if not ordered:
        return {"n": 0}
    return {"n": len(ordered), "p50": round(ordered[len(ordered) // 2], 1),
            "p95": round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 1)}


def checker(chosen: Mapping[str, Any], weights: Mapping[str, float]) -> str:
    """Which check carried the confirmation: number, name or set (the largest weighted part)."""
    a = chosen.get("agreement") or {}
    parts = {k: weights[k] * float(a.get(k) or 0.0) for k in ("number", "name", "set")}
    return max(parts, key=parts.get) if any(parts.values()) else "none"


def _held_out(dev, decide, folds, fold_of, right) -> dict[str, tuple[str, Any]]:
    """Per scan: (RIGHT / WRONG / SILENT, chosen) at the point fitted without its fold."""
    per = {}
    for fold in folds:
        for row in (r for r in dev if fold_of(r) == fold["fold"]):
            chosen = decide(row, *fold["point"]) if fold["point"] is not None else None
            per[str(row["run"])] = ("SILENT", None) if chosen is None else (("RIGHT" if right(row, chosen) else "WRONG"), chosen)
    return per


def as_report_form(per: Mapping[str, tuple[str, Any]]) -> dict[str, list]:
    """Per scan: [verdict, the chosen number, or "today" when today's answer stood, or None when silent]."""
    return {run: [v[0], ("today" if v[1].get("today") else v[1].get("number")) if v[1] else None]
            for run, v in sorted(per.items())}


def report(rows: Sequence[Mapping[str, Any]], recipes, right_card, today_outcome: Callable[[Mapping[str, Any]], str],
           card_of: Callable[[str], bool], blurred, scan_refs, card_key_row) -> dict[str, Any]:
    """Dev only: R7 and R7u per variant, cross-validated, by game and blur, ceilings, checks, worse_than_today, ms."""
    dev = [r for r in rows if str(r.get("split") or "").startswith("dev") and r.get("_vector")]
    if not dev:
        return {"scans": 0, "note": "no vector data (reader not configured or every call refused)"}
    variant_lists(dev, scan_refs, card_key_row, recipes)
    margins = [m for m in recipes.MARGINS if m > 0]          # Fable: a margin over a different number is required
    grid = [(k, f, m) for k in DECIDE_KS for f in recipes.FLOORS for m in margins]
    grid_pergame = [p + (n, nf) for p in grid for n in NUMBER_MINS for nf in NAME_FLOORS]
    grid_margin0 = [(k, f, m) for k in DECIDE_KS for f in recipes.FLOORS for m in recipes.MARGINS]

    def fold_of(row):
        return str(row.get("split"))

    def today_right(row):
        return card_of(today_outcome(row))

    def today_wrong(row):
        return today_outcome(row) == "WRONG"

    def today_answers(row):
        return today_outcome(row) != "SILENT"

    games = sorted({r.get("game") or "?" for r in dev})
    out: dict[str, Any] = {"scans": len(dev), "today": {
        "answered": sum(1 for r in dev if today_answers(r)), "right": sum(1 for r in dev if today_right(r)),
        "wrong": sum(1 for r in dev if today_wrong(r))}, "variants": {}}
    for name in variants():
        lists = _list_name(name)

        pergame = name.endswith("_pergame")

        base_memo: dict = {}         # r2_decide does not depend on the per-game limits: computed once per point

        on = rules_of(name)
        rules = bool(on)

        def decide(row, k, floor, margin, number_min=None, name_floor=None, lists=lists, base_memo=base_memo, on=on):
            slot = (str(row["run"]), k, floor, margin)
            if slot not in base_memo:
                chosen = recipes.r2_decide(row["_vlists"][lists], k, floor, margin)
                if chosen is not None and on and rule_veto(row, chosen, row["_vlists"][lists], margin, on):
                    chosen = None
                base_memo[slot] = chosen
            chosen = base_memo[slot]
            if chosen is not None and number_min is not None and not per_game_ok(chosen, row.get("game"), number_min, name_floor):
                return None
            return chosen
        name_grid = grid_pergame if pergame else grid

        def decide_u(row, *point, decide=decide):
            return {"today": True} if today_answers(row) else decide(row, *point)

        def right_u(row, chosen):
            return today_right(row) if chosen.get("today") else right_card(row, chosen)
        r7 = recipes.cross_validate(dev, decide, name_grid, right_card, fold_of)
        r7_m0 = recipes.cross_validate(dev, decide, grid_margin0, right_card, fold_of) if not pergame else None
        r7u = recipes.cross_validate(dev, decide_u, name_grid, right_u, fold_of)
        per7 = _held_out(dev, decide, r7["folds"], fold_of, right_card)
        per7u = _held_out(dev, decide_u, r7u["folds"], fold_of, right_u)
        # R7c (the lead, 11 Dec): today's answer stands; R7 at R7's OWN fitted point (not refitted on today's
        # silences) fills today's silences.
        per7c: dict[str, tuple[str, Any]] = {}
        disagree = []
        for r in dev:
            run = str(r["run"])
            if today_answers(r):
                per7c[run] = ("RIGHT" if today_right(r) else "WRONG", {"today": True})
                verdict, chosen = per7[run]
                if chosen is not None and verdict != ("RIGHT" if today_right(r) else "WRONG"):
                    today_first = (r.get("firsts") or {}).get("free_reader/fr1-today") or {}
                    disagree.append({"run": run, "game": r.get("game"), "today": today_outcome(r),
                                     "today_card": {k: today_first.get(k) for k in ("number", "name")} if today_first else None,
                                     "r7": verdict, "r7_card": {k: chosen.get(k) for k in ("number", "name")}})
            else:
                per7c[run] = per7[run]
        in_list = {str(r["run"]) for r in dev if any(right_card(r, c) for c in r["_vlists"][lists])}

        def split(group, per):
            return {"scans": len(group), "right": sum(1 for r in group if per[str(r["run"])][0] == "RIGHT"),
                    "wrong": sum(1 for r in group if per[str(r["run"])][0] == "WRONG"),
                    "silent": sum(1 for r in group if per[str(r["run"])][0] == "SILENT"),
                    "card_in_shortlist": sum(1 for r in group if str(r["run"]) in in_list),
                    "silent_truth_shortlisted": sum(1 for r in group if per[str(r["run"])][0] == "SILENT" and str(r["run"]) in in_list),
                    "silent_truth_missing": sum(1 for r in group if per[str(r["run"])][0] == "SILENT" and str(r["run"]) not in in_list),
                    "today_right": sum(1 for r in group if today_right(r))}

        def summary(cv):
            return {k: cv[k] for k in ("total_held_out", "range_per_fold", "same_point_in_every_fold")} \
                | {"points": [f["point"] for f in cv["folds"]]}
        checks: dict[str, dict[str, int]] = {}
        for r in dev:
            verdict, chosen = per7[str(r["run"])]
            if verdict == "RIGHT":
                g = checks.setdefault(r.get("game") or "?", {})
                c = checker(chosen, recipes.WEIGHTS)
                g[c] = g.get(c, 0) + 1
        out["variants"][name] = {
            "R7": summary(r7), "R7_margin_0_allowed": summary(r7_m0) if r7_m0 else None, "R7u": summary(r7u),
            "R7c": {"total_held_out": {"scans": len(dev),
                                       "answered": sum(1 for v in per7c.values() if v[0] != "SILENT"),
                                       "right": sum(1 for v in per7c.values() if v[0] == "RIGHT"),
                                       "wrong": sum(1 for v in per7c.values() if v[0] == "WRONG")},
                    "points": [f["point"] for f in r7["folds"]],
                    "R7_answers_where_today_answers_differently": disagree,
                    "worse_than_today": {
                        "new_wrong": sum(1 for r in dev if per7c[str(r["run"])][0] == "WRONG" and not today_wrong(r)),
                        "lost_right": sum(1 for r in dev if today_right(r) and per7c[str(r["run"])][0] != "RIGHT")}},
            "R7c_by_game": {g: split([r for r in dev if (r.get("game") or "?") == g], per7c) for g in games},
            # dev only: each scan's R7c verdict and chosen number, so the test code path can be checked against it
            "R7c_per_run": as_report_form(per7c),
            "candidates_outside_top_scored": sum(1 for r in dev for c in r["_vlists"][lists]
                                                 if c.get("source") == "vector" and (c.get("vrank") or 0) >= TOP_SCORED),
            "rules_on": sorted(on),
            "vetoes_at_fitted_points": _vetoes(dev, r7["folds"], fold_of, lists, recipes, on) if rules else None,
            "wrongs": {"R7": [wrong_detail(r, per7[str(r["run"])][1], r["_vlists"][lists], recipes.number_key)
                              for r in dev if per7[str(r["run"])][0] == "WRONG"],
                       "R7u": [wrong_detail(r, per7u[str(r["run"])][1], r["_vlists"][lists], recipes.number_key)
                               for r in dev if per7u[str(r["run"])][0] == "WRONG"
                               and not per7u[str(r["run"])][1].get("today")],
                       "R7u_today_wrong": sum(1 for r in dev if per7u[str(r["run"])][0] == "WRONG"
                                              and per7u[str(r["run"])][1].get("today"))},
            "ceiling_card_in_shortlist": len(in_list),
            "R7_by_game": {g: split([r for r in dev if (r.get("game") or "?") == g], per7) for g in games},
            "R7u_by_game": {g: split([r for r in dev if (r.get("game") or "?") == g], per7u) for g in games},
            "R7u_blurred": split([r for r in dev if blurred(r)], per7u),
            "R7u_sharp": split([r for r in dev if blurred(r) is False], per7u),
            "R7_confirmed_by": checks,
            "R7u_worse_than_today": {
                "new_wrong": sum(1 for r in dev if per7u[str(r["run"])][0] == "WRONG" and not today_wrong(r)),
                "lost_right": sum(1 for r in dev if today_right(r) and per7u[str(r["run"])][0] != "RIGHT")},
            "raised_in_top20_p50": _p50([sum(1 for c in r["_vlists"][lists][:20] if c.get("raised")) for r in dev]),
        }
    out["added_ms"] = {
        "shortlist_reader_round_trip": _quant([(r.get("_vector") or {}).get("ms") for r in dev]),
        "reader_round_trip_first_call_per_game": [(r.get("game"), (r.get("_vector") or {}).get("ms")) for r in dev
                                                  if (r.get("_vector") or {}).get("first_of_game")],
        "reader_round_trip_after_first_per_game": _quant([(r.get("_vector") or {}).get("ms") for r in dev
                                                          if not (r.get("_vector") or {}).get("first_of_game")]),
        "reader_round_trip_by_game": {g: _quant([(r.get("_vector") or {}).get("ms") for r in dev if r.get("game") == g])
                                      for g in sorted({str(r.get("game")) for r in dev})},
        "agreement_over_shortlist": _quant([(r.get("_vector") or {}).get("agree_ms") for r in dev]),
        "agreement_top60_plus_read_only": _quant([(r.get("_vector") or {}).get("agree_top_ms") for r in dev]),
        "top_scored_note": "k60 variants use only the reader's top 60 plus text and union candidates, so scoring only "
                           "those gives them identical answers (candidates_outside_top_scored counts any exception); "
                           "k200 variants need the full scoring.",
        "note": "on top of the shortlist: the agreement scoring over it, reusing today's whole-card read (no new read); "
                "raising and the decision are under 1 ms. Live, the reader call runs beside today's read."}
    out["note"] = ("dev only, cross-validated over the dev folds (fit on the others, scored on each). R7 requires a "
                   "margin > 0 over a different number; R7_margin_0_allowed is the same with 0 allowed (the earlier "
                   "R2 failure mode). R7u: today's answer stands; R7 fills silences. Test side never scored.")
    for r in dev:
        r.pop("_vlists", None)
    return out


def _p50(values: Sequence[int]) -> int | None:
    ordered = sorted(values)
    return ordered[len(ordered) // 2] if ordered else None


__all__ = ["candidates", "shortlist", "raised", "variant_lists", "variants", "report", "KS", "DECIDE_KS"]


# --- The ONE pre-registered test scoring of R7c (Plan 25 D2, written 11 Dec 2026 before the ff97458 dev run). ---
# Fixed, never fitted on test. Changing any of these needs Fable and a new dated entry in Plan 25.
# The pre-registrations. "v1" is the one made on 11 Dec. 12 Dec (b05e769): the test path on dev differed from the dev
# report on 10 scans, all because no fold fitted v1's point any more (the folds chose (60, .4, .05) x2, (60, .3, .1) x2
# and (200, .3, .05)). Not a code difference: the dev report answers each fold at its own fitted point. "v2" is the
# proposed re-registration (k200, number or prefix required: 64/0 held-out at (200, .3, .05) in every fold), so the
# two paths agree by construction. BENCH_R7C_REGISTRATION picks one; v1 stays the default until Fable agrees.
R7C_REGISTRATIONS = {
    "v1": {"point": (60, 0.3, 0.05), "rules": frozenset({1, 2, 3, 4}), "list": "vector_k60_u_t", "variant": "R7_k60_rules",
           "bar": "wrong"},
    # Fable, 12 Dec 2026 (approved for scoring 2): pass = 0 NEW wrongs vs today's reader (R7c answers today first, so
    # today's own wrongs are not R7c's) AND right >= today's right + 4; the dev precondition uses the same count.
    "v2": {"point": (200, 0.3, 0.05), "rules": frozenset({1, 2, 4, 6}), "list": "vector_k200_u_t",
           "variant": "R7_k200_rules_prefixreq", "bar": "new_wrong"},
}


def r7c_registration() -> str:
    import os  # noqa: PLC0415
    name = (os.getenv("BENCH_R7C_REGISTRATION") or "v1").strip()
    return name if name in R7C_REGISTRATIONS else "v1"


_R7C = R7C_REGISTRATIONS[r7c_registration()]
R7C_POINT = _R7C["point"]                # k, floor, margin
R7C_RULES = _R7C["rules"]
R7C_LIST = _R7C["list"]                  # the reader's top k + text + union (rule 4), OCR-tail rescored (rule 2)
R7C_PASS_EXTRA = 4                       # right-first at least today's + 4, and 0 (new) wrong
R7C_SCORING = 2                          # the test scoring R7c was pre-registered as (Plan 25 D2); never another
R7C_AGREE_P95_MS = 300.0
R7C_VARIANT = _R7C["variant"]            # the dev report's variant that is R7c's list and rules
R7C_BAR = _R7C["bar"]                    # which wrongs the bar counts: all R7c wrongs (v1) or new ones vs today (v2)


TOP_UNSCORED = {"score": 0.0, "number": 0.0, "name": 0.0, "set": 0.0}


def side_path(rows: Sequence[Mapping[str, Any]], recipes, right_card, today_outcome, card_of,
              top_scored_only: bool = False) -> tuple[dict[str, Any], dict[str, tuple[str, Any]] | None]:
    """THE code path the test side is scored by, usable on any side: the vector-data checks, the lists, R7c at the
    fixed point. (facts, per-scan answers); answers are None when a scan lacks vector data or a computed union."""
    facts = {"scans": len(rows), "no_vector_data": sum(1 for r in rows if not r.get("_vector")),
             "union_not_computed": sum(1 for r in rows if r.get("_vector") and not r["_vector"].get("union_computed")),
             "union_nonempty": sum(1 for r in rows if (r.get("_vector") or {}).get("union"))}
    if not rows or facts["no_vector_data"] or facts["union_not_computed"]:
        return facts, None
    variant_lists(rows, None, None, recipes)
    if top_scored_only:
        # As the live reader would score it (the lead, 11 Dec): agreement only for its top TOP_SCORED vector candidates
        # (plus the text and union ones); a vector candidate further down keeps its similarity, with no agreement.
        for r in rows:
            lists = r.get("_vlists") or {}
            if R7C_LIST in lists:
                lists[R7C_LIST] = [{**c, "agreement": dict(TOP_UNSCORED)}
                                   if c.get("source") == "vector" and (c.get("vrank") or 0) >= TOP_SCORED else c
                                   for c in lists[R7C_LIST]]
    per = r7c_fixed(rows, recipes, right_card, today_outcome, card_of)
    for r in rows:
        r.pop("_vlists", None)
    return facts, per


def r7c_fixed(rows: Sequence[Mapping[str, Any]], recipes, right_card, today_outcome, card_of) -> dict[str, tuple[str, Any]]:
    """Per scan: R7c at the pre-registered point (today first; R7 fills today's silences). Needs _vlists."""
    k, floor, margin = R7C_POINT
    out = {}
    for row in rows:
        outcome = today_outcome(row)
        if outcome != "SILENT":
            out[str(row["run"])] = ("RIGHT" if card_of(outcome) else "WRONG", {"today": True})
            continue
        lists = row.get("_vlists") or {}
        chosen = recipes.r2_decide(lists.get(R7C_LIST) or [], k, floor, margin) if lists else None
        if chosen is not None and rule_veto(row, chosen, lists[R7C_LIST], margin, R7C_RULES):
            chosen = None
        out[str(row["run"])] = ("SILENT", None) if chosen is None else (("RIGHT" if right_card(row, chosen) else "WRONG"), chosen)
    return out


def r7c_counts(rows, per, today_outcome, card_of, wilson) -> dict[str, Any]:
    """Aggregate only: R7c and today on the same scans, with 95% intervals. Never a scan's detail."""
    n = len(rows)
    right = sum(1 for r in rows if per[str(r["run"])][0] == "RIGHT")
    wrong = sum(1 for r in rows if per[str(r["run"])][0] == "WRONG")
    new_wrong = sum(1 for r in rows if per[str(r["run"])][0] == "WRONG" and today_outcome(r) != "WRONG")
    answered = right + wrong
    t_right = sum(1 for r in rows if card_of(today_outcome(r)))
    t_wrong = sum(1 for r in rows if today_outcome(r) == "WRONG")
    t_answered = sum(1 for r in rows if today_outcome(r) != "SILENT")
    return {"scans": n, "R7c": {"answered": answered, "right": right, "wrong": wrong, "new_wrong_vs_today": new_wrong,
                                "right_ci95": wilson(right, n), "wrong_ci95": wilson(wrong, answered or 0)},
            "today": {"answered": t_answered, "right": t_right, "wrong": t_wrong,
                      "right_ci95": wilson(t_right, n), "wrong_ci95": wilson(t_wrong, t_answered or 0)}}


def bar_wrongs(counts: Mapping[str, Any]) -> int:
    """The wrongs the registered bar counts (R7C_BAR)."""
    r7c = counts["R7c"]
    return int(r7c["new_wrong_vs_today"] if R7C_BAR == "new_wrong" else r7c["wrong"])


def r7c_test_scoring(rows, recipes, right_card, today_outcome, card_of, wilson, score_test: bool,
                     dev_report: Mapping[str, Any], scorings_so_far: int) -> dict[str, Any]:
    """The dev precondition, always reported; the test side scored once, aggregate only, only when unlocked and the
    precondition holds in this same run. 11 Dec (after the VOID attempt): the test code path (side_path) is first run
    on the dev scans and must give the dev report's answers exactly; every scan must have vector data and a computed
    union."""
    dev = [r for r in rows if str(r.get("split") or "").startswith("dev")]
    dev_facts, dev_per = side_path(dev, recipes, right_card, today_outcome, card_of)
    variant = (dev_report.get("variants") or {}).get(R7C_VARIANT) or {}
    p95 = ((dev_report.get("added_ms") or {}).get("agreement_top60_plus_read_only") or {}).get("p95")
    outside = variant.get("candidates_outside_top_scored")
    report_points = (variant.get("R7c") or {}).get("points") or []
    report_answers = variant.get("R7c_per_run")
    test_path_on_dev = as_report_form(dev_per) if dev_per is not None else None
    differing = (sorted(run for run in set(test_path_on_dev) | set(report_answers)
                        if test_path_on_dev.get(run) != report_answers.get(run))
                 if test_path_on_dev is not None and report_answers is not None else None)
    dev_counts = r7c_counts(dev, dev_per, today_outcome, card_of, wilson) if dev_per is not None else None
    # 12 Dec 2026 (v2 is k200): the check is that scoring only the top TOP_SCORED, as live does, changes no dev answer.
    # For k <= TOP_SCORED no candidate is beyond it, as before; for k200 the test path is run on dev both ways.
    top_changes = None
    if R7C_POINT[0] > TOP_SCORED and dev_per is not None:
        _, dev_top = side_path(dev, recipes, right_card, today_outcome, card_of, top_scored_only=True)
        top_changes = sorted(run for run in dev_per if dev_top is None or dev_top.get(run) != dev_per.get(run))
    checks = {"dev_every_scan_has_vector_data_and_union": dev_per is not None,
              "r7c_dev_wrong_0": bool(dev_counts) and bar_wrongs(dev_counts) == 0,
              "dev_report_at_the_point_in_every_fold": bool(report_points) and all(
                  tuple(p) == R7C_POINT for p in report_points),
              "test_path_on_dev_identical_to_dev_path": differing == [],
              "agreement_p95_under_300ms": p95 is not None and p95 < R7C_AGREE_P95_MS,
              "top60_scoring_changes_no_answer": (outside == 0) if R7C_POINT[0] <= TOP_SCORED else top_changes == []}
    held = all(checks.values())
    result: dict[str, Any] = {
        "preregistered": {"registration": r7c_registration(), "variant": R7C_VARIANT, "bar_counts": R7C_BAR,
                          "point": list(R7C_POINT), "rules": sorted(R7C_RULES), "list": R7C_LIST, "today_first": True,
                          "pass_bar": (f"0 {'new wrongs vs today' if R7C_BAR == 'new_wrong' else 'wrong'} and "
                                       f"right >= today's right + {R7C_PASS_EXTRA}")},
        "dev_at_point": dev_counts, "dev_facts": dev_facts,
        "dev_answers_at_point": test_path_on_dev,
        "top_scored_only_changed_dev_runs": top_changes,
        "precondition": {**checks, "agreement_p95_ms": p95, "held": held,
                         # Fable's names for the same check (the test scoring function on dev vs the CV path)
                         "dev_test_path_identical": differing == [],
                         "dev_test_path_differences": len(differing) if differing is not None else None,
                         "test_path_vs_dev_path_differing_runs": differing,
                         "fold_points_in_dev_report": [list(p) if p else None for p in report_points]}}
    if not score_test:
        result["test"] = "locked"
        return result
    if scorings_so_far != R7C_SCORING - 1:
        result["test"] = (f"REFUSED: R7c's one pre-registered scoring is number {R7C_SCORING}; this would be number "
                          f"{scorings_so_far + 1}. A new test scoring needs a new pre-registration.")
        return result
    if not held:
        result["test"] = "REFUSED: the dev precondition did not hold in this run; the test side was not scored"
        return result
    test = [r for r in rows if r.get("split") == "test"]
    test_facts, per = side_path(test, recipes, right_card, today_outcome, card_of)
    result["test_facts"] = test_facts                    # counts only: scans, vector data, unions
    if per is None:
        # 11 Dec: without the vector first stage R7c is just today's reader; such a run shows no test figure at all.
        result["test"] = (f"REFUSED: {test_facts['no_vector_data']} of {test_facts['scans']} test scans have no vector "
                          f"data and {test_facts['union_not_computed']} no computed union; the test side was not scored")
        return result
    counts = r7c_counts(test, per, today_outcome, card_of, wilson)
    passed = bar_wrongs(counts) == 0 and counts["R7c"]["right"] >= counts["today"]["right"] + R7C_PASS_EXTRA
    result["test"] = {**counts, "no_vector_data": 0, "passed": passed,
                      "scoring_number": scorings_so_far + 1,
                      "record": f"add scoring {scorings_so_far + 1} (R7c, this bench version, today's date, the counts "
                                "above, passed/failed) to bench_splits.json test_scorings and Plan 25 D2"}
    return result


# --- R7c, voted game (Fable, 11 Dec, after the truth audit). Dev only until a new pre-registration. ---
# The scanner does not know the game. It votes: a cleanly read number found in exactly one game decides; else a
# cleanly read name line found in exactly one game; else the picture: each game's index gives its top VOTE_TOP
# similarities, their mean is the game's score, and the best score wins. A picture vote whose margin over the
# second game is under the threshold is UNCERTAIN: R7c then either abstains (today's answer stands, else silent) or
# searches the top two games together. Same fixed point and rules as R7c.
VOTE_TOP = 5
VOTE_MARGINS = (0.0, 0.01, 0.02, 0.03, 0.05)
VOTE_MODES = ("abstain", "top2", "top2_number", "prior", "number_always")
# Fable, 11 Dec: while the game is uncertain, a NAME-only confirmation is not allowed (Dragon Ball names recur across
# Fusion World and Masters): the top-two search must agree on the NUMBER. A read number counts from this agreement up
# (an exact read is 1.0; rule 2's OCR tail 0.95).
NUMBER_CONFIRMS = 0.95
PRIOR_WINDOW_S = 1800   # the seller's last confirmed game counts for 30 minutes


def game_scores(per_game: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, float]:
    out = {}
    for game, near in per_game.items():
        sims = sorted((float(n.get("sim") or 0.0) for n in near), reverse=True)[:VOTE_TOP]
        if sims:
            out[game] = sum(sims) / len(sims)
    return out


FW, MASTERS, OP, PK = ("DRAGON_BALL_SUPER_FUSION_WORLD", "DRAGON_BALL_SUPER_MASTERS", "ONE_PIECE_CARD_GAME",
                       "POKEMON_TCG")
# v2 (lead, 11 Dec, after 08f74e6: the picture vote called 5 Fusion World scans Masters and 2 One Piece scans
# Pokemon): the set-code PREFIX of a number read, even when the whole number is not clean, and the card's own game
# words. The prefix is followed by the set's two digits; common misreads are allowed (0/O, 8/B, 5/S). "P-" promos
# exist in more than one game and never vote.
PREFIX_GAMES = (
    (re.compile(r"(?<![A-Z0-9])F[B8S5] ?[0-9]{2}(?![0-9])"), FW),
    (re.compile(r"(?<![A-Z0-9])(?:BT|8T|SD|5D|EX) ?[0-9]{2}(?![0-9])"), MASTERS),
    (re.compile(r"(?<![A-Z0-9])(?:OP|0P|ST|5T|EB|E8|PRB|PR8) ?[0-9]{2}(?![0-9])"), OP),
    (re.compile(r"(?<![0-9/])[0-9OIl]{1,3} ?/ ?[0-9OIl]{2,3}(?![0-9/])"), PK),
)
# The card's own words. Each names the games it can belong to; the vote is what they all agree on.
GAME_WORDS = (
    (("FUSIONWORLD",), {FW}),
    (("DRAGONBALL", "ドラゴンボール"), {FW, MASTERS}),
    (("ONEPIECE", "ワンピース"), {OP}),
    (("POKEMON", "POKÉMON", "NINTENDO", "GAMEFREAK", "CREATURES", "ポケモン"), {PK}),
    (("BANDAI",), {FW, MASTERS, OP, "NARUTO_BANDAI_LEGACY"}),
)


def prefix_games(text: str) -> dict[str, int]:
    """How many set-code prefixes of each game the read carries (partial numbers count)."""
    upper = str(text or "").upper()
    out: dict[str, int] = {}
    for pattern, game in PREFIX_GAMES:
        hits = len(pattern.findall(upper))
        if hits:
            out[game] = out.get(game, 0) + hits
    return out


def word_games(text: str) -> set[str] | None:
    """The games the card's own words allow (None when it says nothing about its game, or contradicts itself)."""
    squashed = re.sub(r"[\s\-·.]+", "", str(text or "").upper())
    allowed: set[str] | None = None
    for words, games in GAME_WORDS:
        if any(w in squashed for w in words):
            allowed = set(games) if allowed is None else allowed & games
    return allowed or None


def vote_game(per_game: Mapping[str, Sequence[Mapping[str, Any]]], number_games: Iterable[str],
              name_games: Iterable[str], text: str | None = None) -> dict[str, Any]:
    """The scanner's own game vote, from nothing but the photo's nearest pictures and the read text.

    In order: a clean number found in one game; (v2, with text) a set-code prefix of one game only; a clean name line
    found in one game; (v2) the card's own words when they leave one game; else the picture, among the games the
    words allow (all when they say nothing)."""
    numbers, names = sorted(set(number_games)), sorted(set(name_games))
    prefixes = prefix_games(text) if text is not None else {}
    allowed = word_games(text) if text is not None else None
    scores = game_scores(per_game)
    pool = {g: v for g, v in scores.items() if allowed is None or g in allowed} or scores
    ranked = sorted(pool, key=lambda g: -pool[g])
    picture = ranked[0] if ranked else None
    margin = (pool[ranked[0]] - pool[ranked[1]]) if len(ranked) > 1 else (1.0 if ranked else 0.0)
    if len(numbers) == 1:
        voted, by = numbers[0], "number"
    elif len(prefixes) == 1:
        voted, by = next(iter(prefixes)), "prefix"
    elif not numbers and len(names) == 1:
        voted, by = names[0], "name"
    elif allowed is not None and len(allowed & set(scores) or allowed) == 1:
        voted, by = next(iter(allowed & set(scores) or allowed)), "words"
    else:
        voted, by = picture, "picture" if allowed is None else "picture_within_words"
    top2 = [g for g in dict.fromkeys([voted, *ranked]) if g][:2]
    return {"voted": voted, "by": by, "picture_game": picture, "margin": round(margin, 4),
            "scores": {g: round(v, 4) for g, v in scores.items()}, "top2": top2,
            "number_games": numbers, "name_games": names, "prefix_games": prefixes,
            "word_games": sorted(allowed) if allowed is not None else None}


def uncertain(vote: Mapping[str, Any], threshold: float) -> bool:
    return str(vote.get("by") or "").startswith("picture") and (vote.get("voted") is None or float(vote.get("margin") or 0.0) < threshold)


def merged_nearest(per_game: Mapping[str, Sequence[Mapping[str, Any]]], games: Sequence[str], k: int) -> list[dict]:
    """The nearest of several games' indexes together, by similarity (the "search all games" fallback)."""
    pool = [dict(n) for g in games for n in per_game.get(g) or ()]
    return sorted(pool, key=lambda n: -float(n.get("sim") or 0.0))[:k]


def voted_rows(rows: Sequence[Mapping[str, Any]], threshold: float, mode: str) -> list[dict]:
    """Shadow rows whose candidates are what the voted game gives (rows without voted data are left out).

    Uncertain picture vote: abstain = no candidates (today's answer stands, else silent); top2 = the top two games
    together; top2_number = the same, but only a NUMBER agreement may confirm; prior = the seller's last confirmed
    game when it is one of the two (a tiebreak only: it never overrides a read number, prefix, name or words, which
    are never uncertain), else as top2_number."""
    out = []
    for r in rows:
        voted = (r.get("_vector") or {}).get("voted")
        if not voted:
            continue
        number_only = mode == "number_always"            # 12 Dec: a number must confirm on every scan
        if uncertain(voted["vote"], threshold):
            prior = voted["vote"].get("prior")
            if mode == "abstain":
                cands = []
            elif mode == "prior" and prior and prior in (voted["vote"].get("top2") or []):
                cands = voted.get("cands") if prior == voted["vote"].get("voted") else voted.get("cands_prior")
            else:
                cands, number_only = voted.get("cands_top2"), mode in ("top2_number", "prior", "number_always")
        else:
            cands = voted.get("cands")
        out.append({**r, "_vector": {**r["_vector"], "cands": list(cands or []), "number_only": number_only}})
    return out


def number_confirmed(chosen: Mapping[str, Any] | None) -> bool:
    return bool(chosen) and float(((chosen.get("agreement") or {}).get("number")) or 0.0) >= NUMBER_CONFIRMS


def apply_number_only(rows: Sequence[Mapping[str, Any]], per: dict[str, tuple[str, Any]]) -> dict[str, tuple[str, Any]]:
    """On a row searched with an uncertain game, an answer confirmed by its name alone is withdrawn (today's stands)."""
    out = dict(per)
    for r in rows:
        run = str(r["run"])
        verdict, chosen = out.get(run, ("SILENT", None))
        if (r.get("_vector") or {}).get("number_only") and chosen and not chosen.get("today") and not number_confirmed(chosen):
            out[run] = ("SILENT", None)
    return out


def session_prior(scans: Sequence[Mapping[str, Any]], window_s: float = PRIOR_WINDOW_S) -> dict[str, str]:
    """Per scan: the game of the same seller's latest scan they had CONFIRMED before this photo was kept, within the
    window. Only what the server knows at scan time; never this scan's own answer.
    scans: {run, owner, kept_at (epoch s), confirmed_at (epoch s or None), confirmed_game}."""
    by_owner: dict[str, list] = {}
    for s_ in scans:
        if s_.get("confirmed_at") is not None and s_.get("confirmed_game"):
            by_owner.setdefault(str(s_["owner"]), []).append(s_)
    out = {}
    for s_ in scans:
        at = s_.get("kept_at")
        if at is None:
            continue
        before = [o for o in by_owner.get(str(s_["owner"]), ()) if o["run"] != s_["run"]
                  and at - window_s <= o["confirmed_at"] < at]
        if before:
            out[str(s_["run"])] = max(before, key=lambda o: o["confirmed_at"])["confirmed_game"]
    return out


def voted_report(rows: Sequence[Mapping[str, Any]], recipes, right_card, today_outcome, card_of) -> dict[str, Any]:
    """Dev only: R7c with the voted game at the fixed point, per uncertainty threshold and mode; how often the vote is
    wrong and what R7c does on those scans (they must end silent or on today's answer, never wrong)."""
    dev = [r for r in rows if str(r.get("split") or "").startswith("dev") and r.get("_vector")]
    have = [r for r in dev if (r.get("_vector") or {}).get("voted")]
    if not have:
        return {"scans": len(dev), "note": "no voted-game data"}
    def wrong_vote(r):
        return r["_vector"]["voted"]["vote"].get("voted") != r.get("game")
    by_source: dict[str, dict[str, int]] = {}
    for r in have:
        v = r["_vector"]["voted"]["vote"]
        s = by_source.setdefault(v["by"], {"scans": 0, "wrong_game": 0})
        s["scans"] += 1
        s["wrong_game"] += int(wrong_vote(r))
    picture_wrong = sum(1 for r in have if r["_vector"]["voted"]["vote"].get("picture_game") != r.get("game"))
    priors = [r["_vector"]["voted"]["vote"].get("prior") for r in have]
    prior_facts = {"scans_with_prior": sum(1 for p in priors if p),
                   "prior_wrong_game": sum(1 for r, p in zip(have, priors) if p and p != r.get("game")),
                   "window_s": PRIOR_WINDOW_S}
    true_game = side_path(have, recipes, right_card, today_outcome, card_of)[1] or {}
    out: dict[str, Any] = {
        "scans": len(dev), "with_vote": len(have),
        "vote": {"wrong_game": sum(1 for r in have if wrong_vote(r)), "by_source": by_source,
                 "picture_alone_wrong_game": picture_wrong,
                 "wrong_vote_runs": [{"run": r["run"], "game": r.get("game"), "voted": r["_vector"]["voted"]["vote"]["voted"],
                                      "by": r["_vector"]["voted"]["vote"]["by"],
                                      "margin": r["_vector"]["voted"]["vote"]["margin"]} for r in have if wrong_vote(r)]},
        "R7c_true_game_reference": _tally(have, true_game, today_outcome, card_of),
        "session_prior": prior_facts,
        "variants": {}}
    for threshold in VOTE_MARGINS:
        for mode in VOTE_MODES:
            if threshold == 0.0 and mode != "abstain":
                continue                      # nothing is uncertain at 0: the same as abstain
            shadow = voted_rows(have, threshold, mode)
            facts, per = side_path(shadow, recipes, right_card, today_outcome, card_of)
            if per is None:
                out["variants"][f"t{threshold}_{mode}"] = {"refused": facts}
                continue
            per = apply_number_only(shadow, per)
            tally = _tally(shadow, per, today_outcome, card_of)
            # dev only: each wrong answer, and whether a number or only the name confirmed it
            tally["wrongs"] = [{"run": r["run"], "game": r.get("game"), "voted": r["_vector"]["voted"]["vote"].get("voted"),
                                "by": r["_vector"]["voted"]["vote"].get("by"),
                                "margin": r["_vector"]["voted"]["vote"].get("margin"),
                                "uncertain": uncertain(r["_vector"]["voted"]["vote"], threshold),
                                "chosen": {k: (per[str(r["run"])][1] or {}).get(k) for k in ("number", "name", "system")},
                                "confirmed_by": "number" if number_confirmed(per[str(r["run"])][1]) else "name"}
                               for r in shadow if per[str(r["run"])][0] == "WRONG"]
            on_wrong = Counter(per[str(r["run"])][0] if not (per[str(r["run"])][1] or {}).get("today") else "TODAY"
                               for r in shadow if wrong_vote(r))
            tally["on_wrong_vote_scans"] = dict(on_wrong)
            tally["uncertain_scans"] = sum(1 for r in shadow if uncertain(r["_vector"]["voted"]["vote"], threshold))
            tally["by_game"] = {g: _tally([r for r in shadow if r.get("game") == g], per, today_outcome, card_of)
                                for g in sorted({r.get("game") for r in shadow})}
            out["variants"][f"t{threshold}_{mode}"] = tally
    out["ms"] = {k: _quant([((r["_vector"]["voted"].get("ms") or {}).get(k)) for r in have
                            if (r["_vector"]["voted"].get("ms") or {}).get(k) is not None])
                 for k in ("all_games_calls_sequential", "live_estimate_one_embed_plus_searches", "candidates_and_agreement")}
    return out


def _tally(rows, per, today_outcome, card_of) -> dict[str, Any]:
    got = [per.get(str(r["run"]), ("SILENT", None))[0] for r in rows]
    return {"scans": len(rows), "right": got.count("RIGHT"), "wrong": got.count("WRONG"), "silent": got.count("SILENT"),
            "today_right": sum(1 for r in rows if card_of(today_outcome(r))),
            "new_wrong_vs_today": sum(1 for r, g in zip(rows, got) if g == "WRONG" and today_outcome(r) != "WRONG"),
            "lost_right_vs_today": sum(1 for r, g in zip(rows, got) if card_of(today_outcome(r)) and g != "RIGHT")}
