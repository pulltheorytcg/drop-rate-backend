"""CardTrader identifies cards only; it never writes a price unless its master
switch is on (owner decision, 4 Dec 2026)."""
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from app import cardtrader_bulk_guides as bulk
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
REF = {"provider": "Bandai Official", "system_code": "DRAGON_BALL_SUPER_MASTERS", "language": "English",
       "provider_id": "BT32-007", "set_id": "428032", "set_name": "Ultimate Advent", "card_number": "BT32-007",
       "name": "Son Goku", "rarity": "Uncommon[UC]", "image_url": None}


class Connection:
    def __init__(self):
        self.writes = []

    async def fetch(self, *_):
        return [REF]

    async def executemany(self, sql, values):
        self.writes.append(values)

    async def fetchval(self, *_):
        return len(self.writes)


class Client:
    def __init__(self):
        self.offer_reads = 0

    async def list_games(self):
        return [{"id": 1}]

    async def list_expansions(self):
        return [{"id": 9}]

    async def list_categories(self):
        return []

    async def list_blueprints(self, *, expansion_id):
        return [{"id": 5}]

    async def list_marketplace_expansion_products(self, *, expansion_id, language):
        self.offer_reads += 1
        return {5: [{"seller": "a"}]}


@pytest.fixture
def runtime(monkeypatch):
    connection = Connection()

    @asynccontextmanager
    async def user_connection(*_args, **_kwargs):
        yield connection

    async def admin(_):
        return None

    async def artwork(*_args, **_kwargs):
        return {"probed": 0, "verified": 0, "written": 0, "cursor": None}

    async def guide(*_args, **_kwargs):
        return ({"source": bulk.SOURCE}, 37)

    async def no_sleep(_):
        return None

    import app.cardtrader_reference_artwork as artwork_module
    monkeypatch.setattr(bulk, "user_connection", user_connection)
    monkeypatch.setattr(bulk, "require_platform_admin", admin)
    monkeypatch.setattr(bulk, "selected_releases",
                        lambda refs, *a, **k: ([("DBS:428032", [REF], {"id": 9}, {1})], 1))
    monkeypatch.setattr(bulk, "exact_printings", lambda *a, **k: {"BT32-007": 5})
    monkeypatch.setattr(bulk, "missing", lambda ref: True)
    monkeypatch.setattr(bulk, "asking_guide", guide)
    monkeypatch.setattr(artwork_module, "recover_reference_artwork", artwork)
    monkeypatch.setattr(bulk.asyncio, "sleep", no_sleep)
    return connection


@pytest.mark.asyncio
async def test_with_the_switch_off_no_offer_is_read_and_no_price_is_written(runtime):
    client = Client()
    report = await bulk.refresh_cardtrader_expansion_guides(
        object(), "actor", object(), client, dry_run=False, expansion_limit=1)
    assert client.offer_reads == 0 and runtime.writes == []
    assert report["price_writes"] == "DISABLED_IDENTITY_ONLY"
    assert report["exact_printings"] == 1 and report["eligible_quotes"] == 0
    assert report["sets_checked"] == 1 and report["writes_applied"] == 0


@pytest.mark.asyncio
async def test_prices_need_the_master_switch_as_well_as_apply(runtime):
    client = Client()
    report = await bulk.refresh_cardtrader_expansion_guides(
        object(), "actor", object(), client, dry_run=False, expansion_limit=1, write_prices=True)
    assert client.offer_reads == 1 and len(runtime.writes) == 1
    assert report["price_writes"] == "ENABLED"


def test_master_switch_defaults_off_and_every_caller_passes_it():
    assert Settings.__dataclass_fields__["cardtrader_prices_enabled"].default is False
    maintenance = (ROOT / "backend" / "app" / "catalogue_maintenance.py").read_text(encoding="utf-8")
    assert "write_prices=getattr(settings,'cardtrader_prices_enabled',False)" in maintenance
    settings = (ROOT / "backend" / "app" / "settings.py").read_text(encoding="utf-8")
    assert '_boolean("TCG_CARDTRADER_PRICES_ENABLED", False)' in settings
    sealed = (ROOT / "backend" / "scripts" / "bootstrap_cardtrader_sealed_market.py").read_text(encoding="utf-8")
    assert "cardtrader_prices_enabled" in sealed
