"""The grader's own picture of a verified slab through our address (12 Dec 2026, TCG_SLAB_OFFICIAL_PICTURE_ENABLED)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import slab_official_picture as sp
from app.grading_certificates import ACE_IMAGE_HOST

ROOT = Path(__file__).resolve().parents[1]
ACE_PICTURE = ACE_IMAGE_HOST + "/590532/front.jpg"


def ace(**changes):
    base = dict(verified=True, provider=SimpleNamespace(value="ACE"), certificate_number="590532",
                front_image_url=ACE_PICTURE, back_image_url=None)
    base.update(changes)
    return SimpleNamespace(**base)


def test_only_a_verified_record_with_the_graders_own_host_shows_a_picture():
    assert sp.picture_url(ace()) == ACE_PICTURE
    assert sp.picture_url(ace(verified=False)) is None
    assert sp.picture_url(ace(front_image_url="https://evil.example/x.jpg")) is None
    assert sp.picture_url(ace(front_image_url=ACE_IMAGE_HOST + ".evil.example/x.jpg")) is None
    assert sp.picture_url(ace(front_image_url=None)) is None
    assert sp.picture_url(ace(), "BACK") is None


def test_psa_needs_its_image_host_listed(monkeypatch):
    psa = ace(provider=SimpleNamespace(value="PSA"), front_image_url="https://images.psa.example/1.jpg")
    monkeypatch.delenv("TCG_PSA_IMAGE_HOSTS", raising=False)
    assert sp.picture_url(psa) is None
    monkeypatch.setenv("TCG_PSA_IMAGE_HOSTS", "https://images.psa.example, http://insecure.example")
    assert sp.picture_url(psa) == "https://images.psa.example/1.jpg"
    assert sp.allowed_hosts("PSA") == ("https://images.psa.example",)
    assert sp.allowed_hosts("BGS") == ()


def test_the_lookup_answer_carries_our_address_only_when_switched_on(monkeypatch):
    monkeypatch.delenv(sp.SWITCH, raising=False)
    assert sp.picture_path(ace()) is None
    monkeypatch.setenv(sp.SWITCH, "true")
    assert sp.picture_path(ace()) == sp.ROUTE + "?provider=ACE&certificate=590532&side=FRONT"
    assert sp.picture_path(ace(verified=False)) is None
    source = (ROOT / "backend/app/grading_certificates.py").read_text(encoding="utf-8")
    assert "official_picture = picture_path(record) if record is not None and agrees else None" in source
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(slab_official_picture_router)" in main


def test_the_route_passes_the_picture_on_and_stores_nothing(monkeypatch):
    from app import grading_certificates, slab_official_photo
    monkeypatch.setenv(sp.SWITCH, "1")

    async def owner(request, user):
        return {"id": "owner"}

    async def lookup(grader, certificate, **kwargs):
        assert (grader, certificate) == ("ACE", "590532")
        return ace()

    fetched = []

    async def download(url):
        fetched.append(url)
        return b"\xff\xd8\xff" + b"0" * 20

    monkeypatch.setattr(grading_certificates, "_require_active_owner", owner)
    monkeypatch.setattr(grading_certificates, "lookup_grading_certificate", lookup)
    monkeypatch.setattr(slab_official_photo, "_download", download)
    response = asyncio.run(sp.official_picture(SimpleNamespace(), SimpleNamespace(user_id="u"),
                                               provider="ace", certificate="590532", side="FRONT"))
    assert fetched == [ACE_PICTURE] and response.media_type == "image/jpeg"
    assert response.headers["cache-control"] == "private, max-age=86400"

    async def not_image(url):
        return b"<html>"
    monkeypatch.setattr(slab_official_photo, "_download", not_image)
    with pytest.raises(HTTPException) as bad:
        asyncio.run(sp.official_picture(SimpleNamespace(), SimpleNamespace(user_id="u"),
                                        provider="ACE", certificate="590532", side="FRONT"))
    assert bad.value.status_code == 502
    with pytest.raises(HTTPException) as other:
        asyncio.run(sp.official_picture(SimpleNamespace(), SimpleNamespace(user_id="u"),
                                        provider="BGS", certificate="590532", side="FRONT"))
    assert other.value.status_code == 404


def test_switched_off_the_route_is_404(monkeypatch):
    monkeypatch.delenv(sp.SWITCH, raising=False)
    with pytest.raises(HTTPException) as off:
        asyncio.run(sp.official_picture(SimpleNamespace(), SimpleNamespace(user_id="u"),
                                        provider="ACE", certificate="590532", side="FRONT"))
    assert off.value.status_code == 404
