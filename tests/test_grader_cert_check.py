"""PSA certificate check (8 Dec 2026): on demand, shown, never stored; content-free call log; daily cap.

Fixtures are synthetic: the address, header and field names here are made up, as the real ones live
only in Railway variables."""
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

ROOT = Path(__file__).resolve().parents[1]
SENTINEL = "SENTINEL-GRADER-DATA-7731"
OWNER = uuid4()
ENV = {"TCG_PSA_DEVELOPER_ENABLED": "true", "TCG_PSA_DEVELOPER_API_URL": "https://grader.example.test/c/{certificate}",
       "TCG_PSA_DEVELOPER_KEY_HEADER": "x-test-key", "TCG_PSA_DEVELOPER_API_KEY": "test-key-not-real",
       "TCG_PSA_DEVELOPER_DISPLAY_FIELDS": json.dumps({"Grade": "g.value", "Card": "card.title"}),
       "TCG_PSA_DEVELOPER_PROBE_KEYS": "pictures,card", "TCG_PSA_LOG_HASH_KEY": "0123456789abcdef0123"}


class Connection:
    def __init__(self, store, reserve=True):
        self.store, self.reserve = store, reserve

    async def fetchrow(self, sql, *args):
        return {"id": OWNER}

    async def fetchval(self, sql, *args):
        self.store.append((sql, args))
        if sql == gc.RESERVE_SQL:
            return uuid4() if self.reserve else None
        if sql == gc.CONFIRM_SQL:
            return uuid4()
        return True


class Response:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def json(self):
        return self.body


class Http:
    def __init__(self, response):
        self.response, self.calls = response, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers):
        self.calls.append((url, headers))
        return self.response


def setup(monkeypatch, response, reserve=True, env=ENV):
    store = []
    for name in list(ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    @asynccontextmanager
    async def open_(pool, user_id, request_id, **kwargs):
        yield Connection(store, reserve)

    async def owner(connection):
        return {"id": OWNER}
    http = Http(response)
    monkeypatch.setattr(gc, "user_connection", open_)
    monkeypatch.setattr(gc, "current_owner", owner)
    monkeypatch.setattr(gc, "http_client", lambda: http)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))
    return store, http, request


def check(request, cert="12345678"):
    return asyncio.run(gc.check_psa_certificate(gc.CertificateCheck(certificate_number=cert), request,
                                                SimpleNamespace(user_id=uuid4())))


GOOD = {"g": {"value": f"10 {SENTINEL}"}, "card": {"title": f"Card {SENTINEL}"}, "other": SENTINEL,
        "pictures": [f"https://img.example/{SENTINEL}.jpg"]}


def test_off_by_default_and_unset_up_means_no_call(monkeypatch):
    store, http, request = setup(monkeypatch, Response(200, GOOD), env={})
    with pytest.raises(HTTPException) as off:
        check(request)
    assert off.value.status_code == 404 and http.calls == [] and store == []
    store, http, request = setup(monkeypatch, Response(200, GOOD), env={"TCG_PSA_DEVELOPER_ENABLED": "true"})
    with pytest.raises(HTTPException) as unset:
        check(request)
    assert unset.value.status_code == 503 and http.calls == []
    store, http, request = setup(monkeypatch, Response(200, GOOD), env={**ENV, "TCG_PSA_DEVELOPER_ENABLED": "maybe"})
    with pytest.raises(HTTPException):
        check(request)
    assert http.calls == [], "an unreadable switch keeps the safe default (off)"


def test_shows_only_the_configured_fields_and_stores_and_logs_none_of_them(monkeypatch, caplog):
    store, http, request = setup(monkeypatch, Response(200, GOOD))
    with caplog.at_level("INFO"):
        response = check(request)
    body = json.loads(response.body)
    assert body["status"] == "OK" and response.headers["cache-control"] == "no-store"
    assert body["fields"] == [{"label": "Grade", "value": f"10 {SENTINEL}"}, {"label": "Card", "value": f"Card {SENTINEL}"}]
    assert body["cert_page_url"] == "https://www.psacard.com/cert/12345678"
    # Nothing from the response reaches the database or the logs.
    assert SENTINEL not in json.dumps([[str(a) for a in args] for _, args in store])
    assert SENTINEL not in caplog.text
    # Only whether a probe key was present is logged.
    assert '"pictures": true' in caplog.text
    # The call: one GET, the key in the configured header, the number in the configured address.
    assert http.calls == [("https://grader.example.test/c/12345678", {"x-test-key": "test-key-not-real",
                                                                      "Accept": "application/json"})]
    reserve = next(args for sql, args in store if sql == gc.RESERVE_SQL)
    assert reserve[0] == "PSA" and reserve[1] == 25 and reserve[2] == "SELLER_ADD"
    assert re.fullmatch(r"[0-9a-f]{64}", reserve[3]) and "12345678" not in reserve[3], "an HMAC, never the number"
    finish = next(args for sql, args in store if sql == gc.FINISH_SQL)
    assert finish[1:3] == (200, "OK")


def test_the_day_used_up_means_no_call_and_a_clear_message(monkeypatch):
    store, http, request = setup(monkeypatch, Response(200, GOOD), reserve=False)
    response = check(request)
    assert response.status_code == 429 and json.loads(response.body)["message"] == gc.LIMIT_MESSAGE
    assert http.calls == []


@pytest.mark.parametrize("status, outcome, code", [(404, "NOT_FOUND", 404), (429, "LIMIT", 429),
                                                   (403, "REFUSED", 503), (500, "ERROR", 503)])
def test_failures_are_recorded_once_and_never_retried(monkeypatch, status, outcome, code):
    store, http, request = setup(monkeypatch, Response(status, {"x": SENTINEL}))
    response = check(request)
    assert response.status_code == code and len(http.calls) == 1
    assert next(args for sql, args in store if sql == gc.FINISH_SQL)[1:3] == (status, outcome)
    assert SENTINEL not in response.body.decode()


def test_a_bad_certificate_number_is_refused_before_anything(monkeypatch):
    store, http, request = setup(monkeypatch, Response(200, GOOD))
    with pytest.raises(HTTPException) as bad:
        check(request, "12ab567")
    assert bad.value.status_code == 422 and store == [] and http.calls == []


def test_the_seller_confirmation_stores_only_the_sellers_own_words(monkeypatch):
    store, http, request = setup(monkeypatch, Response(200, GOOD))
    out = asyncio.run(gc.confirm_psa_certificate(
        gc.SellerConfirmation(inventory_id=uuid4(), certificate_number="1234 5678", grade="10"), request,
        SimpleNamespace(user_id=uuid4())))
    assert out["status"] == "CONFIRMED" and http.calls == []
    (sql, args), = [(s, a) for s, a in store if s == gc.CONFIRM_SQL]
    record = json.loads(args[3])
    assert set(record) == {"provider", "certificate_number", "grade", "seller_confirmed", "confirmed_by", "confirmed_at"}
    assert record["certificate_number"] == "12345678" and record["grade"] == "10"
    assert "upper(btrim(coalesce(grading_company, ''))) = 'PSA'" in gc.CONFIRM_SQL and "owner_id = $2" in gc.CONFIRM_SQL


def test_nothing_about_the_graders_api_is_in_the_public_code():
    source = (ROOT / "backend/app/grader_cert_check.py").read_text(encoding="utf-8")
    urls = set(re.findall(r"https?://[^\s\"']+", source))
    assert urls == {"https://www.psacard.com/cert/"}, urls  # the public cert page only
    # The header name and the fields shown come from variables too: no header literal in the code.
    assert not re.search(r"headers=\{\s*[\"']", source)


def test_no_scanner_training_or_matching_code_uses_the_check():
    users = sorted(p.name for p in (ROOT / "backend/app").rglob("*.py")
                   if "grader_cert_check" in p.read_text(encoding="utf-8") and p.name != "grader_cert_check.py")
    # 12 Dec 2026 (Fable's ruling via the lead): slab look-ups/intake and showing PSA's slab picture through our own
    # route may use it; still nothing for the scanner's reading, training or picture matching.
    assert users == ["main.py", "psa_developer_lookup.py", "slab_official_picture.py"], users


def test_the_call_log_holds_no_grader_data_and_counts_the_pacific_day():
    sql = (ROOT / "database/migrations/20261209050000_grader_api_call_log.sql").read_text(encoding="utf-8")
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    columns = re.search(r"create table tcg\.grader_api_calls \((.*?)\n\);", body, re.S).group(1)
    names = [line.split()[0] for line in columns.strip().splitlines() if line.strip() and not line.strip().startswith("check")]
    assert names == ["id", "provider", "called_at", "pacific_day", "user_id", "owner_id", "inventory_id",
                     "purpose", "cert_hmac", "http_status", "outcome", "duration_ms"]
    assert "at time zone 'America/Los_Angeles'" in body and "pg_advisory_xact_lock" in body
    assert "if v_used >= p_limit then\n        return null;" in body
    assert "enable row level security" in body and "grant execute on function tcg.reserve_grader_call" in body
