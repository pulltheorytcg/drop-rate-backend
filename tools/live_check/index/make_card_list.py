"""Turn the saved results of export_card_list.sql into the CSV build_index.py reads.

    python make_card_list.py <saved result file> [...] --out <cards.csv>

Each saved result holds one row {"b", "n", "rows"} where rows are tab-separated:
provider, system_code, language, provider_id, card_number, object_key, content_sha256, name, set name.
ref_key is computed exactly as the backend does (catalogue_display_prices.reference_key).
Standard library only.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import re
from collections import Counter
from pathlib import Path

FIELDS = ["ref_key", "name", "set", "number", "language", "system_code", "provider_id", "object_key", "content_sha256"]


def reference_key(provider: str, system_code: str, language: str, provider_id: str) -> str:
    return "r:" + hashlib.md5("\x1f".join((provider, system_code, language, provider_id)).encode()).hexdigest()


def read_batch(path: Path) -> dict:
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


def convert(paths: list[Path]) -> tuple[list[dict], Counter]:
    out, seen, counts = [], set(), Counter()
    for p in paths:
        batch = read_batch(p)
        lines = [ln.split("\t") for ln in (batch["rows"] or "").split("\n") if ln]
        if len(lines) != int(batch["n"]):
            raise ValueError(f"{p}: {len(lines)} lines but the query counted {batch['n']}")
        for parts in lines:
            if len(parts) != 9:
                raise ValueError(f"{p}: a row has {len(parts)} fields, expected 9")
            provider, system, language, pid, number, key, sha, name, set_name = parts
            if not key.startswith("drop-rate/private-media/") or not re.fullmatch(r"[0-9a-f]{64}", sha):
                raise ValueError(f"{p}: bad picture key or checksum for {pid}")
            ref = reference_key(provider, system, language, pid)
            if ref in seen:
                continue
            seen.add(ref)
            counts[f"{system}/{language}"] += 1
            out.append({"ref_key": ref, "name": html.unescape(name), "set": html.unescape(set_name), "number": number,
                        "language": language, "system_code": system, "provider_id": pid,
                        "object_key": key, "content_sha256": sha})
    out.sort(key=lambda r: r["ref_key"])
    return out, counts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    rows, counts = convert(args.files)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    print(json.dumps({"cards": len(rows), "counts": dict(sorted(counts.items())), "file": str(args.out)}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
