import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from app import r2_first_cardmarket as cm


ROOT = Path(__file__).resolve().parents[1]


def key(n):
    return "x:" + format(n, "064x")


def mtg_row(n, name, product_id, *, finish="nonfoil", set_id="FDN"):
    return {"key": key(n), "name": name, "set_id": set_id, "finish": finish,
            "details": {"cardmarket_product_id": str(product_id)}}


def product(pid, name, *, expansion=1, category="Magic Single"):
    return {"idProduct": pid, "name": name, "idExpansion": expansion, "categoryName": category}


def test_mtg_links_exact_stored_id_and_finish():
    products = {"10": product(10, "Llanowar Elves"), "11": product(11, "Delver of Secrets // Insectile Aberration")}
    rows = [mtg_row(1, "Llanowar Elves", 10), mtg_row(2, "Llanowar Elves", 10, finish="foil"),
            mtg_row(3, "Delver of Secrets", 11)]
    links = cm.mtg_links(rows, products)
    assert links == {key(1): (10, "trend"), key(2): (10, "trend-foil"), key(3): (11, "trend")}


def test_mtg_links_fail_closed():
    products = {"10": product(10, "Llanowar Elves"), "20": product(20, "Shock"),
                "30": product(30, "Opt", category="Magic Sealed"), "40": product(40, "Duress")}
    rows = [
        mtg_row(1, "Giant Growth", 10),             # name disagrees with the product
        mtg_row(2, "Shock", 20, set_id="M19"),      # one ID claimed by two releases
        mtg_row(3, "Shock", 20, set_id="M20"),
        mtg_row(4, "Opt", 30),                      # not a Magic single
        mtg_row(5, "Duress", 40, finish="etched"),  # finish without a guide column
        mtg_row(6, "Duress", 999),                  # ID missing from the product file
        {"key": key(7), "name": "Duress", "set_id": "X", "finish": "nonfoil", "details": {}},
    ]
    assert cm.mtg_links(rows, products) == {}


def checklist(set_id, names, start):
    return [{"key": key(start + i), "name": name, "set_id": set_id, "product_type": "CARD"}
            for i, name in enumerate(names)]


def expansion(exp, names, start):
    return {str(start + i): product(start + i, name, expansion=exp, category="Lorcana Single")
            for i, name in enumerate(names)}


NAMES = [f"Card {chr(65 + i)}" for i in range(12)]


def test_unique_names_link_inside_one_confirmed_expansion():
    rows = checklist("TFC", NAMES + ["Mickey Mouse", "Mickey Mouse"], 1)
    products = expansion(5434, NAMES + ["Mickey Mouse", "Mickey Mouse"], 100)
    links, mapping = cm.unique_name_links(rows, products)
    assert mapping == {"TFC": 5434}
    # Two printings share a name (rarity variant / enchanted): never linked.
    assert len(links) == 12 and all(field == "trend" for _, field in links.values())
    assert links[key(1)] == (100, "trend")


def test_promo_set_never_borrows_the_main_set():
    # Promo set reprints 9 names of a 40-card main set: too small to be it.
    main = [f"Main {i}" for i in range(40)]
    rows = checklist("P1", main[:9], 1)
    products = expansion(5434, main, 100)
    links, mapping = cm.unique_name_links(rows, products)
    assert mapping == {} and links == {}


def test_too_few_anchors_or_contested_expansion_is_unlinked():
    rows = checklist("S1", NAMES[:5], 1)
    links, mapping = cm.unique_name_links(rows, expansion(1, NAMES[:5], 100))
    assert mapping == {}
    # Two catalogue sets both claim the same expansion: neither is linked.
    rows = checklist("A", NAMES, 1) + checklist("B", NAMES, 50)
    links, mapping = cm.unique_name_links(rows, expansion(7, NAMES, 100))
    assert mapping == {} and links == {}


def fx():
    return SimpleNamespace(rate=Decimal("0.85"), source="ECB", effective_at=datetime(2026, 11, 27, tzinfo=timezone.utc))


def test_guide_rows_convert_and_skip_missing_or_zero():
    observed = datetime(2026, 11, 28, 3, tzinfo=timezone.utc)
    guides = {"10": {"trend": 2.0}, "11": {"trend": 0, "avg30": 0}, "12": {"trend-foil": 5.5}}
    links = {key(1): (10, "trend"), key(2): (11, "trend"), key(3): (12, "trend-foil"), key(4): (13, "trend")}
    rows = cm.guide_rows("MAGIC_THE_GATHERING", "a" * 64, links, "MTGJSON_MCM_ID", guides, fx(), observed)
    assert [(r["reference_key"], r["market_value_minor"]) for r in rows] == [(key(1), 170), (key(3), 468)]
    quote = rows[1]["quotes"][0]
    assert quote["finish"] == "Foil" and quote["physical_valuation_eligible"] is False
    assert rows[0]["expires_at"] == (observed + cm.GUIDE_TTL).isoformat()


class Connection:
    def __init__(self, *, ready=True, rows=()):
        self.ready, self.rows, self.fetches = ready, list(rows), 0

    async def fetchval(self, query, *args):
        return self.ready

    async def fetch(self, query, *args):
        self.fetches += 1
        return self.rows


def test_attach_guides_requires_the_same_catalogue_generation(monkeypatch):
    monkeypatch.setattr(cm, "_table_ready", False)
    guide = {"reference_key": key(1), "source_manifest_sha256": "a" * 64, "market_value_minor": 170,
             "quotes": '[{"source": "CARDMARKET_BULK_SINGLES"}]', "observed_at": "2026-11-28",
             "match_basis": "MTGJSON_MCM_ID"}
    items = [{"key": key(1), "source_manifest_sha256": "a" * 64, "market_value_minor": None},
             {"key": key(2), "source_manifest_sha256": "a" * 64, "market_value_minor": None},
             {"key": "legacy", "market_value_minor": None}]
    stale = {**guide, "reference_key": key(2), "source_manifest_sha256": "b" * 64}
    asyncio.run(cm.attach_guides(Connection(rows=[guide, stale]), items))
    assert items[0]["market_value_minor"] == 170 and items[0]["market_value_source"] == cm.SOURCE
    assert items[0]["market_quotes"] == [{"source": "CARDMARKET_BULK_SINGLES"}]
    assert items[1]["market_value_minor"] is None and items[2]["market_value_minor"] is None


def test_attach_guides_is_a_no_op_before_the_migration(monkeypatch):
    monkeypatch.setattr(cm, "_table_ready", False)
    connection = Connection(ready=False)
    items = [{"key": key(1), "source_manifest_sha256": "a" * 64, "market_value_minor": None}]
    asyncio.run(cm.attach_guides(connection, items))
    assert connection.fetches == 0 and items[0]["market_value_minor"] is None


def test_scheduled_pass_runs_once_per_window(monkeypatch):
    from app import r2_first_service
    import app.db as db
    import app.access_control as access

    now = datetime(2026, 11, 28, 6, tzinfo=timezone.utc)
    latest = {"value": now - timedelta(hours=2)}
    manifests = {"active": "a" * 64, "stored": "a" * 64}
    calls = []

    class Ctx:
        async def __aenter__(self):
            return SimpleNamespace(fetchval=self.fetchval, fetch=self.fetch)

        async def __aexit__(self, *exc):
            return False

        async def fetchval(self, query, *args):
            if "source_manifest_sha256" in query:
                assert "limit 1" in query and "distinct" not in query
                return manifests["stored"] if args == ("MAGIC_THE_GATHERING",) else None
            return True if "to_regclass" in query else latest["value"]

        async def fetch(self, query, *args):
            raise AssertionError("no full-table read")

    async def sources(connection):
        return [{"system_code": "MAGIC_THE_GATHERING", "manifest_sha256": manifests["active"]},
                {"system_code": "SPORTS_CARDS", "manifest_sha256": "c" * 64}]
    monkeypatch.setattr(r2_first_service, "sources", sources)

    async def admin(connection):
        return None

    async def refresh(pool, actor, fx, *, now):
        calls.append(now)
        return {"games": {}}

    monkeypatch.setattr(r2_first_service, "enabled", lambda: True)
    monkeypatch.setattr(db, "user_connection", lambda *a, **k: Ctx())
    monkeypatch.setattr(access, "require_platform_admin", admin)
    monkeypatch.setattr(cm, "refresh_r2_first_guides", refresh)
    monkeypatch.setattr(cm, "_table_ready", False)
    monkeypatch.setattr(cm, "_last_attempt", None)
    assert asyncio.run(cm.scheduled_pass(None, "actor", now=now, fx=fx())) is None  # today's guide stored
    latest["value"] = now - timedelta(days=1)
    asyncio.run(cm.scheduled_pass(None, "actor", now=now, fx=fx()))
    asyncio.run(cm.scheduled_pass(None, "actor", now=now + timedelta(hours=1), fx=fx()))
    assert calls == [now]  # second call is inside the six-hour retry window
    # A republished Magic catalogue is relinked within 30 minutes, not tomorrow.
    latest["value"] = now + timedelta(minutes=5)
    manifests["active"] = "b" * 64
    asyncio.run(cm.scheduled_pass(None, "actor", now=now + timedelta(minutes=20), fx=fx()))
    asyncio.run(cm.scheduled_pass(None, "actor", now=now + timedelta(minutes=40), fx=fx()))
    assert calls == [now, now + timedelta(minutes=40)]


def test_migration_keeps_rls_and_display_only_scope():
    sql = (ROOT / "database/migrations/20261128140000_r2_first_cardmarket_guides.sql").read_text()
    assert "enable row level security" in sql and "force row level security" in sql
    assert "tcg.is_platform_admin()" in sql and "references" not in sql.lower()
    assert "never physical Market Value" in sql


def test_refresh_writes_small_batches_then_prunes_rows_not_rewritten(monkeypatch):
    """28 Nov 2026: 2,000-row rewrites and a 150k-element prune timed out for Magic."""
    import app.db as db
    import app.access_control as access

    statements = []

    class Conn:
        async def fetchval(self, query, *args):
            statements.append(("fetchval", query))
            return datetime(2026, 11, 28, 15, 40, tzinfo=timezone.utc)

        async def execute(self, query, *args):
            statements.append(("execute", query, args))

    class Ctx:
        async def __aenter__(self):
            return Conn()

        async def __aexit__(self, *exc):
            return False

    async def admin(connection):
        return None

    rows = [mtg_row(n, f"Card {n}", 1000 + n) for n in range(1, 1202)]
    products = {str(1000 + n): product(1000 + n, f"Card {n}") for n in range(1, 1202)}
    guides = {str(1000 + n): {"trend": 1.0} for n in range(1, 1202)}
    observed = datetime(2026, 11, 28, 3, tzinfo=timezone.utc)

    async def download(client, path, *, rows_key, now, max_age=None):
        return (products if "productList" in path else guides), observed

    class Rate:
        rate, source, effective_at = Decimal("0.85"), "ECB", observed

    class FX:
        async def quote(self, **kwargs):
            return Rate()

    snapshot = SimpleNamespace(manifest_digest="d" * 64, record_count=len(rows), iter_rows=lambda: iter(rows))
    monkeypatch.setattr(db, "user_connection", lambda *a, **k: Ctx())
    monkeypatch.setattr(access, "require_platform_admin", admin)
    monkeypatch.setattr(cm, "download", download)
    report = asyncio.run(cm.refresh_r2_first_guides(None, "actor", FX(), snapshots={"MAGIC_THE_GATHERING": snapshot},
                                                    http_client=object(), now=observed))
    assert report["games"]["MAGIC_THE_GATHERING"]["priced"] == 1201
    upserts = [s for s in statements if s[0] == "execute" and "insert into" in s[1]]
    assert [len(__import__("json").loads(s[2][0])) for s in upserts] == [500, 500, 201]
    prune = [s for s in statements if s[0] == "execute" and "delete from" in s[1]]
    assert len(prune) == 1 and "checked_at<$2" in prune[0][1] and "any(" not in prune[0][1]
    assert prune[0][2] == ("MAGIC_THE_GATHERING", datetime(2026, 11, 28, 15, 40, tzinfo=timezone.utc))


def test_a_late_cardmarket_file_does_not_hide_every_guide():
    # 4 Dec 2026: Cardmarket's newest price-guide file was still the one of
    # 2 Dec. Guides must outlive a skipped day or two and stay readable for
    # the full seven days READ_SQL allows; the page shows the guide's date.
    assert cm.GUIDE_TTL >= timedelta(days=7)
    assert "observed_at>now()-interval '7 days'" in cm.READ_SQL
    assert cm.GUIDE_TTL <= timedelta(days=7)


def test_a_cardmarket_file_up_to_seven_days_old_is_still_accepted():
    # 4 Dec 2026: the newest file was 2 Dec's. The shared 3-day limit would
    # have refused it from 5 Dec 01:41 UTC; this pass accepts what it may show.
    import inspect
    from app import sealed_market
    assert cm.MAX_FILE_AGE == cm.GUIDE_TTL == timedelta(days=7)
    assert inspect.signature(sealed_market.download).parameters["max_age"].default == timedelta(days=3)
    source = inspect.getsource(cm.refresh_r2_first_guides)
    assert source.count("max_age=MAX_FILE_AGE") == 2


def test_founder_can_start_one_guide_pass_and_read_its_status():
    paths = {(route.path, method) for route in cm.router.routes for method in route.methods}
    main = (Path(__file__).resolve().parents[1] / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    assert "app.include_router(r2_first_cardmarket_router)" in main
    assert ("/api/v1/founder/catalogue/r2-cardmarket-guides/refresh", "POST") in paths
    assert ("/api/v1/founder/catalogue/r2-cardmarket-guides/refresh", "GET") in paths
    import inspect
    source = inspect.getsource(cm.refresh_now)
    assert "require_business_founder" in inspect.getsource(cm._founder)
    assert "already running" in source


def test_a_reprint_pack_no_longer_hides_the_original_release():
    # 24-F F2 (4 Dec 2026): Phantom Darkness (114 cards) vs a 2023 reprint
    # pack holding 69 of its names. The original is the exact-size match.
    original = [f"Card {i}" for i in range(20)]
    rows = checklist("PTDN", original, 1)
    products = {**expansion(1041, original, 100),
                **expansion(4818, original[:14] + [f"Other {i}" for i in range(4)], 300)}
    links, mapping = cm.unique_name_links(rows, products)
    assert mapping == {"PTDN": 1041} and len(links) == 20
    assert links[key(1)] == (100, "trend")


def test_identical_twin_expansions_stay_unlinked():
    # Two expansions with the same list and size: nothing proves which one.
    names = [f"Card {i}" for i in range(20)]
    products = {**expansion(1020, names, 100), **expansion(4876, names, 300)}
    links, mapping = cm.unique_name_links(checklist("DR1", names, 1), products)
    assert mapping == {} and links == {}


def test_stale_file_date_retries_every_two_hours_when_switched_on(monkeypatch):
    """11 Dec 2026: a pass at 00:22 UTC re-stored the 9 Dec file and checked_at then held the next
    try for 20 hours. With the switch on, a stored file older than FRESH_FOR is retried every
    FILE_RETRY; with it off, nothing changes."""
    from app import r2_first_service
    import app.db as db
    import app.access_control as access

    now = datetime(2026, 12, 11, 0, 22, tzinfo=timezone.utc)
    state = {"checked": now - timedelta(minutes=1), "file": datetime(2026, 12, 9, 0, 36, tzinfo=timezone.utc)}
    queries = []
    calls = []

    class Ctx:
        async def __aenter__(self):
            return SimpleNamespace(fetchval=self.fetchval, fetch=self.fetch)

        async def __aexit__(self, *exc):
            return False

        async def fetchval(self, query, *args):
            queries.append(query)
            if query == cm.FILE_DATE_SQL:
                return state["file"] if args == ("MAGIC_THE_GATHERING",) else None
            if "source_manifest_sha256" in query:
                return "a" * 64 if args == ("MAGIC_THE_GATHERING",) else None
            return True if "to_regclass" in query else state["checked"]

        async def fetch(self, query, *args):
            raise AssertionError("no full-table read")

    async def sources(connection):
        return [{"system_code": "MAGIC_THE_GATHERING", "manifest_sha256": "a" * 64}]

    async def admin(connection):
        return None

    async def refresh(pool, actor, fx, *, now):
        calls.append(now)
        return {"games": {}}

    monkeypatch.setattr(r2_first_service, "sources", sources)
    monkeypatch.setattr(r2_first_service, "enabled", lambda: True)
    monkeypatch.setattr(db, "user_connection", lambda *a, **k: Ctx())
    monkeypatch.setattr(access, "require_platform_admin", admin)
    monkeypatch.setattr(cm, "refresh_r2_first_guides", refresh)
    monkeypatch.setattr(cm, "_table_ready", False)

    # Off: today's behaviour, held by our own checked_at, and the file date is never read.
    monkeypatch.delenv("TCG_R2_GUIDE_FILE_DATE_RETRY_ENABLED", raising=False)
    monkeypatch.setattr(cm, "_last_attempt", now - timedelta(minutes=1))
    assert asyncio.run(cm.scheduled_pass(None, "actor", now=now + timedelta(hours=3), fx=fx())) is None
    assert cm.FILE_DATE_SQL not in queries and calls == []

    # On: the stored file is 2 days old, so the pass tries again after FILE_RETRY, not 20 hours.
    monkeypatch.setenv("TCG_R2_GUIDE_FILE_DATE_RETRY_ENABLED", "true")
    asyncio.run(cm.scheduled_pass(None, "actor", now=now + timedelta(hours=1), fx=fx()))
    assert calls == []  # inside two hours of the last attempt
    asyncio.run(cm.scheduled_pass(None, "actor", now=now + timedelta(hours=2), fx=fx()))
    assert calls == [now + timedelta(hours=2)]
    # Once today's file is stored, the normal 20-hour window applies again.
    state["file"] = now + timedelta(hours=1, minutes=20)
    state["checked"] = now + timedelta(hours=2)
    asyncio.run(cm.scheduled_pass(None, "actor", now=now + timedelta(hours=5), fx=fx()))
    assert calls == [now + timedelta(hours=2)]


def test_stale_file_ignores_games_never_stored():
    now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
    assert cm.stale_file([None], now) is False
    assert cm.stale_file([now - timedelta(hours=19)], now) is False
    assert cm.stale_file([now - timedelta(hours=19), now - timedelta(hours=21)], now) is True
