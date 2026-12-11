"""A slab whose grader record agrees with it counts as verified (owner's choice, option A, 11 Dec 2026).

Behind TCG_SLAB_CERT_VERIFIES_ENABLED (default off). When a seller adds a graded slab, the app already looks the
certificate up with the grader (PSA through its API, ACE through its certificate page; grading_certificates.py)
and refuses a grade or card number that conflicts with the record. With this switch on, a PSA or ACE slab whose
record is VERIFIED and agrees on all three of these counts as verified without a founder:
  * the certificate number looked up is the slab's;
  * the card: the record's card number is the chosen card's number (both present), and when the record names the
    card, one of the chosen card's name words is in it;
  * the grade: the record's grade is the slab's grade.
The copy then gets condition_review_status VERIFIED_GRADED, the seller as condition_verified_by_user_id (the
database requires a user; the basis is recorded beside it) and source_record.slab_verification
{basis: CERTIFICATE_LOOKUP, provider, record status, at}. The inventory audit trigger records the change.

Anything else stays as today and goes to the founder check (condition review): a mismatch, a missing number or
grade on the record, a look-up that failed or was not configured, and every other grader (Beckett, TAG, CGC).

Residual risk (written in the plan, accepted by the owner): the look-up proves the CERTIFICATE exists and matches,
not that the slab in the seller's hand is that slab. A counterfeit case or a re-labelled slab carrying a real
certificate number would pass. The seller's own front and back photos are still required before Shopify
publishes a slab, and a certificate held in two accounts still alerts the founders.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

AUTOMATIC = ("PSA", "ACE")
STOP_WORDS = {"ex", "gx", "v", "vmax", "vstar", "the", "of", "and", "full", "art", "holo", "card"}

APPLY_SQL = """
update tcg.inventory_items
   set condition_review_status = 'VERIFIED_GRADED',
       condition_verified_at = clock_timestamp(),
       condition_verified_by_user_id = $3,
       source_record = coalesce(source_record, '{}'::jsonb) || jsonb_build_object('slab_verification', $4::jsonb),
       version = version + 1,
       updated_at = clock_timestamp()
 where id = $1 and owner_id = $2
   and condition_review_status = 'NOT_REVIEWED'
   and upper(btrim(coalesce(grading_company, ''))) in ('PSA', 'ACE')
returning *
"""


SWITCH = "TCG_SLAB_CERT_VERIFIES_ENABLED"


def enabled(settings: Any = None) -> bool:
    """The switch, off by default. Read from the environment when no settings are given, so slab intake never
    depends on the rest of the configuration loading; an unreadable value keeps it off."""
    if settings is not None:
        return bool(getattr(settings, "slab_cert_verifies_enabled", False))
    return (os.getenv(SWITCH) or "").strip().casefold() in {"1", "true", "yes", "on"}


def _digits(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(value or "")).casefold()


def _words(value: Any) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", str(value or "").casefold()) if len(w) >= 3 and w not in STOP_WORDS}


def decide(result: Any, *, grading_company: Any, grade: Any, certificate_number: Any,
           catalogue: dict[str, Any]) -> tuple[bool, str]:
    """(verified, reason). Pure: True only when the grader record agrees on certificate, card and grade."""
    company = str(grading_company or "").strip().upper()
    if company not in AUTOMATIC:
        return False, "FOUNDER_CHECK_GRADER"            # Beckett, TAG, CGC and others: founder only
    if result is None:
        return False, "LOOKUP_UNAVAILABLE"
    if not getattr(result, "verified", False):
        return False, "RECORD_NOT_VERIFIED"
    if _digits(getattr(result, "certificate_number", None)) != _digits(certificate_number) or not _digits(certificate_number):
        return False, "CERTIFICATE_MISMATCH"
    record_number, card_number = _digits(getattr(result, "card_number", None)), _digits(catalogue.get("card_number"))
    if not record_number or not card_number or record_number != card_number:
        return False, "CARD_NUMBER_MISMATCH"
    subject = getattr(result, "subject", None)
    if subject and _words(catalogue.get("name")) and not (_words(catalogue.get("name")) & _words(subject)):
        return False, "CARD_NAME_MISMATCH"
    record_grade = str(getattr(result, "grade", None) or "").strip().casefold()
    if not record_grade or record_grade != str(grade or "").strip().casefold():
        return False, "GRADE_MISMATCH"
    return True, "CERTIFICATE_AGREES"


async def apply(connection: Any, *, inventory_id: UUID, owner_id: UUID, user_id: UUID, result: Any) -> Any:
    """Mark the copy verified by its certificate. Returns the updated row, or None if it was not NOT_REVIEWED."""
    status = getattr(result, "status", None)
    provider = getattr(result, "provider", None)
    basis = {"basis": "CERTIFICATE_LOOKUP", "provider": str(getattr(provider, "value", provider) or ""),
             "record_status": getattr(status, "value", status), "at": datetime.now(timezone.utc).isoformat()}
    return await connection.fetchrow(APPLY_SQL, inventory_id, owner_id, user_id, json.dumps(basis))
