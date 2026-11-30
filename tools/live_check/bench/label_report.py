"""Label counts by folder, by what is shown and by tag, and the owner's confirm list.

    python label_report.py [--max 50]
Prints the counts as Markdown tables and writes <bench>/labels/owner_confirm_list.md
(private folder): the needs_owner spans, one row per span, grouped so that one answer
settles a whole showing. At most --max rows, largest and clearest first.
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import FOLDERS, SHOWN, TAGS, bench_root, latest_labels, private_dir, read_jsonl, read_spans  # noqa: E402


def fmt(ms: int) -> str:
    s = ms // 1000
    return f"{s // 60}:{s % 60:02d}"


def load(root: Path):
    rows = []
    for folder in FOLDERS:
        span_path = root / "spans" / f"{folder}.csv"
        if not span_path.exists():
            continue
        labels = latest_labels(read_jsonl(root / "labels" / f"{folder}.jsonl"))
        for n, sp in enumerate(read_spans(span_path)):
            rows.append((n, sp, labels.get(sp["span_id"])))
    return rows


def tables(rows) -> str:
    out = []
    by_folder: dict[str, Counter] = {}
    for _, sp, lab in rows:
        c = by_folder.setdefault(sp["folder"], Counter())
        c["spans"] += 1
        if lab is None:
            c["unlabelled"] += 1
            continue
        c[lab["shown"]] += 1
        c["ref_key"] += bool(lab.get("ref_key"))
        c["not_in_drop_rate"] += bool(lab.get("not_in_drop_rate"))
        c["needs_owner"] += bool(lab.get("needs_owner"))
        c["conf_" + lab["confidence"]] += 1
        c[sp["split"]] += 1
    cols = ["spans", *SHOWN, "ref_key", "not_in_drop_rate", "needs_owner", "conf_high", "conf_medium",
            "conf_low", "tuning", "heldout", "unlabelled"]
    total = Counter()
    out.append("| folder | " + " | ".join(cols) + " |")
    out.append("|---" * (len(cols) + 1) + "|")
    for folder, c in by_folder.items():
        total.update(c)
        out.append(f"| {folder} | " + " | ".join(str(c.get(k, 0)) for k in cols) + " |")
    out.append("| **total** | " + " | ".join(str(total.get(k, 0)) for k in cols) + " |")
    tag_cols = list(TAGS)
    out += ["", "| folder | " + " | ".join(tag_cols) + " |", "|---" * (len(tag_cols) + 1) + "|"]
    tag_total = Counter()
    for folder in by_folder:
        c = Counter(t for _, sp, lab in rows if sp["folder"] == folder and lab for t in lab.get("tags") or [])
        tag_total.update(c)
        out.append(f"| {folder} | " + " | ".join(str(c.get(t, 0)) for t in tag_cols) + " |")
    out.append("| **total** | " + " | ".join(str(tag_total.get(t, 0)) for t in tag_cols) + " |")
    return "\n".join(out)


def confirm_list(rows, limit: int) -> list[dict]:
    items = []
    for n, sp, lab in rows:
        if not lab or not lab.get("needs_owner"):
            continue
        large = "small" not in (lab.get("tags") or []) and "partial" not in (lab.get("tags") or [])
        items.append({"n": n, "span": sp, "label": lab,
                      "rank": (not lab.get("same_as_previous"), large, sp["end_ms"] - sp["start_ms"])})
    items.sort(key=lambda i: i["rank"], reverse=True)
    picked = items[:limit]
    picked.sort(key=lambda i: (FOLDERS.index(i["span"]["folder"]), i["n"]))
    return picked


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bench", type=Path)
    ap.add_argument("--max", type=int, default=50)
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    root = (args.bench or bench_root()).resolve()
    rows = load(root)
    text = tables(rows)
    print(text)
    picked = confirm_list(rows, args.max)
    lines = ["# Spans for the owner to confirm", "",
             "Open the labelling page (`label_server.py`, then http://localhost:8766/), choose the folder, set "
             "\"Needs the owner\", and answer each question. Saving replaces the first-pass label; the old one "
             "stays on record.", "",
             "| # | folder | span | time | question | first-pass note |", "|---|---|---|---|---|---|"]
    for k, i in enumerate(picked, 1):
        sp, lab = i["span"], i["label"]
        lines.append(f"| {k} | {sp['folder']} | #{i['n']} ({sp['span_id'].split(':')[1]}) | "
                     f"{fmt(sp['start_ms'])}–{fmt(sp['end_ms'])} | {lab['owner_question']} | "
                     f"{(lab.get('note') or '').replace('|', '/')[:160]} |")
    target = private_dir("labels", root=root) / "owner_confirm_list.md"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nOwner confirm list: {len(picked)} span(s) -> {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
