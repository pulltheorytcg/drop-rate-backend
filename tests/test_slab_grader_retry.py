"""No silent dead end for a slab's grader photo (owner direction, 5 Dec 2026)."""
from __future__ import annotations

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import slab_grader_retry as retry

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)


def _row(grader="PSA", certificate="113437109", state=None, **changes):
    row = {"id": "inv-1", "inventory_code": "INV-1", "grader": grader, "certificate": certificate, "grade": "10",
           "created_at": NOW - timedelta(days=1), "name": "Eevee", "card_number": "078/066",
           "check_state": state, "has_grader_photo": False, "has_own_photos": False}
    row.update(changes)
    return row


def test_psa_and_ace_are_retried_once_a_day_for_seven_days_only():
    assert retry.retry_due(_row(), NOW)                                                     # never checked
    recent = {"first_at": (NOW - timedelta(days=2)).isoformat(), "last_at": (NOW - timedelta(hours=5)).isoformat()}
    assert not retry.retry_due(_row(state=recent), NOW)                                     # checked 5 h ago
    day_old = dict(recent, last_at=(NOW - timedelta(hours=21)).isoformat(), outcome="NO_RECORD")
    assert retry.retry_due(_row(state=day_old), NOW)
    expired = dict(day_old, first_at=(NOW - timedelta(days=8)).isoformat())
    assert not retry.retry_due(_row(state=expired), NOW)                                    # 7 days are over
    assert not retry.retry_due(_row(state=dict(day_old, outcome="MATCH")), NOW)
    assert not retry.retry_due(_row(has_grader_photo=True), NOW)
    assert retry.retry_due(_row(grader="ACE", certificate="590532"), NOW)
    for grader in ("BGS", "BVG", "BCCG", "CGC", "TAG"):
        assert not retry.retry_due(_row(grader=grader), NOW)                                # never looked up
        assert retry.static_outcome(_row(grader=grader)) == "MANUAL_ONLY"
    assert retry.static_outcome(_row(certificate="12")) == "NO_CERTIFICATE"


def test_each_outcome_is_recorded_with_its_reason_and_the_founders_alert_lists_them():
    state = retry.next_state(None, "PSA_AUTH_FAILED", NOW, looked_up=True)
    assert state == {"outcome": "PSA_AUTH_FAILED", "reason": "PSA refused the API token", "attempts": 1,
                     "first_at": NOW.isoformat(), "last_at": NOW.isoformat(),
                     "retry_until": (NOW + timedelta(days=7)).isoformat()}
    again = retry.next_state(state, "NO_RECORD", NOW + timedelta(days=1), looked_up=True)
    assert again["attempts"] == 2 and again["first_at"] == NOW.isoformat()
    title, detail = retry.alert_text(Counter({"PSA_AUTH_FAILED": 6, "MANUAL_ONLY": 1}))
    assert title == "Slabs that need a grader photo: 7"
    assert "PSA refused the API token: 6" in detail and "checked by hand (Beckett, TAG, CGC): 1" in detail


def test_a_run_looks_up_due_slabs_records_outcomes_and_keeps_one_alert(monkeypatch):
    import app.db as db
    import app.access_control as access
    import app.channel_alerts as alerts
    import app.action_required as action
    import app.grading_certificates as grading

    rows = [_row(id="psa-1"), _row(id="psa-2", certificate="152886256", name="Swinub"),
            _row(id="bgs-1", grader="BGS", certificate="0018479833"),
            _row(id="ace-done", grader="ACE", certificate="590532", has_grader_photo=True)]
    executed, alerts_written, lookups = [], [], []

    class Connection:
        async def fetch(self, sql, *args):
            return rows

        async def execute(self, sql, *args):
            executed.append((args[0], json.loads(args[1])["outcome"]))

    @asynccontextmanager
    async def connection(pool, user, request_id, **kwargs):
        yield Connection()

    async def admin(connection):
        return None

    async def owner(connection):
        return "founders"

    async def lookup(certificate, *, failures, **kwargs):
        lookups.append(certificate)
        failures.append("PSA_RATE_LIMITED" if certificate == "113437109" else "PSA_AUTH_FAILED")
        return None, False, ["PSA"]

    async def upsert(connection, **kwargs):
        alerts_written.append(kwargs)

    monkeypatch.setattr(db, "user_connection", connection)
    monkeypatch.setattr(access, "require_platform_admin", admin)
    monkeypatch.setattr(alerts, "_admin_owner", owner)
    monkeypatch.setattr(grading, "lookup_certificate_by_number", lookup)
    monkeypatch.setattr(action, "upsert_action_required", upsert)

    class Settings:
        psa_public_api_token = "t" * 40

    report = asyncio.run(retry.run_retry(object(), "actor", now=NOW, settings=Settings()))
    # The first PSA answer was a rate limit: no more PSA calls this run.
    assert lookups == ["113437109"] and report["psa_stopped"] is True
    assert ("psa-1", "PSA_RATE_LIMITED") in executed and ("bgs-1", "MANUAL_ONLY") in executed
    assert report["needing"] == 3 and report["reasons"] == {"PSA_RATE_LIMITED": 2, "MANUAL_ONLY": 1}
    assert alerts_written[0]["title"] == "Slabs that need a grader photo: 3"
    assert alerts_written[0]["category"] == "MEDIA" and alerts_written[0]["dedupe_key"] == retry.ALERT_DEDUPE


def test_the_retry_runs_in_the_hourly_shopify_pass_and_never_stops_it():
    source = (ROOT / "backend/app/catalogue_maintenance.py").read_text(encoding="utf-8")
    assert "grader_photos=await run_slab_grader_retry(pool,actor,settings=settings)" in source
    assert "'slab_grader_photos':grader_photos" in source
    module = (ROOT / "backend/app/slab_grader_retry.py").read_text(encoding="utf-8")
    assert "except Exception as exc:  # noqa: BLE001 - never interrupts the Shopify pass" in module
    assert retry.MAX_LOOKUPS_PER_RUN <= 20 and retry.RETRY_SPACING >= timedelta(hours=20)


def test_beckett_tag_and_cgc_are_told_plainly_and_cgc_gets_its_own_page_link():
    from app.grading_certificates import GradingProvider, provider_verification_url
    assert provider_verification_url(GradingProvider.CGC, "4340250003") == \
        "https://www.cgccards.com/certlookup/4340250003/0_0/"
    js = (ROOT / "backend/app/static/scanner-flow.js").read_text(encoding="utf-8")
    assert 'const MANUAL_GRADERS = ["BGS", "BVG", "BCCG", "CGC", "TAG"];' in js
    assert "This slab's listing will need your own front and back photos of the slab." in js
