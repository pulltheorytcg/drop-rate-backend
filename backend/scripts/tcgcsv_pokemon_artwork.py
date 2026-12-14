"""Fill blank Pokémon reference pictures from TCGCSV. Dry run unless --apply.

Dry run (default) reads the database and the TCGCSV export and writes nothing;
it prints, per mapped set: blanks, matched, ambiguous, unmatched (and why).

  --refs-json FILE   offline dry run on a saved list of reference rows (no DB)
  --export-dir DIR   use saved TCGCSV responses (last-updated.txt,
                     groups_<category>.json, products_<category>_<group>.json)
                     instead of the network
  --apply            write; needs TCG_TCGCSV_POKEMON_ARTWORK_ENABLED=true, a
                     maintenance actor, and no receipt in the last 24 hours

Respect TCGCSV: at most one pass per day (each pass is ~100 requests).
"""
import argparse
import asyncio
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from app import tcgcsv_pokemon_artwork as art
from app.tcgcsv_market import SourceError


class SavedExportClient:
    """Serves a previously saved export with the same reviewed paths."""

    def __init__(self, folder: Path):
        self.folder, self.requests, self.bytes = folder, 0, 0

    async def get(self, path, *, timestamp=False):
        if path == "last-updated.txt":
            name = path
        elif (m := re.fullmatch(r"tcgplayer/(3|85)/groups", path)):
            name = f"groups_{m[1]}.json"
        elif (m := re.fullmatch(r"tcgplayer/(3|85)/([1-9][0-9]*)/products", path)):
            name = f"products_{m[1]}_{m[2]}.json"
        else:
            raise SourceError("UNREVIEWED_ENDPOINT")
        data = (self.folder / name).read_bytes()
        if len(data) > 8_000_000:
            raise SourceError("RESPONSE_BYTE_LIMIT")
        self.requests += 1
        self.bytes += len(data)
        return data.decode() if timestamp else json.loads(data)


def print_table(report):
    for line in art.summary_rows(report["by_set"]):
        print(line)
    totals = defaultdict(lambda: defaultdict(int))
    for row in report["by_set"].values():
        for key in ("blanks", "matched", "ambiguous", "unmatched"):
            totals[row["language"]][key] += row.get(key, 0) or 0
    for language, row in sorted(totals.items()):
        print(f"TOTAL {language}: " + " ".join(f"{k}={v}" for k, v in row.items()))


async def offline(args):
    if args.apply:
        raise SystemExit("--refs-json is read-only and cannot be combined with --apply")
    refs = json.loads(args.refs_json.read_text(encoding="utf-8"))
    if not isinstance(refs, list) or len(refs) > 50_000:
        raise SystemExit("Input must be a bounded list of reference rows")
    now = datetime.now(timezone.utc)
    mapped = [e for e in art.SET_GROUPS if e.group_id]
    if args.export_dir:
        client = SavedExportClient(args.export_dir)
        observed, groups, products = await art.fetch_export(client, mapped, now=now)
    else:
        import httpx
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as http:
            client = art.export_client(http)
            observed, groups, products = await art.fetch_export(client, mapped, now=now)
    matches, by_set = art.plan(refs, groups, products)
    return {"dry_run": True, "source_build": observed.isoformat(), "requests": client.requests,
            "matched": len(matches), "by_set": by_set,
            "sample": [{"provider_id": ref["provider_id"], "card_number": ref.get("card_number"),
                        "product_id": product["productId"], "product": product["name"], "basis": basis}
                       for _, ref, product, basis in matches[:: max(1, len(matches) // 40)]]}


async def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    identity = parser.add_mutually_exclusive_group()
    identity.add_argument("--actor-user-id", type=UUID)
    identity.add_argument("--from-settings", action="store_true")
    parser.add_argument("--refs-json", type=Path)
    parser.add_argument("--export-dir", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=art.MAX_VERIFICATIONS)
    parser.add_argument("--report-file", type=Path)
    args = parser.parse_args()
    if args.refs_json:
        report = await offline(args)
    else:
        if args.export_dir:
            parser.error("--export-dir is only for the offline --refs-json dry run")
        if not (args.actor_user_id or args.from_settings):
            parser.error("Choose --actor-user-id or --from-settings")
        if args.apply and not art.enabled():
            parser.error(f"{art.ENABLED_FLAG} must be true to apply")
        from app.db import create_pool
        from app.settings import get_settings
        settings = get_settings()
        actor = args.actor_user_id or UUID(settings.catalogue_maintenance_actor_user_id)
        pool = await create_pool(settings)
        try:
            report = await art.run(pool, actor, apply=args.apply, limit=args.limit)
        finally:
            await pool.close()
    print_table(report)
    if args.report_file:
        args.report_file.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("TCGCSV_POKEMON_ARTWORK " + json.dumps({k: v for k, v in report.items() if k not in {"by_set", "sample"}},
                                                 sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
