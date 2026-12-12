"""PSA look-up from a scan, the 60-day cache, the founder shape probe and the daily purge (11 Dec 2026).

Synthetic fixtures only (made-up address, header and fields, as in tests/test_grader_cert_check.py)."""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import grader_cert_check as gc
from app import psa_cache

ROOT = Path(__file__).resolve().parents[1]
SENTINEL = "SENTINEL-GRADER-DATA-7731"
OWNER, RUN = uuid4(), uuid4()
ENV = {"TCG_PSA_DEVELOPER_ENABLED": "true", "TCG_PSA_SCAN_CHECK_ENABLED": "true",
       "TCG_PSA_DEVELOPER_API_URL": "https://grader.example.test/c/{certificate}",
       "TCG_PSA_DEVELOPER_KEY_HEADER": "x-test-key", "TCG_PSA_DEVELOPER_API_KEY": "test-key-not-real",
       "TCG_PSA_DEVELOPER_DISPLAY_FIELDS": json.dumps({"Grade": "g.value"}),
       "TCG_PSA_LOG_HASH_KEY": "0123456789abcdef0123"}
SLAB = {"object_type": "GRADED_CARD", "grader": "PSA", "certificate_number": "1234 5678", "inventory_id": None}
GOOD = {"g": {"value": f"10 {SENTINEL}"}, "other": SENTINEL,
        "images": [{"url": f"https://img.example/{SENTINEL}.jpg", "data": "QUJD" * 200}]}
NAMES = ["TCG_PSA_DEVELOPER_ENABLED", "TCG_PSA_SCAN_CHECK_ENABLED", "TCG_PSA_CACHE_ENABLED", "TCG_PSA_CACHE_DAYS",
         "TCG_PSA_DEVELOPER_SECTIONS_PARAM", *ENV]


class Connection:
    def __init__(self, state):
        self.state = state

    async def fetchrow(self, sql, *args):
        if sql == gc.SCAN_RUN_SQL:
            assert args == (RUN, OWNER)
            return self.state["run"]
        return {"id": OWNER}

    async def fetchval(self, sql, *args):
        self.state["sql"].append((sql, args))
        if sql == gc.RESERVE_SQL:
            return uuid4() if self.state["reserve"] else None
        if sql == gc.CACHE_GET_SQL:
            return self.state["cached"]
        return True

    async def fetch(self, sql, *args):
        return self.state.get("shapes", [])


class Http:
    def __init__(self, status, body):
        self.status, self.body, self.calls = status, body, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers):
        self.calls.append(url)
        return SimpleNamespace(status_code=self.status, json=lambda: self.body)


def setup(monkeypatch, *, env=ENV, run=SLAB, reserve=True, cached=None, status=200, body=GOOD):
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    state = {"sql": [], "run": run, "reserve": reserve, "cached": cached}

    @asynccontextmanager
    async def open_(pool, user_id, request_id, **kwargs):
        yield Connection(state)

    async def owner(connection):
        return {"id": OWNER}
    http = Http(status, body)
    monkeypatch.setattr(gc, "user_connection", open_)
    monkeypatch.setattr(gc, "current_owner", owner)
    monkeypatch.setattr(gc, "http_client", lambda: http)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))
    return state, http, request


def scan(request):
    response = asyncio.run(gc.check_psa_from_scan(gc.ScanCheck(run_id=RUN), request, SimpleNamespace(user_id=uuid4())))
    return response.status_code, json.loads(response.body)


def sqls(state, sql):
    return [args for s, args in state["sql"] if s == sql]


# --- the trigger --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("run, number", [
    (SLAB, "12345678"),
    ({**SLAB, "grader": "psa "}, "12345678"),
    ({**SLAB, "grader": "BGS"}, None),
    ({**SLAB, "object_type": "RAW_CARD"}, None),
    ({**SLAB, "certificate_number": "123456"}, None),
    ({**SLAB, "certificate_number": "12345678901"}, None),
    (None, None),
])
def test_only_a_scanned_psa_slab_with_a_read_certificate_triggers(run, number):
    assert gc.scan_certificate(run) == number


def test_the_scan_trigger_is_its_own_switch_and_off_by_default(monkeypatch):
    for env in ({}, {**ENV, "TCG_PSA_SCAN_CHECK_ENABLED": ""}, {**ENV, "TCG_PSA_DEVELOPER_ENABLED": "false"}):
        state, http, request = setup(monkeypatch, env=env)
        with pytest.raises(HTTPException) as off:
            scan(request)
        assert off.value.status_code == 404 and http.calls == [] and state["sql"] == []


def test_a_scanned_psa_slab_is_looked_up_once_shown_and_logged_as_scan(monkeypatch):
    state, http, request = setup(monkeypatch)
    status, body = scan(request)
    assert status == 200 and body["status"] == "OK" and body["fields"] == [{"label": "Grade", "value": f"10 {SENTINEL}"}]
    assert http.calls == ["https://grader.example.test/c/12345678"]
    [reserve] = sqls(state, gc.RESERVE_SQL)
    assert reserve[2] == "SCAN" and re.fullmatch(r"[0-9a-f]{64}", reserve[3]) and reserve[3] != "12345678"
    assert sqls(state, gc.CACHE_PUT_SQL) == [] and sqls(state, gc.CACHE_GET_SQL) == []   # cache switch off


def test_another_card_or_grader_makes_no_call(monkeypatch):
    state, http, request = setup(monkeypatch, run={**SLAB, "grader": "CGC"})
    assert scan(request) == (200, {"status": "NOT_A_PSA_SLAB"}) and http.calls == [] and sqls(state, gc.RESERVE_SQL) == []


def test_the_daily_cap_says_unavailable_today_and_makes_no_call(monkeypatch):
    state, http, request = setup(monkeypatch, reserve=False)
    status, body = scan(request)
    assert status == 429 and body["message"] == "PSA check unavailable today, try tomorrow." and http.calls == []


# --- the 60-day cache (its own switch) ----------------------------------------------------------------------------

def test_with_the_cache_on_a_look_up_is_kept_at_most_60_days_and_reused(monkeypatch):
    env = {**ENV, "TCG_PSA_CACHE_ENABLED": "true", "TCG_PSA_CACHE_DAYS": "90"}       # 90 is refused: 60 at most
    state, http, request = setup(monkeypatch, env=env)
    scan(request)
    [put] = sqls(state, gc.CACHE_PUT_SQL)
    assert put[0] == "PSA" and put[3] == 60 and json.loads(put[2]) == [{"label": "Grade", "value": f"10 {SENTINEL}"}]
    assert SENTINEL not in put[1]                                                    # keyed by the HMAC
    cached = [{"label": "Grade", "value": "10"}]
    state, http, request = setup(monkeypatch, env=env, cached=json.dumps(cached))
    status, body = scan(request)
    assert body["fields"] == cached and body["cached"] is True
    assert http.calls == [] and sqls(state, gc.RESERVE_SQL) == []                    # no call, nothing counted


def test_the_cache_keeps_only_the_shown_fields_never_pictures(monkeypatch):
    state, http, request = setup(monkeypatch, env={**ENV, "TCG_PSA_CACHE_ENABLED": "true"})
    scan(request)
    [put] = sqls(state, gc.CACHE_PUT_SQL)
    assert "img.example" not in put[2] and "QUJD" not in put[2] and "other" not in put[2]


def test_the_cache_table_refuses_more_than_60_days_and_has_no_direct_access():
    sql = (ROOT / "database/migrations/20261209170000_psa_scan_check_cache.sql").read_text(encoding="utf-8")
    assert "expires_at <= fetched_at + interval '60 days'" in sql
    assert "p_days < 1 or p_days > 60" in sql and "where c.provider = p_provider" in sql and "expires_at > clock_timestamp()" in sql
    assert "revoke all on tcg.grader_cert_cache from public, anon, authenticated" in sql
    assert "create policy" not in sql.split("create table tcg.grader_cert_cache")[1]
    assert "check (purpose in ('SELLER_ADD', 'FOUNDER_CHECK', 'SCAN', 'PROBE'))" in sql
    assert "check (response_shape is null or purpose = 'PROBE')" in sql


# --- the founder probe: shape only ---------------------------------------------------------------------------------

def test_shape_names_kinds_and_sizes_never_values():
    found = gc.shape(GOOD)
    text = json.dumps(found)
    assert SENTINEL not in text and "QUJD" not in text
    # 12 Dec 2026: a web address gives its host only, never its path.
    assert all(part not in text for part in GOOD["images"][0]["url"].split("img.example", 1)[1:] if part)
    assert found["images"]["list"] == 1
    assert found["images"]["item"]["url"] == {"text": "url", "length": len(GOOD["images"][0]["url"]),
                                              "host": "img.example"}
    assert found["images"]["item"]["data"]["text"] == "data"


def test_shape_records_label_values_of_list_items_but_never_names_or_numbers():
    pictures = [{"imageSide": "Front", "imageSize": "Original", "imageType": "Slab Image",
                 "imageUrl": "https://images.psa.example/cert/113437109/front.jpg"},
                {"imageSide": "Back", "imageSize": "Small", "imageType": "Slab Image",
                 "imageUrl": "https://images.psa.example/cert/113437109/back.jpg"},
                {"imageSide": "Front", "imageSize": "113437109", "imageType": "https://x.example/a"}]
    found = gc.shape({"imageDetails": pictures, "subjectDetails": [{"name": "EEVEE", "type": "Card"}]})
    images = found["imageDetails"]
    assert images["labels"] == {"imageSide": ["Back", "Front"], "imageSize": ["Original", "Small"],
                                "imageType": ["Slab Image"]}
    assert images["item"]["imageUrl"] == {"text": "url", "length": len(pictures[0]["imageUrl"]),
                                          "host": "images.psa.example"}
    text = json.dumps(found)
    assert "113437109" not in text and "/cert/" not in text and "EEVEE" not in text
    assert found["subjectDetails"]["labels"] == {"type": ["Card"]}


def test_the_probe_is_founder_only_counts_against_the_cap_and_records_the_shape(monkeypatch):
    env = {**ENV, "TCG_PSA_DEVELOPER_SECTIONS_PARAM": "include"}
    state, http, request = setup(monkeypatch, env=env)
    from app import access_control

    async def founder(connection):
        return {"owner_id": OWNER}
    monkeypatch.setattr(access_control, "require_platform_admin", founder)
    response = asyncio.run(gc.probe_psa_shape(gc.ProbeCheck(certificate_number="12345678", sections="imaging"),
                                              request, SimpleNamespace(user_id=uuid4())))
    body = json.loads(response.body)
    assert http.calls == ["https://grader.example.test/c/12345678?include=imaging"]
    assert sqls(state, gc.RESERVE_SQL)[0][2] == "PROBE"
    [recorded] = sqls(state, gc.SHAPE_SQL)
    assert SENTINEL not in recorded[1] and SENTINEL not in json.dumps(body)
    assert body["status"] == "OK" and "images" in body["shape"]

    async def refuse(connection):
        raise HTTPException(403, "Founders only")
    monkeypatch.setattr(access_control, "require_platform_admin", refuse)
    state, http, request = setup(monkeypatch, env=env)
    with pytest.raises(HTTPException) as no:
        asyncio.run(gc.probe_psa_shape(gc.ProbeCheck(certificate_number="12345678"), request,
                                       SimpleNamespace(user_id=uuid4())))
    assert no.value.status_code == 403 and http.calls == [] and sqls(state, gc.RESERVE_SQL) == []


# --- the daily purge, covered by the scheduled-job alert ------------------------------------------------------------

def test_the_purge_runs_daily_and_records_each_run(monkeypatch):
    from app import catalogue_maintenance
    receipts = []

    async def receipt(pool, actor, job, status, report, run_id=None):
        receipts.append((job, status, report))

    class Purge:
        def __init__(self, fail=False):
            self.fail = fail

        async def fetchval(self, sql, *args):
            if self.fail:
                raise RuntimeError("down")
            assert sql == psa_cache.PURGE_SQL
            return 3

    async def admin(connection):
        return {}
    monkeypatch.setattr(catalogue_maintenance, "receipt", receipt)
    monkeypatch.setattr(psa_cache, "require_platform_admin", admin)
    for fail, expected in ((False, ("COMPLETE", 3)), (True, ("FAILED", None))):
        @asynccontextmanager
        async def open_(pool, actor, request_id, _fail=fail):
            yield Purge(_fail)
        monkeypatch.setattr(psa_cache, "user_connection", open_)
        asyncio.run(psa_cache.purge_pass(None, uuid4()))
        job, status, report = receipts[-1]
        assert (job, status, report.get("deleted")) == ("PSA_CACHE_PURGE", *expected)
    assert psa_cache.INTERVAL_SECONDS == 86400
    loop = (ROOT / "backend/app/catalogue_maintenance.py").read_text(encoding="utf-8")
    assert "psa_cache_purge_pass(pool" in loop and "next_psa_cache_purge = loop_time + PSA_CACHE_PURGE_SECONDS" in loop


def test_nothing_from_psa_reaches_scanner_bench_training_or_matching():
    users = sorted(p.name for p in (ROOT / "backend/app").rglob("*.py")
                   if re.search(r"grader_cert_cache|get_grader_cert_cache|grader_cert_check", p.read_text(encoding="utf-8"))
                   and p.name not in {"grader_cert_check.py", "psa_cache.py"})
    # 12 Dec 2026 (Fable's ruling from PSA's terms, via the lead): slab look-ups/intake (psa_developer_lookup) and
    # showing PSA's slab picture through our own route (slab_official_picture) may read it; still nothing for the
    # scanner's reading, the bench, training or picture matching.
    assert users == ["main.py", "psa_developer_lookup.py", "slab_official_picture.py"], users
