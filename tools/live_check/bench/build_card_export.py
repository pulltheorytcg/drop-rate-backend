"""Assemble the local card list used by the labelling page's search box.

The list comes from ONE read-only export of tcg.reference_cards and tcg.reference_sets
(Pokemon and One Piece) taken through the Supabase SQL tool, in batches, each with
`set local statement_timeout = '15s'` and `default_transaction_read_only = on`.
No live database calls are made while labelling. The batch queries are below so the
export can be repeated exactly; each batch's text result is saved to a file and this
script reads those files.

Cards batch (repeat per provider/system/language; English Pokemon in two 12,000-row pages):

    set local statement_timeout = '15s'; set local default_transaction_read_only = on;
    select 'BATCH_x' b, count(*) n,
           string_agg(concat_ws(chr(9), provider, system_code, language, provider_id,
                                set_id, card_number, name), chr(10) order by provider_id) rows
    from (select provider, system_code, language, provider_id, set_id, card_number, name
          from tcg.reference_cards where <filter> order by provider_id limit 12000 offset 0) t

Sets batch:

    select 'BATCH_SETS' b, count(*) n,
           string_agg(concat_ws(chr(9), provider, system_code, language, set_id, name,
                                coalesce(release_date::text,'')), chr(10)) rows
    from tcg.reference_sets where system_code in ('POKEMON_TCG','ONE_PIECE_CARD_GAME')

ref_key is computed here exactly as the backend does it
(backend/app/catalogue_display_prices.reference_key, plan 21 section 2.4):
    'r:' + md5(provider \\x1f system_code \\x1f language \\x1f provider_id)

Usage:
    python build_card_export.py <saved batch file> [<saved batch file> ...]
Writes <bench>/reference_cards_export.csv (private folder, never commit).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import bench_root, private_dir  # noqa: E402

EXPORT_FIELDS = ["ref_key", "name", "set", "number", "language", "system_code",
                 "set_id", "release_date", "provider", "provider_id"]


def reference_key(provider: str, system_code: str, language: str, provider_id: str) -> str:
    identity = "\x1f".join((provider, system_code, language, provider_id))
    return "r:" + hashlib.md5(identity.encode()).hexdigest()


def read_batch(path: Path) -> dict:
    """Pull {'b','n','rows'} out of a saved SQL-tool result file."""
    text = Path(path).read_text(encoding="utf-8")
    try:
        outer = json.loads(text)
        text = outer.get("result", text) if isinstance(outer, dict) else text
    except json.JSONDecodeError:
        pass
    m = re.search(r"\[\{.*\}\]", text, re.S)
    if not m:
        raise ValueError(f"no result rows in {path}")
    rows = json.loads(m.group(0))
    if len(rows) != 1 or "rows" not in rows[0]:
        raise ValueError(f"unexpected result shape in {path}")
    return rows[0]


def build(paths: list[Path]) -> tuple[list[dict], dict]:
    sets: dict[tuple, tuple[str, str]] = {}
    card_lines: list[list[str]] = []
    counts: dict[str, int] = {}
    for p in paths:
        batch = read_batch(p)
        lines = [ln.split("\t") for ln in (batch["rows"] or "").split("\n") if ln]
        if len(lines) != int(batch["n"]):
            raise ValueError(f"{p}: {len(lines)} lines but the query counted {batch['n']}")
        counts[batch["b"]] = len(lines)
        if batch["b"] == "BATCH_SETS":
            for provider, system, language, set_id, name, *rest in lines:
                sets[(provider, system, language, set_id)] = (name, rest[0] if rest else "")
        else:
            card_lines.extend(lines)
    out, seen = [], set()
    for line in card_lines:
        if len(line) == 6:  # concat_ws skips a NULL card_number
            line = line[:5] + [""] + line[5:]
        provider, system, language, provider_id, set_id, number, name = line
        key = reference_key(provider, system, language, provider_id)
        if key in seen:
            continue
        seen.add(key)
        set_name, release = sets.get((provider, system, language, set_id), ("", ""))
        out.append({"ref_key": key, "name": name, "set": set_name, "number": number,
                    "language": language, "system_code": system, "set_id": set_id,
                    "release_date": release, "provider": provider,
                    "provider_id": provider_id})
    out.sort(key=lambda r: (r["system_code"], r["language"], r["release_date"], r["set_id"], r["number"]))
    return out, counts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--bench", type=Path)
    args = ap.parse_args(argv)
    rows, counts = build(args.files)
    target = private_dir(root=(args.bench or bench_root())) / "reference_cards_export.csv"
    with open(target, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=EXPORT_FIELDS)
        w.writeheader()
        w.writerows(rows)
    print(json.dumps({"batches": counts, "cards": len(rows), "file": str(target)}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
