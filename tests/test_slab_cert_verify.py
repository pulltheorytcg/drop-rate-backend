"""Option A (owner, 11 Dec 2026): a PSA/ACE record agreeing on certificate, card and grade verifies a seller's slab.

Behind TCG_SLAB_CERT_VERIFIES_ENABLED (off). A mismatch, a failed look-up and every other grader stay with the
founder check."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import slab_cert_verify as sv

ROOT = Path(__file__).resolve().parents[1]
CARD = {"name": "Charizard ex", "card_number": "223/193"}


def record(**changes):
    base = dict(verified=True, certificate_number="12345678", card_number="223", subject="CHARIZARD EX",
                grade="10", provider=SimpleNamespace(value="PSA"), status=SimpleNamespace(value="VERIFIED"))
    base.update(changes)
    return SimpleNamespace(**base)


def decide(result, company="PSA", grade="10", cert="12345678", card=None):
    return sv.decide(result, grading_company=company, grade=grade, certificate_number=cert, catalogue=card or CARD)


def test_a_record_that_agrees_on_certificate_card_and_grade_verifies():
    # The record's card number "223" vs the catalogue "223/193": the number must match exactly once normalised.
    assert decide(record(card_number="223/193")) == (True, "CERTIFICATE_AGREES")
    assert decide(record(card_number="223/193"), company="ace") == (True, "CERTIFICATE_AGREES")


@pytest.mark.parametrize("result, kwargs, reason", [
    (record(card_number="223/193"), {"company": "BGS"}, "FOUNDER_CHECK_GRADER"),
    (record(card_number="223/193"), {"company": "CGC"}, "FOUNDER_CHECK_GRADER"),
    (record(card_number="223/193"), {"company": "TAG"}, "FOUNDER_CHECK_GRADER"),
    (None, {}, "LOOKUP_UNAVAILABLE"),
    (record(card_number="223/193", verified=False), {}, "RECORD_NOT_VERIFIED"),
    (record(card_number="223/193", certificate_number="99999999"), {}, "CERTIFICATE_MISMATCH"),
    (record(card_number="223"), {}, "CARD_NUMBER_MISMATCH"),
    (record(card_number=None), {}, "CARD_NUMBER_MISMATCH"),
    (record(card_number="223/193", subject="PIKACHU"), {}, "CARD_NAME_MISMATCH"),
    (record(card_number="223/193", grade="9"), {}, "GRADE_MISMATCH"),
    (record(card_number="223/193", grade=None), {}, "GRADE_MISMATCH"),
])
def test_anything_else_goes_to_the_founder_check(result, kwargs, reason):
    assert decide(result, **kwargs) == (False, reason)


def test_a_record_without_a_name_relies_on_the_number():
    assert decide(record(card_number="223/193", subject=None)) == (True, "CERTIFICATE_AGREES")


def test_apply_marks_verified_with_the_basis_only_from_not_reviewed_psa_or_ace():
    sql = " ".join(sv.APPLY_SQL.split())
    assert "condition_review_status = 'VERIFIED_GRADED'" in sql and "condition_verified_by_user_id = $3" in sql
    assert "where id = $1 and owner_id = $2 and condition_review_status = 'NOT_REVIEWED'" in sql
    assert "in ('PSA', 'ACE')" in sql
    calls = []

    class Connection:
        async def fetchrow(self, query, *args):
            calls.append((query, args))
            return {"id": args[0]}

    item, owner, user = uuid4(), uuid4(), uuid4()
    asyncio.run(sv.apply(Connection(), inventory_id=item, owner_id=owner, user_id=user, result=record()))
    [(query, args)] = calls
    assert args[:3] == (item, owner, user)
    basis = json.loads(args[3])
    assert basis["basis"] == "CERTIFICATE_LOOKUP" and basis["provider"] == "PSA" and basis["record_status"] == "VERIFIED"


def test_off_by_default_and_wired_into_slab_intake(monkeypatch):
    monkeypatch.delenv("TCG_SLAB_CERT_VERIFIES_ENABLED", raising=False)
    assert sv.enabled() is False
    for value, on in (("true", True), (" ON ", True), ("1", True), ("maybe", False), ("false", False)):
        monkeypatch.setenv("TCG_SLAB_CERT_VERIFIES_ENABLED", value)
        assert sv.enabled() is on, value
    assert sv.enabled(SimpleNamespace()) is False
    assert sv.enabled(SimpleNamespace(slab_cert_verifies_enabled=True)) is True
    settings = (ROOT / "backend/app/settings.py").read_text(encoding="utf-8")
    assert 'slab_cert_verifies_enabled=_failsafe_boolean("TCG_SLAB_CERT_VERIFIES_ENABLED", False)' in settings
    intake = (ROOT / "backend/app/owner_portal_api.py").read_text(encoding="utf-8")
    assert "if slab_cert_verify.enabled():" in intake
    assert '"requires_drop_rate_review": not slab_verification["verified"]' in intake
    assert 'response["slab_verification"] = slab_verification' in intake
