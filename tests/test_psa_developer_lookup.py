"""PSA slab look-ups and intake through PSA's developer API (12 Dec 2026), from the probe's answer shape."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import grader_cert_check as gcc
from app import psa_developer_lookup as pdl
from app.grading_certificates import CertificateLookupStatus, CertificateProviderUpstreamError

ROOT = Path(__file__).resolve().parents[1]
CERT = "113437109"
PICTURES = [
    {"imageSide": "Front", "imageSize": "Original", "imageType": "SlabImage", "imageUrl": "https://img.psa.example/f-o.jpg"},
    {"imageSide": "Front", "imageSize": "Medium", "imageType": "SlabImage", "imageUrl": "https://img.psa.example/f-m.jpg"},
    {"imageSide": "Back", "imageSize": "Small", "imageType": "SlabImage", "imageUrl": "https://img.psa.example/b-s.jpg"},
    {"imageSide": "Front", "imageSize": "Large", "imageType": "SlabImage", "imageUrl": "http://insecure.example/x.jpg"},
]
DOCUMENT = {"number": CERT, "issuerName": "PSA", "status": "Valid", "flags": {"valid": True}, "gradeValue": 10,
            "gradeShortDescription": "GEM MT", "gradeLongDescription": "GEM MINT",
            "specDetails": {"id": 1, "type": "Card", "variety": "ART RARE", "itemNumber": "078",
                            "description": "2024 POKEMON SV5a JP CRIMSON HAZE EEVEE ART RARE",
                            "subjectDetails": [{"name": "EEVEE"}],
                            "categoryDetails": {"setName": "POKEMON JAPANESE SV5a-CRIMSON HAZE", "yearIssued": "2024"}},
            "imageDetails": PICTURES}


def test_the_record_comes_from_the_probes_shape():
    fields = pdl.record_fields(CERT, DOCUMENT)
    assert fields["valid"] is True and fields["subject"] == "EEVEE" and fields["card_number"] == "078"
    assert fields["grade"] == "10" and fields["grade_description"] == "GEM MINT" and fields["year"] == "2024"
    # A display size first (medium before original), https only, and each side its own.
    assert fields["front_image_url"] == "https://img.psa.example/f-m.jpg"
    assert fields["back_image_url"] == "https://img.psa.example/b-s.jpg"
    result = pdl.to_result(CERT, fields)
    assert result.verified and result.status is CertificateLookupStatus.VERIFIED and result.source == pdl.SOURCE
    assert result.provider.value == "PSA" and result.subject == "EEVEE" and result.grade == "10"


def test_not_valid_or_another_number_is_not_verified_and_carries_no_picture():
    assert pdl.record_fields(CERT, {**DOCUMENT, "flags": {"valid": False}})["valid"] is False
    assert pdl.record_fields(CERT, {**DOCUMENT, "number": "999"})["valid"] is False
    unverified = pdl.to_result(CERT, pdl.record_fields(CERT, {**DOCUMENT, "flags": {}}))
    assert unverified.verified is False and unverified.front_image_url is None
    assert pdl.to_result(CERT, None).status is CertificateLookupStatus.NOT_FOUND
    assert pdl.pick_picture("not a list", "front") is None


class Ledger:
    def __init__(self, cached=None, reserve=7):
        self.cached, self.reserve, self.calls = cached, reserve, []

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        if sql == gcc.CACHE_GET_SQL:
            return self.cached
        if sql == gcc.RESERVE_SQL:
            return self.reserve
        return True


def wire(monkeypatch, ledger, *, cache=True, answer=(200, DOCUMENT, 120)):
    settings = {"hash_key": b"k" * 16, "limit": 25, "cache": cache, "cache_days": 60, "sections_param": "sections"}
    monkeypatch.setattr(gcc, "config", lambda: settings)

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield ledger

    async def owner(connection):
        return {"id": uuid4()}

    called = []

    async def call(cfg, certificate, *, sections=None):
        called.append((certificate, sections))
        return answer

    monkeypatch.setattr(gcc, "user_connection", connect)
    monkeypatch.setattr(gcc, "current_owner", owner)
    monkeypatch.setattr(gcc, "_call", call)
    return called


def test_a_look_up_needs_an_allowance(monkeypatch):
    pdl._allowance.set(None)
    wire(monkeypatch, Ledger())
    with pytest.raises(CertificateProviderUpstreamError) as refused:
        asyncio.run(pdl.lookup(CERT))
    assert str(refused.value) == "PSA check not available"


def test_one_call_against_the_cap_with_imaging_and_the_record_kept_60_days(monkeypatch):
    ledger = Ledger()
    called = wire(monkeypatch, ledger)

    async def run():
        pdl.allow(None, uuid4(), "r", "SELLER_ADD")
        return await pdl.lookup(CERT)

    result = asyncio.run(run())
    assert result.verified and called == [(CERT, "imaging")]
    reserve = next(args for sql, args in ledger.calls if sql == gcc.RESERVE_SQL)
    assert reserve[0] == "PSA" and reserve[1] == 25 and reserve[2] == "SELLER_ADD"
    put = next(args for sql, args in ledger.calls if sql == gcc.CACHE_PUT_SQL)
    assert json.loads(put[2])["record"]["subject"] == "EEVEE" and put[3] == 60


def test_a_cached_record_spends_no_call(monkeypatch):
    ledger = Ledger(cached=json.dumps({"record": pdl.record_fields(CERT, DOCUMENT)}))
    called = wire(monkeypatch, ledger)

    async def run():
        pdl.allow(None, uuid4(), "r", "SCAN")
        return await pdl.lookup(CERT)

    assert asyncio.run(run()).verified and called == []
    assert not any(sql == gcc.RESERVE_SQL for sql, _ in ledger.calls)


@pytest.mark.parametrize("reserve, answer, message", [
    (None, (200, DOCUMENT, 1), gcc.LIMIT_MESSAGE),
    (7, (403, None, 1), "PSA check not available"),
    (7, (500, None, 1), "PSA check not available"),
])
def test_the_limit_and_refusals_say_so_plainly(monkeypatch, reserve, answer, message):
    wire(monkeypatch, Ledger(reserve=reserve), answer=answer)

    async def run():
        pdl.allow(None, uuid4(), "r", "SCAN")
        return await pdl.lookup(CERT)

    with pytest.raises(CertificateProviderUpstreamError) as error:
        asyncio.run(run())
    assert str(error.value) == message


def test_not_found_is_a_record_not_an_error(monkeypatch):
    wire(monkeypatch, Ledger(), answer=(404, None, 1))

    async def run():
        pdl.allow(None, uuid4(), "r", "SCAN")
        return await pdl.lookup(CERT)

    assert asyncio.run(run()).status is CertificateLookupStatus.NOT_FOUND


def test_wired_into_every_psa_look_up_and_never_a_listing_picture_yet():
    certs = (ROOT / "backend/app/grading_certificates.py").read_text(encoding="utf-8")
    assert "if psa_developer_lookup.active():\n            return await psa_developer_lookup.lookup(certificate)" \
        in certs.replace("\r\n", "\n")
    assert certs.count("psa_developer_lookup.allow_request(") == 3  # /lookup, /lookup-by-certificate, /scan
    assert 'raise CertificateProviderUpstreamError("PSA check not available", "PSA_AUTH_FAILED")' in certs
    assert 'detail=str(exc) or "Grading certificate provider is unavailable"' in certs
    intake = (ROOT / "backend/app/owner_portal_api.py").read_text(encoding="utf-8")
    assert 'psa_developer_lookup.allow_request(request, user, "SELLER_ADD")' in intake
    from app import slab_official_photo
    record = SimpleNamespace(source=pdl.SOURCE, front_image_url="https://img.psa.example/f-m.jpg")
    saved = asyncio.run(slab_official_photo.save_official_slab_photo(
        None, owner_id=None, inventory_id=None, user_id=None, record=record, card_name="Eevee", card_number="078",
        grade="10"))
    assert saved == {"saved": False, "reason": "PSA_LISTING_PICTURES_NOT_YET", "media_ids": []}


def test_psa_pictures_show_only_from_the_developer_record():
    from app import slab_official_picture as sp
    developer = SimpleNamespace(verified=True, provider=SimpleNamespace(value="PSA"), source=pdl.SOURCE,
                                certificate_number=CERT, front_image_url="https://img.psa.example/f-m.jpg")
    assert sp.picture_url(developer) == "https://img.psa.example/f-m.jpg"
    old = SimpleNamespace(**{**developer.__dict__, "source": "PSA_PUBLIC_API"})
    assert sp.picture_url(old) is None
    source = (ROOT / "backend/app/slab_official_picture.py").read_text(encoding="utf-8")
    assert 'PSA pictures need the PSA look-up and its 60-day cache switched on' in source


def test_the_item_page_says_verified_and_shows_the_graders_picture_when_available():
    from app.owner_inventory import DETAIL_SQL
    assert "to_jsonb(i)->'source_record'->'slab_verification' as slab_verification" in DETAIL_SQL
    page = (ROOT / "backend/app/static/owner-inventory.js").read_text(encoding="utf-8")
    assert 'slabCheck?.basis === "CERTIFICATE_LOOKUP"' in page and "look-up · grade ${item.grade} matches" in page
    assert "/api/v1/grading-certificates/official-picture?provider=" in page and "graderPicture(item, content);" in page
    assert "box.hidden = true" in page          # hidden until a real picture loads (switched off: 404, stays hidden)
