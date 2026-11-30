"""Append labels from a JSON-lines file, with the same checks as the labelling page.

Used for the first pass (labels written after looking at the frames) and for any batch
correction. Each input line needs at least span_id, shown, confidence; the card
details are filled in from the local export when ref_key is given.

    python add_labels.py <labels-in.jsonl> [--by claude-opus-5-5] [--dry-run]

Nothing is written unless every line passes.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import all_folders, bench_root, private_dir, read_spans  # noqa: E402
from labels import LabelError, append, validate  # noqa: E402


def load_export(root: Path) -> dict[str, dict]:
    path = root / "reference_cards_export.csv"
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:  # some provider names are stored HTML-escaped
        r["name"], r["set"] = html.unescape(r["name"]), html.unescape(r["set"])
    return {r["ref_key"]: r for r in rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("input", type=Path)
    ap.add_argument("--bench", type=Path)
    ap.add_argument("--by", default="claude-opus-5-5")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    root = (args.bench or bench_root()).resolve()
    cards = load_export(root)
    spans = {}
    for f in all_folders(root):
        p = root / "spans" / f"{f}.csv"
        if p.exists():
            spans.update({s["span_id"]: s for s in read_spans(p)})
    by_folder: dict[str, list[dict]] = {}
    errors = []
    for n, line in enumerate(args.input.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            span = spans.get(raw.get("span_id"))
            if span is None:
                raise LabelError(f"unknown span {raw.get('span_id')}")
            raw.setdefault("labelled_by", args.by)
            if raw.get("ref_key") and not raw.get("card"):
                c = cards.get(raw["ref_key"])
                if c:
                    raw["card"] = {k: c[k] for k in ("name", "set", "number", "language", "system_code")}
            label = validate(raw, span, set(cards))
            by_folder.setdefault(span["folder"], []).append(label)
        except (LabelError, json.JSONDecodeError) as exc:
            errors.append(f"line {n}: {exc}")
    if errors:
        print("\n".join(errors), file=sys.stderr)
        print(f"{len(errors)} line(s) failed; nothing written", file=sys.stderr)
        return 1
    labels_dir = private_dir("labels", root=root)
    for folder, labels in by_folder.items():
        if not args.dry_run:
            append(labels_dir / f"{folder}.jsonl", labels)
        print(f"{folder}: {len(labels)} label(s) {'checked' if args.dry_run else 'appended'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
