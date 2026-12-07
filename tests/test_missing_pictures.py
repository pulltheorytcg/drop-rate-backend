"""Cards with no picture (7 Dec 2026): founder only, read only; English promo pictures migration."""
from __future__ import annotations

import re
from pathlib import Path

from app import missing_pictures as mp
from app.access_control import require_platform_admin_request

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database/migrations/20261207040000_one_piece_english_promo_pictures.sql"


def test_route_is_founder_only_read_only_and_registered():
    assert any(getattr(d, "dependency", None) is require_platform_admin_request for d in mp.router.dependencies)
    assert {route.path for route in mp.router.routes} == {"/api/v1/founder/library/missing-pictures"}
    assert all(route.methods == {"GET"} for route in mp.router.routes)
    source = (ROOT / "backend/app/missing_pictures.py").read_text(encoding="utf-8")
    assert "readonly_snapshot=True" in source and "await require_platform_admin(connection)" in source
    assert "app.include_router(missing_pictures_router)" in (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    html = (ROOT / "backend/app/static/owner.html").read_text(encoding="utf-8")
    assert '<script src="/assets/founder-missing-pictures.js?v=' in html
    assert "founder-missing-pictures.cjs" in (ROOT / "tests/ui/package.json").read_text(encoding="utf-8")


def test_counts_are_selects_and_never_cross_languages():
    for sql in (mp.LIBRARY_SQL, mp.CATALOGUE_SQL):
        lowered = sql.lower()
        assert lowered.strip().startswith("select")
        for word in ("insert", "update", "delete", "truncate", "alter", "drop", "create", "grant"):
            assert not re.search(rf"\b{word}\b", lowered), word
    # A linked library picture counts only in the catalogue card's own language.
    assert "r.language = p.language" in mp.CATALOGUE_SQL
    assert "lower(btrim(coalesce(m.media_language, ''))) = lower(btrim(p.language))" in mp.CATALOGUE_SQL


def test_english_promo_pictures_are_english_official_and_never_delete():
    sql = MIGRATION.read_text(encoding="utf-8")
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    assert not re.search(r"\b(delete|update|drop|truncate)\b", body, re.IGNORECASE)
    urls = re.findall(r"https://[^'\s]+", body)
    assert urls and all(u.startswith("https://en.onepiece-cardgame.com/") for u in urls), "English Bandai site only"
    assert "www.onepiece-cardgame.com" not in body, "never the Japanese picture"
    for number in ("P-093", "P-152", "P-153", "P-154"):
        assert f"'{number}'" in body
    assert "'P-040'" not in body and "'P-072'" not in body, "no English picture to give these"
    assert "raise exception" in body and "on conflict" in body


def test_english_promo_extra_pictures_are_named_from_their_english_base_row():
    sql = (ROOT / "database/migrations/20261207050000_one_piece_english_promo_extra_pictures.sql").read_text(encoding="utf-8")
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    assert not re.search(r"\b(delete|update|drop|truncate)\b", body, re.IGNORECASE)
    assert "provider_catalogue_mappings" not in body, "library rows only"
    assert "www.onepiece-cardgame.com" not in body, "never the Japanese picture"
    pairs = re.findall(r"\('(P-\d{3}_[pr]\d)', '([^']+)'\)", body)
    assert len(pairs) == 26 and len({p for p, _ in pairs}) == 26
    # Each row is kept only where the base number's English row has exactly that name.
    assert "b.provider_id = split_part(e.id, '_', 1) and b.name = e.name" in body
