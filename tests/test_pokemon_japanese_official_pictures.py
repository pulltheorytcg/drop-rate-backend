"""24 Japanese Pokémon official pictures (7 Dec 2026): the pipeline's own checks, nothing else."""
from __future__ import annotations

import json
import re
from pathlib import Path

from app.pokemon_official_artwork import VERIFICATION, WRITE_SQL, official_image_url

ROOT = Path(__file__).resolve().parents[1]
SQL = (ROOT / "database/migrations/20261207060000_pokemon_japanese_official_pictures.sql").read_text(encoding="utf-8")


def rows():
    payload = SQL.split("$pictures$", 2)[1]
    return json.loads(payload)


def test_twenty_four_verified_official_pictures_only():
    entries = rows()
    assert len(entries) == 24 and len({e["provider_id"] for e in entries}) == 24
    assert {e["provider_id"] for e in entries} == {"M6-098", "M6-099", *(f"MBG-{n:03d}" for n in range(1, 23))}
    for e in entries:
        assert official_image_url(e["image_url"]), e["provider_id"]
        assert e["evidence"]["verification"] == VERIFICATION
        assert e["evidence"]["scope"] == "REFERENCE_ONLY_NOT_APPROVED_MEDIA"
        assert e["evidence"]["image_url"] == e["image_url"]
        assert e["evidence"]["width"] == 868 and e["evidence"]["height"] == 1212
        assert e["source_url"] == f"https://api.tcgdex.net/v2/ja/cards/{e['provider_id']}"


def test_the_write_is_the_pipelines_own_statement_and_refuses_partial_state():
    body = "\n".join(line for line in SQL.splitlines() if not line.lstrip().startswith("--"))
    assert not re.search(r"\b(delete|drop|truncate|insert)\b", body.split("$pictures$")[0] + body.split("$pictures$")[2], re.I)
    for clause in ("nullif(btrim(r.image_url),'') is null", "r.evidence->>'provider_local_id'=x.local_id",
                   "x.evidence->>'verification'='POKEMON_OFFICIAL_EXACT_REFERENCE_IMAGE_V1'",
                   "x.evidence->>'scope'='REFERENCE_ONLY_NOT_APPROVED_MEDIA'"):
        assert clause in body and clause in WRITE_SQL
    assert "if written <> 24 then" in body
