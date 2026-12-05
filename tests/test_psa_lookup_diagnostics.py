"""PSA certificate look-ups say why they failed (5 Dec 2026).

After the owner set the PSA token, the founders' Check showed "No record found" for all 8 PSA slabs,
and nothing was logged. Any PSA HTTP failure was swallowed as "no record". These checks pin the fix:
each call logs PSA's status and its own two fields, refusals and limits are their own outcomes, the
token is cleaned, and PSA's documented answer shape is read. No test calls PSA (daily cap).
"""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from app import grading_certificates as grading
from app.grading_certificates import CertificateLookupStatus, CertificateProviderUpstreamError
from app.slab_grader_backfill import outcome
from test_grading_certificates import _settings

TOKEN = "psa-" + "t" * 40
CERT_ANSWER = {"PSACert": {"CertNumber": "113437109", "Year": "2024", "Brand": "POKEMON SV5a",
                           "Subject": "EEVEE", "CardNumber": "078", "CardGrade": "GEM MT 10"}}


def _client(answers, seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("authorization")))
        status, body = answers[request.url.path.rsplit("/", 2)[-2]]
        return httpx.Response(status, json=body)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _lookup(answers, token=TOKEN, seen=None):
    seen = [] if seen is None else seen
    async def run():
        async with _client(answers, seen) as client:
            return await grading.lookup_psa_certificate("113437109", token=token, client=client)
    return asyncio.run(run())


@pytest.mark.parametrize("pasted", [TOKEN, f"  {TOKEN}\n", f"Bearer {TOKEN}", f"bearer  {TOKEN} ", f'"{TOKEN}"'])
def test_the_token_is_cleaned_before_use(pasted):
    assert grading.clean_psa_token(pasted) == TOKEN
    seen = []
    _lookup({"GetByCertNumber": (200, CERT_ANSWER)}, token=pasted, seen=seen)
    assert seen[0][1] == f"bearer {TOKEN}"


def test_psas_documented_answer_shape_is_the_record():
    record = _lookup({"GetByCertNumber": (200, CERT_ANSWER)})
    assert record.status is CertificateLookupStatus.VERIFIED and record.subject == "EEVEE"
    assert record.card_number == "078" and record.grade == "GEM MT 10"
    with_fields = _lookup({"GetByCertNumber": (200, {"IsValidRequest": True, "ServerMessage": "Request successful",
                                                     **CERT_ANSWER})})
    assert with_fields.status is CertificateLookupStatus.VERIFIED
    assert _lookup({"GetByCertNumber": (200, {"IsValidRequest": True, "ServerMessage": "No data found"})}).status \
        is CertificateLookupStatus.NOT_FOUND
    assert _lookup({"GetByCertNumber": (404, {})}).status is CertificateLookupStatus.NOT_FOUND
    invalid = _lookup({"GetByCertNumber": (200, {"IsValidRequest": False, "ServerMessage": "Invalid CertNo",
                                                 **CERT_ANSWER})})
    assert invalid.status is CertificateLookupStatus.INVALID_CERTIFICATE


@pytest.mark.parametrize("status, body, code", [
    (401, {"Message": "Authorization has been denied"}, "PSA_AUTH_FAILED"),
    (403, {}, "PSA_AUTH_FAILED"),
    (429, {}, "PSA_RATE_LIMITED"),
    (200, {"IsValidRequest": False, "ServerMessage": "Daily call limit exceeded"}, "PSA_RATE_LIMITED"),
    (503, {}, "PSA_UNAVAILABLE"),
    (400, {}, "PSA_HTTP_400"),
])
def test_refusals_and_limits_are_their_own_outcome(status, body, code):
    with pytest.raises(CertificateProviderUpstreamError) as raised:
        _lookup({"GetByCertNumber": (status, body)})
    assert raised.value.code == code


def test_each_call_logs_psas_status_and_its_own_fields_only(caplog):
    caplog.set_level(logging.INFO, logger="app.grading_certificates")
    _lookup({"GetByCertNumber": (200, {"IsValidRequest": True, "ServerMessage": "Request successful", **CERT_ANSWER})})
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("PSA_CERT_LOOKUP"))
    assert line == ("PSA_CERT_LOOKUP cert=113437109 http=200 is_valid_request=True "
                    "server_message='Request successful' message='' has_psacert=True")
    assert TOKEN not in caplog.text and "EEVEE" not in caplog.text


def test_the_lookup_line_reaches_the_railway_log_and_names_psas_refusal(caplog):
    # The app sets no log level, so only WARNING and above reach the Railway log (5 Dec 2026: no line seen).
    caplog.set_level(logging.WARNING)
    with pytest.raises(CertificateProviderUpstreamError):
        _lookup({"GetByCertNumber": (401, {"Message": "Authorization has been denied for this request."})})
    record = next(r for r in caplog.records if r.getMessage().startswith("PSA_CERT_LOOKUP"))
    assert record.levelno == logging.WARNING
    assert "http=401" in record.getMessage()
    assert "message='Authorization has been denied for this request.'" in record.getMessage()
    assert TOKEN not in caplog.text and "authorization: bearer" not in caplog.text.lower()


def test_a_matching_psa_record_gets_its_images_from_the_images_call_and_failures_are_named():
    seen = []
    answers = {"GetByCertNumber": (200, CERT_ANSWER),
               "GetImagesByCertNumber": (200, [
                   {"IsFrontImage": True, "ImageURL": "https://d1htnxwo4o0jhw.cloudfront.net/cert/1/front.jpg"},
                   {"IsFrontImage": False, "ImageURL": "https://d1htnxwo4o0jhw.cloudfront.net/cert/1/back.jpg"}])}
    async def run(card_name, failures=None):
        async with _client(answers, seen) as client:
            return await grading.lookup_certificate_by_number(
                "113437109", card_number="078/066", card_name=card_name, grader="PSA",
                settings=_settings(psa_public_api_token=TOKEN), client=client, failures=failures)
    record, agrees, _ = asyncio.run(run("Eevee"))
    assert agrees and record.front_image_url.endswith("/front.jpg") and record.back_image_url.endswith("/back.jpg")
    assert [path.rsplit("/", 2)[-2] for path, _ in seen] == ["GetByCertNumber", "GetImagesByCertNumber"]
    seen.clear()
    _, agrees, _ = asyncio.run(run("Charizard"))
    assert not agrees and [path.rsplit("/", 2)[-2] for path, _ in seen] == ["GetByCertNumber"]  # no images call

    answers["GetByCertNumber"] = (401, {})
    failures = []
    assert asyncio.run(run("Eevee", failures))[0] is None and failures == ["PSA_AUTH_FAILED"]
    answers["GetByCertNumber"] = (200, {"IsValidRequest": False, "ServerMessage": "Invalid CertNo"})
    failures = []
    asyncio.run(run("Eevee", failures))
    assert failures == ["PSA_INVALID_REQUEST"]


def test_the_backfill_reports_the_failure_not_no_record():
    assert outcome(None, False, ["PSA"], "PSA", True, ["PSA_AUTH_FAILED"]) == "PSA_AUTH_FAILED"
    assert outcome(None, False, ["PSA"], "PSA", True, ["PSA_RATE_LIMITED"]) == "PSA_RATE_LIMITED"
    assert outcome(None, False, ["PSA"], "PSA", True, []) == "NO_RECORD"
    assert outcome(None, False, [], "PSA", False, []) == "NOT_CHECKED_NO_PSA_TOKEN"


def test_a_psa_number_without_its_denominator_still_matches_the_catalogue_number():
    record = _lookup({"GetByCertNumber": (200, CERT_ANSWER)})
    assert grading.certificate_agrees(record, card_number="078/066", card_name="Eevee")
    assert not grading.certificate_agrees(record, card_number="079/066", card_name="Eevee")
