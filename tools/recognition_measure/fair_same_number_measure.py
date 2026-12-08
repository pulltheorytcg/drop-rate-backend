"""Fair same-number order, measured on every stored scan with a confirmed answer (8 Dec 2026, read-only).

Export (read-only SQL, Supabase; run ids are hashed in the export):

with fb as (select distinct on (f.run_id) f.run_id, f.selected_catalogue_id, f.outcome from tcg.recognition_feedback f
            where f.selected_catalogue_id is not null order by f.run_id, f.created_at desc)
select left(md5(r.id::text),10) run, r.created_at::date d, r.system_code g, fb.outcome, fb.selected_catalogue_id::text truth,
 cp.card_number t_no, cp.language t_lang, cp.name t_name, (fb.selected_catalogue_id in (select catalogue_id from tcg.recognition_candidates
   where run_id=r.id and catalogue_id is not null)) truth_listed, (select jsonb_agg(...each candidate: rank, source_kind, catalogue_id,
   hard_rejected, provider_language, number, language, name and the name/set/rarity/card_type/visual/art/finish signals...) order by rank)
 from tcg.recognition_candidates c where c.run_id=r.id) cands
from tcg.recognition_runs r join fb on fb.run_id=r.id left join tcg.catalogue_products cp on cp.id=fb.selected_catalogue_id;

Usage: python tools/recognition_measure/fair_same_number_measure.py export.json [suspect_runs.txt]

Data rule (8 Dec 2026, Fable): confirmations made on 8 Dec 13:03-13:15 UTC under the rank bug, and the five
printing-unknown ones, are suspect: excluded either way until the seller says which printing he holds. The
optional second file lists their export run keys (whitespace separated).
"""
import json, re, sys
from collections import Counter
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2] / "backend"))
from app.recognition_engine import fair_same_number_order
from app.recognition_games import collector_key
from app.language import clean_language
raw = open(sys.argv[1], encoding="utf-8").read()
text = json.loads(raw)["result"]
runs = json.loads(re.search(r"(\[\{.*\}\])", text, re.S).group(1))
suspect = set(open(sys.argv[2], encoding="utf-8").read().split()) if len(sys.argv) > 2 else set()
excluded = [run for run in runs if run["run"] in suspect]
runs = [run for run in runs if run["run"] not in suspect]
print("suspect confirmations excluded", len(excluded))

def rows(run):
    out = []
    for c in run["cands"] or []:
        out.append({"candidate_key": f"r{c['r']}", "rank": c["r"], "source_kind": c["k"], "catalogue_id": c["cat"],
                    "hard_rejected": c["hr"], "provider_language": c["pl"], "signals": c["s"] or {},
                    "candidate_snapshot": {"card_number": c["no"], "language": c["lang"], "name": c["nm"]}})
    return out

def first(rs):
    return next((r for r in rs if not r["hard_rejected"]), None)

def verdict(row, run):
    if row is None:
        return "NONE"
    if row["catalogue_id"]:
        return "RIGHT" if row["catalogue_id"] == run["truth"] else "WRONG"
    same = (collector_key(row["candidate_snapshot"]["card_number"]) == collector_key(run["t_no"])
            and clean_language(row["candidate_snapshot"]["language"] or row["provider_language"]) == clean_language(run["t_lang"]))
    return "LIBRARY_SAME_NUMBER" if same else "WRONG"

before, after, changed = Counter(), Counter(), []
for run in runs:
    rs = rows(run)
    b, a = first(rs), first(fair_same_number_order(rs))
    vb, va = verdict(b, run), verdict(a, run)
    before[vb] += 1; after[va] += 1
    if b is not a:
        changed.append({"run": run["run"], "day": run["d"], "game": run["g"], "outcome": run["outcome"], "truth": f"{run['t_no']} {run['t_lang']} {run['t_name']}",
                        "truth_listed": run["truth_listed"],
                        "before": f"{b['source_kind']} rank {b['rank']} {b['candidate_snapshot']['card_number']} {b['candidate_snapshot']['name']} -> {vb}",
                        "after": f"{a['source_kind']} rank {a['rank']} {a['candidate_snapshot']['card_number']} {a['candidate_snapshot']['name']} -> {va}"})
print("scans", len(runs))
print("before", dict(before)); print("after", dict(after))
print("first card changed on", len(changed))
print("changes:", Counter((c["before"].split(" -> ")[1], c["after"].split(" -> ")[1]) for c in changed))
json.dump(changed, sys.stdout, ensure_ascii=False, indent=1)
