"""Recipe "scan references" (Plan 25 D2 addendum, owner via Fable, 8 Dec 2026). DEV SCANS ONLY, bench only.

The owner: "we should be using the actual scans we've taken as reference too." The gallery is clean stock pictures,
but the queries are phone photos (blur, glare, sleeves, angle). Here each confirmed dev scan's photo joins the gallery
as an extra reference for its card and printing, and every dev scan is ranked again with and without them.

Rules (Plan 25 D2 addendum):
- Eligible: tier-A truth only (the bench's own tier A: the seller's confirmation or a bench label, never auto-accepts,
  paid-only, CardSight-assisted or policy-excluded labels). A label with no printing (no provider ids) counts for the
  card only. References are rebuilt from the labels as they are at run time, so a superseded label's reference is gone.
- Two modes, reported side by side (Fable, 8 Dec):
  card  LEAVE-ONE-CARD-OUT: the scan's own photo and every other scan of the same physical card (the split's card
        key) leave the gallery: the "unseen card" number;
  scan  LEAVE-ONE-SCAN-OUT: only the scan being scored leaves, with any other scan of the same run or the same source
        photo (hash); the same printing's OTHER scans (earlier rescans) stay: the "gets better as sellers rescan"
        number.
  session  as scan, and the same card's other scans from the same account within SESSION_SECONDS also leave
        (9 Dec: near-identical rescans minutes apart may inflate the rescan number).
  day      as scan, and the same card's other scans from the same UTC day (any account) also leave (11 Dec: the
        session mode still gave 34/34; the same physical cards recur across sessions). Two copies of one printing
        cannot be told apart in the data, so "leave one physical card out" is the card mode above.
  In every mode, locked-test cards contribute no references.
- Gains are also split by cards seen before (another reference carries the same card number and name) and not.

Nothing here is used live. If it ever is: founder and test-account scans only, internal to matching, never shown.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Callable, Iterable, Mapping, Sequence

KS = (1, 5, 20)
SPACES = ("photo", "outline")   # outline: query and references cut to the card outline (11 Dec, Fable)


def _vec(data: Mapping[str, Any] | None, space: str = "photo"):
    """The scan's vector in this space; a scan whose outline was not found keeps its photo vector (as the cuts do)."""
    if not data:
        return None
    if space == "outline" and data.get("vec_outline") is not None:
        return data["vec_outline"]
    return data.get("vec")


def _base(data: Mapping[str, Any], space: str = "photo"):
    if space == "outline" and data.get("base_outline") is not None:
        return data["base_outline"]
    return data.get("base") or []
WORST = 10


def references(rows: Sequence[Mapping[str, Any]], card_key: Callable[[Mapping[str, Any]], str],
               space: str = "photo") -> list[dict[str, Any]]:
    """One reference per dev scan that kept its photo vector: its label, its card key and its vector."""
    refs = []
    for row in rows:
        data = row.get("_scanref")
        if _vec(data, space) is None or str(row.get("split") or "") == "test":   # locked test: never
            continue
        ids = sorted(str(i) for i in row.get("truth_ids") or [] if i)
        refs.append({"card_key": card_key(row), "run": str(row.get("run")), "sha": data.get("sha"),
                     "owner": data.get("owner"), "at": _seconds(data.get("kept_at")),
                     "number": row.get("truth_number"), "name": row.get("truth_name"),
                     "provider_id": ids[0] if ids else None, "provider_ids": ids,
                     "image_url": f"scan:{row.get('run')}", "scan_reference": True, "vec": _vec(data, space)})
    return refs


def _found(ranked: Sequence[Mapping[str, Any]], truth: Mapping[str, Any], same_number, names_match) -> tuple[bool, bool]:
    card = any(same_number(r.get("number"), truth["number"]) and names_match(r.get("name"), truth["name"]) is not False
               for r in ranked)
    printing = any(str(r.get("provider_id")) in truth["ids"] or set(r.get("provider_ids") or ()) & truth["ids"]
                   or str(r.get("image_url") or "") in truth["urls"] for r in ranked) if (truth["ids"] or truth["urls"]) else False
    return card, printing


def _sim(a, b) -> float:
    return float(a @ b)


MODES = ("card", "scan", "session", "day")
SESSION_SECONDS = 3600


def _seconds(value) -> float | None:
    from datetime import datetime  # noqa: PLC0415
    if value is None:
        return None
    if hasattr(value, "timestamp"):
        return value.timestamp()
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" ", "T", 1)).timestamp()
    except ValueError:
        return None


def _kept(refs: Sequence[Mapping[str, Any]], row: Mapping[str, Any], card_key, mode: str) -> list[Mapping[str, Any]]:
    """The references left in the gallery while `row` is scored."""
    if mode == "card":
        key = card_key(row)
        return [t for t in refs if t["card_key"] != key]
    data = row.get("_scanref") or {}
    run, sha = str(row.get("run")), data.get("sha")
    kept = [t for t in refs if t["run"] != run and not (sha and t.get("sha") == sha)]
    if mode == "day":
        key, at = card_key(row), _seconds(data.get("kept_at"))
        day = None if at is None else int(at // 86400)
        kept = [t for t in kept if not (t["card_key"] == key and day is not None and t.get("at") is not None
                                        and int(t["at"] // 86400) == day)]
    if mode == "session":
        key, owner, at = card_key(row), data.get("owner"), _seconds(data.get("kept_at"))
        kept = [t for t in kept if not (t["card_key"] == key and owner and t.get("owner") == owner
                                        and at is not None and t.get("at") is not None
                                        and abs(t["at"] - at) <= SESSION_SECONDS)]
    return kept


def score_rows(rows: Sequence[Mapping[str, Any]], card_key, same_number, names_match,
               mode: str = "card", space: str = "photo") -> list[dict[str, Any]]:
    """Per dev scan: top-1/5/20 card and printing, with and without the scan references kept in this mode."""
    assert mode in MODES and space in SPACES
    refs = references(rows, card_key, space)
    out = []
    for row in rows:
        data = row.get("_scanref")
        if _vec(data, space) is None:
            continue
        others = _kept(refs, row, card_key, mode)
        truth = {"number": row.get("truth_number"), "name": row.get("truth_name"),
                 "ids": {str(i) for i in row.get("truth_ids") or [] if i}, "urls": set(data.get("urls") or ())}
        base = sorted(_base(data, space), key=lambda pair: -pair[0])
        extra = [(_sim(_vec(data, space), t["vec"]), t) for t in others]
        merged = sorted(base + extra, key=lambda pair: -pair[0])
        result: dict[str, Any] = {"run": row.get("run"), "game": row.get("game") or "?",
                                  "parallel": row.get("card_kind") not in (None, "standard"),
                                  "seen_before": any(same_number(t["number"], truth["number"])
                                                     and names_match(t["name"], truth["name"]) is not False for t in others),
                                  "references": len(others),
                                  "outline_found": data.get("vec_outline") is not None}
        for label, ranking in (("without", base), ("with", merged)):
            for k in KS:
                card, printing = _found([r for _, r in ranking[:k]], truth, same_number, names_match)
                result[f"{label}_card_{k}"], result[f"{label}_printing_{k}"] = card, printing
        result["scan_refs_in_top20"] = sum(1 for _, r in merged[:20] if r.get("scan_reference"))
        result["stock_sim"] = data.get("stock_sim_outline" if space == "outline" else "stock_sim", data.get("stock_sim"))
        out.append(result)
    return out


def _table(scored: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    table: dict[str, Any] = {"scans": len(scored)}
    for level in ("card", "printing"):
        for k in KS:
            without = sum(1 for s in scored if s[f"without_{level}_{k}"])
            with_refs = sum(1 for s in scored if s[f"with_{level}_{k}"])
            table[f"{level}_top{k}"] = {"without": without, "with": with_refs,
                                        "gained": sum(1 for s in scored if s[f"with_{level}_{k}"] and not s[f"without_{level}_{k}"]),
                                        "lost": sum(1 for s in scored if s[f"without_{level}_{k}"] and not s[f"with_{level}_{k}"])}
    return table


def r2_effect(rows: Sequence[Mapping[str, Any]], card_key, point: Sequence | None, decide, agreement,
              right, mode: str = "card") -> dict[str, Any] | None:
    """R2 at the dev-fitted point, its top-20 candidates with and without the other cards' scan references merged in
    by picture similarity: right / wrong / silent on dev."""
    if not point:
        return None
    refs = references(rows, card_key)
    counts = {"without": defaultdict(int), "with": defaultdict(int)}
    for row in rows:
        data = row.get("_scanref")
        if not data or data.get("vec") is None or not row.get("r2"):
            continue
        cands = list(row["r2"].get("cands") or [])
        extra = [{"number": t["number"], "name": t["name"], "provider_id": t["provider_id"], "image_url": t["image_url"],
                  "sim": round(_sim(data["vec"], t["vec"]), 4), "agreement": agreement(data.get("text") or "", t)}
                 for t in _kept(refs, row, card_key, mode)]
        merged = sorted(cands + extra, key=lambda c: -float(c.get("sim") or 0.0))[:20]
        for label, shortlist in (("without", cands), ("with", merged)):
            chosen = decide(shortlist, *point)
            counts[label]["silent" if chosen is None else "right" if right(row, chosen) else "wrong"] += 1
    return {"point": list(point), "mode": mode, **{k: dict(v) for k, v in counts.items()}}


def worst_stock(scored: Sequence[Mapping[str, Any]], rows: Sequence[Mapping[str, Any]], card_key,
                limit: int = WORST) -> list[dict[str, Any]]:
    """Which stock pictures match their own card's scans worst (mean similarity of the card's dev scans to its stock
    picture): candidates for a better or additional stock picture, parallels especially. No catalogue ids."""
    by_run = {str(r.get("run")): r for r in rows}
    groups: dict[str, list] = defaultdict(list)
    for s in scored:
        if s.get("stock_sim") is not None:
            groups[card_key(by_run[str(s["run"])])].append(s)
    table = []
    for group in groups.values():
        row = by_run[str(group[0]["run"])]
        sims = [g["stock_sim"] for g in group]
        table.append({"number": row.get("truth_number"), "name": row.get("truth_name"), "game": row.get("game"),
                      "parallel": group[0]["parallel"], "scans": len(group),
                      "mean_sim": round(sum(sims) / len(sims), 4), "min_sim": round(min(sims), 4)})
    return sorted(table, key=lambda t: t["mean_sim"])[:limit]


def _mode_report(rows, card_key, same_number, names_match, mode: str, r2, space: str = "photo") -> dict[str, Any]:
    scored = score_rows(rows, card_key, same_number, names_match, mode, space)
    games = sorted({s["game"] for s in scored})

    def group(pick: Callable[[Mapping[str, Any]], bool]) -> dict[str, Any]:
        return _table([s for s in scored if pick(s)])
    return {"scans": len(scored), "all": _table(scored),
            "by_game": {g: group(lambda s, g=g: s["game"] == g) for g in games},
            "parallels": group(lambda s: s["parallel"]),
            "seen_before": group(lambda s: s["seen_before"]),
            "not_seen_before": group(lambda s: not s["seen_before"]),
            "scan_refs_in_top20_p50": sorted(s["scan_refs_in_top20"] for s in scored)[len(scored) // 2] if scored else None,
            "outline_found": sum(1 for s in scored if s.get("outline_found")),
            "r2": r2(mode) if r2 else None, "_scored": scored}


def report(rows: Sequence[Mapping[str, Any]], card_key, same_number, names_match,
           r2: Callable[[str], Mapping[str, Any] | None] | None = None, space: str = "photo") -> dict[str, Any]:
    """The recipe's dev report, both modes side by side. Test rows never contribute (references() refuses them).
    `r2(mode)` gives R2's with/without counts in that mode."""
    by_mode = {m: _mode_report(rows, card_key, same_number, names_match, m, r2, space) for m in MODES}
    side = {f"{level}_top{k}": {m: by_mode[m]["all"][f"{level}_top{k}"] for m in MODES}
            for level in ("card", "printing") for k in KS}
    scored = by_mode["card"].pop("_scored")
    for mode in MODES[1:]:
        by_mode[mode].pop("_scored")
    return {"space": space, "scans": by_mode["card"]["scans"], "references": len(references(rows, card_key, space)),
            "test_cards_contribute": False,
            "side_by_side": side,
            "leave_one_card_out": by_mode["card"], "leave_one_scan_out": by_mode["scan"],
            "leave_one_session_out": by_mode["session"],
            "leave_one_day_out": by_mode["day"],
            "worst_stock_pictures": worst_stock(scored, rows, card_key),
            "note": "dev only. card = leave-one-card-out (unseen cards); scan = leave-one-scan-out (only the scan, its "
                    "run and same source photo out; earlier rescans of the same printing stay: the rescan effect). A "
                    "label with no printing counts for the card only; references rebuilt from current labels each run"}
