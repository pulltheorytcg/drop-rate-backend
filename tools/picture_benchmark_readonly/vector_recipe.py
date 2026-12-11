"""Recipe "vector shortlist" (Plan 25, 11 Dec 2026; the lead after the 6bb5860 run). DEV ONLY.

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
        c["agreement"] = {"score": float(agreement(c)["score"])}
    return sorted(out, key=lambda c: -c["sim"])


def _compact(row: Mapping[str, Any], sim: float, rank: int | None, source: str) -> dict[str, Any]:
    return {"number": row.get("number") or row.get("card_number"), "name": row.get("name"),
            "provider_id": row.get("provider_id"), "image_url": row.get("image_url"), "set_id": row.get("set_id"),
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
    refs = {mode: scan_refs.references(rows, card_key_row) for mode in RAISE_MODES}
    for row in rows:
        data = row.get("_vector")
        if not data:
            continue
        lists = {}
        for k in KS:
            base = shortlist(data["cands"], k)
            lists[f"vector_k{k}"] = base
            vec = (row.get("_scanref") or {}).get("vec")
            for mode in RAISE_MODES:
                if vec is None:
                    lists[f"vector_k{k}_raise_{mode}"] = base
                    continue
                kept = scan_refs._kept(refs[mode], row, card_key_row, mode)
                lists[f"vector_k{k}_raise_{mode}"] = raised(base, vec, kept, recipes.card_key, scan_refs._sim)
        row["_vlists"] = lists


def variants() -> list[str]:
    return [f"vector_k{k}{suffix}" for k in KS for suffix in ("", "_raise_card", "_raise_session")]


def _quant(values: Sequence[float]) -> dict[str, Any]:
    ordered = sorted(v for v in values if v is not None)
    if not ordered:
        return {"n": 0}
    return {"n": len(ordered), "p50": round(ordered[len(ordered) // 2], 1),
            "p95": round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 1)}


def report(rows: Sequence[Mapping[str, Any]], recipes, right_card, today_outcome: Callable[[Mapping[str, Any]], str],
           card_of: Callable[[str], bool], blurred, scan_refs, card_key_row) -> dict[str, Any]:
    """Dev only: each variant cross-validated alone and today-first, by game and blur, with worse_than_today."""
    dev = [r for r in rows if str(r.get("split") or "").startswith("dev") and r.get("_vector")]
    if not dev:
        return {"scans": 0, "note": "no vector data (reader not configured or every call refused)"}
    variant_lists(dev, scan_refs, card_key_row, recipes)
    grid = [(k, f, m) for k in DECIDE_KS for f in recipes.FLOORS for m in recipes.MARGINS]

    def fold_of(row):
        return str(row.get("split"))

    def today_right(row):
        return card_of(today_outcome(row))

    def today_wrong(row):
        return today_outcome(row) == "WRONG"

    def today_answers(row):
        return today_outcome(row) != "SILENT"

    out: dict[str, Any] = {"scans": len(dev), "today": {
        "answered": sum(1 for r in dev if today_answers(r)), "right": sum(1 for r in dev if today_right(r)),
        "wrong": sum(1 for r in dev if today_wrong(r))}, "variants": {}}
    for name in variants():
        def decide(row, k, floor, margin, name=name):
            return recipes.r2_decide(row["_vlists"][name], k, floor, margin)

        def decide_first(row, *point, name=name):
            if today_answers(row):
                return {"today": True}
            return decide(row, *point)

        def right_first(row, chosen):
            return today_right(row) if chosen.get("today") else right_card(row, chosen)
        alone = recipes.cross_validate(dev, decide, grid, right_card, fold_of)
        first = recipes.cross_validate(dev, decide_first, grid, right_first, fold_of)
        # Per-scan held-out outcome under today-first, for the splits and worse_than_today.
        per: dict[str, str] = {}
        for fold in first["folds"]:
            point = fold["point"]
            for row in (r for r in dev if fold_of(r) == fold["fold"]):
                chosen = decide_first(row, *point) if point is not None else ({"today": True} if today_answers(row) else None)
                per[str(row["run"])] = "SILENT" if chosen is None else ("RIGHT" if right_first(row, chosen) else "WRONG")

        def split(group):
            return {"scans": len(group), "answered": sum(1 for r in group if per[str(r["run"])] != "SILENT"),
                    "right": sum(1 for r in group if per[str(r["run"])] == "RIGHT"),
                    "wrong": sum(1 for r in group if per[str(r["run"])] == "WRONG"),
                    "today_right": sum(1 for r in group if today_right(r))}
        games = sorted({r.get("game") or "?" for r in dev})
        out["variants"][name] = {
            "alone": {k: alone[k] for k in ("total_held_out", "range_per_fold", "same_point_in_every_fold")}
            | {"points": [f["point"] for f in alone["folds"]]},
            "today_first": {k: first[k] for k in ("total_held_out", "range_per_fold", "same_point_in_every_fold")}
            | {"points": [f["point"] for f in first["folds"]]},
            "by_game": {g: split([r for r in dev if (r.get("game") or "?") == g]) for g in games},
            "blurred": split([r for r in dev if blurred(r)]), "sharp": split([r for r in dev if blurred(r) is False]),
            "worse_than_today": {"new_wrong": sum(1 for r in dev if per[str(r["run"])] == "WRONG" and not today_wrong(r)),
                                 "lost_right": sum(1 for r in dev if today_right(r) and per[str(r["run"])] != "RIGHT")},
            "raised_in_top20_p50": _p50([sum(1 for c in r["_vlists"][name][:20] if c.get("raised")) for r in dev]),
        }
    out["added_ms"] = {"reader_round_trip": _quant([(r.get("_vector") or {}).get("ms") for r in dev]),
                       "note": "the reader's nearest call; agreement scoring and raising are under 1 ms. Live, the "
                               "call would run beside today's read, not after it."}
    out["note"] = ("dev only, cross-validated over the dev folds (fit on the others, scored on each). today_first: "
                   "today's answer stands when it answers; the variant only fills silences. Test side never scored.")
    for r in dev:
        r.pop("_vlists", None)
    return out


def _p50(values: Sequence[int]) -> int | None:
    ordered = sorted(values)
    return ordered[len(ordered) // 2] if ordered else None


__all__ = ["candidates", "shortlist", "raised", "variant_lists", "variants", "report", "KS", "DECIDE_KS"]
