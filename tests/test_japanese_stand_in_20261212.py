"""12 Dec 2026 (owner's delegation, via the lead): English One Piece cards with no English picture anywhere show the
Japanese printing's picture, labelled, on the scan and collection screens only; never a listing picture. Off by default."""
from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

from app import owner_inventory, recognition

APP = Path(__file__).resolve().parents[1] / "backend" / "app"


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("TCG_JAPANESE_STAND_IN_PICTURE_ENABLED", raising=False)
    assert recognition.japanese_stand_in_enabled() is False and owner_inventory.japanese_stand_in_enabled() is False
    items = [{"id": uuid4(), "catalogue_id": uuid4()}]

    class Never:
        async def fetch(self, *args):
            raise AssertionError("no query while off")
    asyncio.run(owner_inventory.add_japanese_stand_in(Never(), items))
    assert "stand_in_image_path" not in items[0]


def test_only_english_one_piece_base_printings_never_parallels():
    for sql in (recognition.JAPANESE_STAND_IN_SQL, owner_inventory.STAND_IN_SQL):
        assert sql.lstrip().lower().startswith("select")
        assert "r.system_code='ONE_PIECE_CARD_GAME' and r.language='Japanese'" in sql
        assert "='english'" in sql
        assert "parallel|alternate|alt[ .-]?art|" in sql and "manga|_p[0-9]" in sql
        assert "\\ysp\\y" in sql.replace("\\\\", "\\")        # a Postgres word boundary, not \b (backspace)


def test_the_collection_gets_its_own_fields_never_the_listing_picture(monkeypatch):
    monkeypatch.setenv("TCG_JAPANESE_STAND_IN_PICTURE_ENABLED", "1")
    kaido, known = uuid4(), uuid4()
    items = [{"id": uuid4(), "catalogue_id": kaido},
             {"id": uuid4(), "catalogue_id": known, "reference_image_path": "/x", "reference_image_url": "https://a/b.png"}]

    class Connection:
        async def fetch(self, sql, ids):
            assert sql is owner_inventory.STAND_IN_SQL and ids == [kaido]
            return [{"id": kaido, "image_url": "https://en.onepiece-cardgame.com/images/cardlist/card/P-040.png"}]
    monkeypatch.setattr(owner_inventory, "_trusted_reference_url", lambda url: True)
    asyncio.run(owner_inventory.add_japanese_stand_in(Connection(), items))
    assert items[0]["stand_in_image_path"].endswith("/reference-image?stand_in=japanese")
    assert items[0]["stand_in_language"] == "Japanese" and "reference_image_url" not in items[0]
    assert "stand_in_image_path" not in items[1], "an item with its own picture keeps it"
    # Nothing that builds listing or storefront pictures reads the stand-in fields.
    for path in APP.rglob("*.py"):
        if path.name not in {"owner_inventory.py"}:
            assert "stand_in_image" not in path.read_text(encoding="utf-8"), path.name
