"""Owner slab test, 5 Dec 2026 (run ca3f9a74): ACE 590532, Nico Robin OP01-017, Premium Card Collection Film Red, 10.

The reader read the certificate, "10 GEM MINT" and the label lines "ONE PIECE FILM RED" / "PREMIUM CARD
COLLECTION" but gave grader "Unknown", so the certificate was never looked up and a Parallel library row
came first. These checks pin the fix: the certificate is looked up by number (PSA API, ACE public page),
accepted only when its number and name match, the label's edition words put the right printing first,
and our own stock is only a tie-break.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from app import grading_certificates as grading
from app import recognition_printing_order as order
from app.grading_certificates import CertificateLookupStatus, GradingProvider
from app.recognition_vision import RecognitionObservation
from app.settings import Settings
from app.slab_evidence import grade_value

ROOT = Path(__file__).resolve().parents[1]
ACE_PAGE = (ROOT / "tests/fixtures/ace_cert_590532.html").read_text(encoding="utf-8")


def _settings(**changes) -> Settings:
    from test_grading_certificates import _settings as base  # noqa: PLC0415
    return base(**changes)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _ace_page(request: httpx.Request) -> httpx.Response:
    assert str(request.url) == "https://acegrading.com/cert/590532"
    assert "Mozilla/5.0" in request.headers["user-agent"]
    return httpx.Response(200, text=ACE_PAGE)


def setup_function():
    grading._ACE_CACHE.clear()


def test_the_ace_page_gives_the_card_the_grade_the_subgrades_and_the_front_image():
    record = grading.parse_ace_certificate_page("590532", ACE_PAGE)
    assert record.provider is GradingProvider.ACE and record.status is CertificateLookupStatus.VERIFIED
    assert (record.subject, record.card_number, record.set_brand, record.language_printing) == (
        "Nico Robin", "OP01-017", "Romance Dawn", "English")
    assert record.variety == "One Piece Film Red Premium Card Collection"
    assert (record.grade, record.grade_description, record.year) == ("10", "GEM MINT", "2023")
    assert record.subgrades == {"surface": "10", "centering": "10", "edges": "10", "corners": "10"}
    assert record.front_image_url == (
        "https://collectible-images.ams3.cdn.digitaloceanspaces.com/public/collectible/590532/590532_front.webp")
    assert record.source == "ACE_PUBLIC_CERTIFICATE_PAGE" and record.verified and record.automated
    assert grade_value("ACE", record.grade) == "10"
    assert grading.parse_ace_certificate_page("590532", "<html><body>Not found</body></html>") is None


def test_an_unknown_grader_is_tried_by_certificate_and_accepted_only_when_number_and_name_match():
    async def run():
        async with _client(_ace_page) as client:
            found = await grading.lookup_certificate_by_number(
                "590532", card_number="OP01-017", card_name="Nico Robin", settings=_settings(), client=client)
            grading._ACE_CACHE.clear()
            wrong_name = await grading.lookup_certificate_by_number(
                "590532", card_number="OP01-017", card_name="Monkey.D.Luffy", settings=_settings(), client=client)
            grading._ACE_CACHE.clear()
            wrong_number = await grading.lookup_certificate_by_number(
                "590532", card_number="OP05-119", card_name="Nico Robin", settings=_settings(), client=client)
        return found, wrong_name, wrong_number
    (record, agrees, tried), wrong_name, wrong_number = asyncio.run(run())
    assert agrees is True and tried == ["ACE"] and record.subject == "Nico Robin"   # no PSA token: PSA not tried
    assert wrong_name == (None, False, ["ACE"]) and wrong_number == (None, False, ["ACE"])


def test_psa_is_tried_first_when_its_token_is_set_and_a_different_card_falls_through_to_ace():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.psacard.com":
            return httpx.Response(200, json={"IsValidRequest": True, "ServerMessage": "Request successful",
                                             "PSACert": {"CertNumber": "1234567", "Subject": "PIKACHU",
                                                         "CardNumber": "025", "CardGrade": "9"}})
        return httpx.Response(404, text="")
    async def run():
        async with _client(handler) as client:
            return await grading.lookup_certificate_by_number(
                "1234567", card_number="OP01-017", card_name="Nico Robin",
                settings=_settings(psa_public_api_token="t" * 40), client=client)
    assert asyncio.run(run()) == (None, False, ["PSA", "ACE"])


def test_ace_failures_fall_back_quietly_and_each_certificate_is_fetched_once():
    calls = []
    def slow(request):
        calls.append(request.url)
        raise httpx.ReadTimeout("slow", request=request)
    def page(request):
        calls.append(request.url)
        return _ace_page(request)
    async def run():
        async with _client(slow) as client:
            failed = await grading.lookup_ace_certificate("590532", client=client)
            manual = await grading.lookup_grading_certificate("ACE", "590532", settings=_settings(), client=client)
        async with _client(page) as client:
            first = await grading.lookup_ace_certificate("590532", client=client)
            second = await grading.lookup_ace_certificate("590532", client=client)
        return failed, manual, first, second
    failed, manual, first, second = asyncio.run(run())
    assert failed is None
    assert manual.status is CertificateLookupStatus.MANUAL_VERIFICATION_REQUIRED and not manual.verified
    assert manual.warnings == ["PROVIDER_MACHINE_ACCESS_NOT_APPROVED", "PROVIDER_LOOKUP_UNAVAILABLE"]
    assert first is second and first.subject == "Nico Robin"
    assert len(calls) == 3                                                       # 2 timeouts, then one fetch
    assert grading.ACE_TIMEOUT_S == 5.0


def test_the_stock_hint_reads_only_catalogue_ids_whose_number_agrees():
    sql = grading.STOCK_HINT_SQL
    assert "select distinct i.catalogue_id::text" in sql and "c.card_number" in sql
    assert "regexp_replace(btrim(i.certificate_number)" in sql
    assert asyncio.run(grading.stock_catalogue_hint(object(), "r", certificate="590532", grader=None,
                                                    card_number="")) == []


def _candidate(provider_id, name, score, **snapshot):
    return {"source_kind": "CATALOGUE" if snapshot.get("catalogue") else "PROVIDER", "hard_rejected": False,
            "provider_id": provider_id, "score": score, "catalogue_id": snapshot.pop("catalogue", None),
            "candidate_snapshot": {"name": name, "card_number": "OP01-017", **snapshot}}


def _observation(**changes) -> RecognitionObservation:
    base = dict(
        game="One Piece", game_confidence=0.99, language="English", language_confidence=0.99,
        name_guess="Nico Robin", name_confidence=0.99, name_english_guess="Nico Robin",
        set_name_guess="ROMANCE DAWN", set_name_confidence=0.94, card_number="OP01-017",
        card_number_confidence=0.91, cost=3, cost_confidence=0.99, power=4000, power_confidence=0.99,
        colors=["Red"], colors_confidence=0.99, attributes=[], attributes_confidence=0, traits=["Straw Hat Crew"],
        traits_confidence=0.96, effect_text="", effect_confidence=0.91, rarity_text="", rarity_confidence=0,
        card_type_text="CHARACTER", card_type_confidence=0.98, art_treatment_text="Full-art character portrait",
        art_treatment_confidence=0.96, finish_text="", finish_confidence=0,
        visible_markers=["Grading label: ONE PIECE FILM RED", "Grading label: PREMIUM CARD COLLECTION",
                         "Grading label: 10 GEM MINT"],
        ocr_lines=["ROMANCE DAWN", "NICO ROBIN", "OP01-017", "ONE PIECE FILM RED", "PREMIUM CARD COLLECTION",
                   "10", "GEM MINT", "590532"],
        image_quality="FAIR", counterfeit_concerns=[], notes=[], object_type="GRADED_CARD",
        object_type_confidence=0.99, grader="Unknown", grade="10 GEM MINT", certificate_number="590532",
        certificate_number_confidence=0.86)
    base.update(changes)
    return RecognitionObservation.model_validate(base)


def test_the_labels_edition_words_put_the_premium_collection_printing_first():
    # The run's own first four suggestions, in the order they were offered.
    parallel = _candidate("OP01-017_p2", "Nico Robin", 0.97793, art_treatment="Parallel")
    premium = _candidate("569801/OP01-017_p1", "Nico Robin (Premium Card Collection -ONE PIECE FILM RED Edition-)",
                         0.96295, catalogue="6101ebc8", set_name="One Piece Promotion Cards", variant="Foil")
    base = _candidate("OP01-017", "Nico Robin", 0.97930, art_treatment="Base")
    other = _candidate(None, "Nico Robin", 0.96276, catalogue="33a04aa1", set_name="Other Product Card",
                       variant="OP01-017_p1")
    read = _observation()
    assert order.label_edition_keys(read) == ["filmred", "premiumcardcollection"]
    ordered, flags = order.order_by_description(read, [parallel, premium, base, other])
    assert ordered[0] is premium and order.PRINTING_FROM_DESCRIPTION in flags
    # Not a slab, or a slab whose label names no edition: the edition order does nothing.
    assert order.label_edition_keys(_observation(object_type="CARD")) == []
    assert order.label_edition_keys(_observation(visible_markers=["Grading label: 10 GEM MINT"])) == []
    unchanged, changed = order.order_label_edition(_observation(visible_markers=[]), [parallel, premium])
    assert unchanged == [parallel, premium] and changed is False
