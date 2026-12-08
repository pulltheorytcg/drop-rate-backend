"""Fair same-number order, measured on every stored scan with a confirmed card (8 Dec 2026, read-only).

Export (read-only SQL, Supabase; run ids are hashed in the export). For each scan with a confirmed card:
the latest feedback (time, outcome, assist_provider), the confirmed product (number, language, name, set,
variant, created after the scan?), and every stored candidate in rank order with: rank, source_kind,
catalogue_id, hard_rejected, provider, provider_id, provider_language, number, language, name, set_name,
variant, the catalogue row's mapped provider print (signals.provider.provider/provider_id,
signals.provider_print.match) and the name/set/rarity/card_type/visual/art/finish signals.

Truth rule (Fable, 8 Dec 2026): excluded either way are confirmations made on 8 Dec 13:03-13:15 UTC (the
free-first rank bug showed the second card), every confirmation of the five printing-unknown cards on any day
(BT18-043, BT18-004, OP10-046, OP10-111, 046/080: the same physical cards, printing not yet known) and every
CardSight-assisted label.

Scored at two levels, for the first usable card before and after:
- card: the same number, language and name as the confirmed product (any row);
- printing: a catalogue row is the confirmed product; a library row is "printing unknown" unless the
  confirmed product carries its set and finish.

Usage: python tools/recognition_measure/fair_same_number_measure.py export.json
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from app.language import clean_language  # noqa: E402
from app.recognition_engine import fair_same_number_order  # noqa: E402
from app.recognition_games import collector_key  # noqa: E402

PRINTING_UNKNOWN = {"BT18-043", "BT18-004", "OP10-046", "OP10-111", "046/080"}


def excluded_why(run: dict) -> str | None:
    at = str(run.get("fb_at") or "")
    if run.get("assist_provider"):
        return "CARDSIGHT_ASSISTED"
    if at.startswith("2026-12-08") and "13:03" <= at[11:16] < "13:15":
        return "RANK_BUG_WINDOW"
    if str(run.get("t_no") or "").upper() in PRINTING_UNKNOWN or str(run.get("t_no") or "").upper() == "046/80":
        return "PRINTING_UNKNOWN"
    return None


def key(text: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").replace("&amp;", "&").casefold())


def rows(run: dict) -> list[dict]:
    out = []
    for c in run["cands"] or []:
        signals = dict(c.get("s") or {})
        signals["provider"] = {"provider": c.get("mpv"), "provider_id": c.get("mpid")}
        signals["provider_print"] = {"match": c.get("pp") or 0}
        out.append({"candidate_key": f"r{c['r']}", "rank": c["r"], "source_kind": c["k"], "catalogue_id": c["cat"],
                    "hard_rejected": c["hr"], "provider": c.get("pv"), "provider_id": c.get("pid"),
                    "provider_language": c.get("pl"), "signals": signals,
                    "candidate_snapshot": {"card_number": c.get("no"), "language": c.get("lang"), "name": c.get("nm"),
                                           "set_name": c.get("set"), "variant": c.get("var")}})
    return out


def first(candidates: list[dict]) -> dict | None:
    return next((r for r in candidates if not r["hard_rejected"]), None)


def card_right(row: dict | None, run: dict) -> bool:
    if row is None:
        return False
    snap = row["candidate_snapshot"]
    if collector_key(snap["card_number"]) != collector_key(run["t_no"]):
        return False
    mine, theirs = clean_language(snap["language"] or row.get("provider_language")), clean_language(run["t_lang"])
    if mine and theirs and mine != theirs:
        return False
    a, b = key(snap["name"]), key(run["t_name"])
    return bool(a and b and (a in b or b in a))


def printing(row: dict | None, run: dict) -> str:
    if not card_right(row, run):
        return "WRONG_CARD"
    if row["catalogue_id"]:
        return "RIGHT" if row["catalogue_id"] == run["truth"] else "WRONG_PRINTING"
    snap = row["candidate_snapshot"]
    if key(snap["set_name"]) and key(run.get("t_set")):
        finishes = [f for f in (key(snap["variant"]), key(run.get("t_var"))) if f and f != "unknown"]
        same = key(snap["set_name"]) == key(run["t_set"]) and (len(finishes) < 2 or finishes[0] == finishes[1])
        return "RIGHT" if same else "WRONG_PRINTING"
    return "PRINTING_UNKNOWN"


def describe(row: dict | None) -> str:
    if row is None:
        return "nothing"
    snap = row["candidate_snapshot"]
    where = f"{row['provider']}:{row['provider_id']}" if row["source_kind"] == "PROVIDER" else (snap["set_name"] or "?")
    return f"{row['source_kind']} r{row['rank']} {snap['card_number']} {snap['name']} [{where} / {snap['variant'] or '-'}]"


def measure(runs: list[dict], same_printing_only: bool) -> dict:
    card_b, card_a, print_b, print_a, changes = Counter(), Counter(), Counter(), Counter(), []
    for run in runs:
        rs = rows(run)
        b, a = first(rs), first(fair_same_number_order(rs, same_printing_only=same_printing_only))
        cb, ca = card_right(b, run), card_right(a, run)
        pb, pa = printing(b, run), printing(a, run)
        card_b[cb] += 1; card_a[ca] += 1; print_b[pb] += 1; print_a[pa] += 1
        if (b or {}).get("candidate_key") != (a or {}).get("candidate_key"):
            changes.append({"run": run["run"], "day": run["d"], "outcome": run["outcome"],
                            "confirmed": f"{run['t_no']} {run['t_name']} [{run.get('t_set') or '?'} / {run.get('t_var') or '-'}]"
                                         + (" (made from the library after the scan)" if run.get("t_made_after") else ""),
                            "before": describe(b), "after": describe(a),
                            "card": f"{cb} -> {ca}", "printing": f"{pb} -> {pa}"})
    return {"card_right": {"before": card_b[True], "after": card_a[True]},
            "printing": {"before": dict(print_b), "after": dict(print_a)},
            "changed": len(changes),
            "changes_by_printing": dict(Counter(c["printing"] for c in changes)),
            "changes_by_card": dict(Counter(c["card"] for c in changes)), "changes": changes}


def main(path: str) -> dict:
    raw = Path(path).read_text(encoding="utf-8")
    text = json.loads(raw)["result"] if raw.lstrip().startswith("{") else raw
    runs = json.loads(re.search(r"(\[\{.*\}\])", text, re.S).group(1))
    why = Counter(excluded_why(run) for run in runs)
    kept = [run for run in runs if excluded_why(run) is None]
    return {"scans": len(runs), "excluded": {k: v for k, v in why.items() if k}, "measured": len(kept),
            "all_rows": measure(kept, False), "same_printing_only": measure(kept, True)}


if __name__ == "__main__":
    json.dump(main(sys.argv[1]), sys.stdout, ensure_ascii=False, indent=1)
