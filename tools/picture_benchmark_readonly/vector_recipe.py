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

from typing import Any, Callable, Mapping, Sequence

KS = (60, 200)
DECIDE_KS = (5, 10, 20, 60, 200)
RAISE_MODES = ("card", "session")
# Per-game confirming check (the lead, 11 Dec, after 561b498): Pokémon and Masters print a clear collector number, so
# the number must agree; One Piece and Fusion World may confirm by name alone, at a stricter name floor.
NUMBER_GAMES = {"POKEMON_TCG", "DRAGON_BALL_SUPER_MASTERS"}
NUMBER_MINS = (0.6, 0.8, 1.0)
NAME_FLOORS = (0.8, 0.9, 1.0)


def candidates(nearest: Sequence[Mapping[str, Any]], url_rows: Mapping[str, Mapping[str, Any]],
               text_cands: Sequence[Mapping[str, Any]], text_sim: Callable[[str], float | None],
               agreement: Callable[[Mapping[str, Any]], Mapping[str, Any]]) -> list[dict[str, Any]]:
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
    for c in out:
        a = agreement(c)
        c["agreement"] = {k: float(a.get(k) or 0.0) for k in ("score", "number", "name", "set")}
        c["why"] = dict(a.get("why") or {})
    return sorted(out, key=lambda c: -c["sim"])


def _compact(row: Mapping[str, Any], sim: float, rank: int | None, source: str) -> dict[str, Any]:
    return {"number": row.get("number") or row.get("card_number"), "name": row.get("name"),
            "provider_id": row.get("provider_id"), "image_url": row.get("image_url"), "set_id": row.get("set_id"),
            "system": row.get("system_code"),
            "sim": round(sim, 4), "vrank": rank, "source": source}


def shortlist(cands: Sequence[Mapping[str, Any]], k: int) -> list[Mapping[str, Any]]:
    """The reader's top k plus every text candidate, still best similarity first."""
    return [c for c in cands if c["source"] == "text" or (c["vrank"] is not None and c["vrank"] < k)]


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
        row["_vlists"] = {f"vector_k{k}": shortlist(data["cands"], k) for k in KS}


def variants() -> list[str]:
    return [f"R7_k{k}{suffix}" for k in KS for suffix in ("", "_pergame")]


def _list_name(variant: str) -> str:
    return variant.replace("R7_k", "vector_k").replace("_pergame", "")


def per_game_ok(chosen: Mapping[str, Any], game: str | None, number_min: float, name_floor: float) -> bool:
    """Pokémon and Masters: the number must agree. One Piece and Fusion World: the number, or the name at name_floor."""
    a = chosen.get("agreement") or {}
    number, name = float(a.get("number") or 0.0), float(a.get("name") or 0.0)
    if (chosen.get("system") or game) in NUMBER_GAMES:
        return number >= number_min
    return number >= number_min or name >= name_floor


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

        def decide(row, k, floor, margin, number_min=None, name_floor=None, lists=lists, base_memo=base_memo):
            slot = (str(row["run"]), k, floor, margin)
            if slot not in base_memo:
                base_memo[slot] = recipes.r2_decide(row["_vlists"][lists], k, floor, margin)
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
        in_list = {str(r["run"]) for r in dev if any(right_card(r, c) for c in r["_vlists"][lists])}

        def split(group, per):
            return {"scans": len(group), "right": sum(1 for r in group if per[str(r["run"])][0] == "RIGHT"),
                    "wrong": sum(1 for r in group if per[str(r["run"])][0] == "WRONG"),
                    "silent": sum(1 for r in group if per[str(r["run"])][0] == "SILENT"),
                    "card_in_shortlist": sum(1 for r in group if str(r["run"]) in in_list),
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
        "agreement_over_shortlist": _quant([(r.get("_vector") or {}).get("agree_ms") for r in dev]),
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
