"""Scan photos are never shown outside the scanner (owner rule, 21 Dec 2026).

Owner, 21 Dec 2026: "we should never display our own photos that get taken from
scans. NEVER. Until I confirm in the future that we can." and "The only time a
scanned photo should be seen is when somebody's scanning a card and we place it
next to what our recognition system recognises it as." Pictures elsewhere are
stock pictures or the grading company's own photo.

What a scan photo is here: a seller or founder upload (``FOUNDER_UPLOAD`` /
``CONSIGNOR_UPLOAD``) that the scanner attached to a saved copy. The scanner
names every such file ``scan-<side>.<ext>`` (static/scan-photos.js) and the
upload route records that name in ``source_reference``. An upload whose recorded
name cannot be read is treated as a scan photo too, so the rule fails closed.

This module only answers "is this a scan photo?". It never reads, changes or
deletes a photo: stored scan photos stay exactly as they are. Callers:

* approval (comic_photo_review.py): a scan photo cannot be approved and is not
  offered for review, so no APPROVED-only reader can ever pick one up;
* Founder HQ's stock grid (api.py), which also reads not-yet-approved photos;
* the shared collection selector (inventory_reference_media.py) and the listing
  picture resolver (media_resolver.py), as a second check.

The scanner's own screen is untouched: it shows the photo from the phone's
memory while the card is being scanned, never from storage.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

UPLOAD_SOURCES = frozenset({"FOUNDER_UPLOAD", "CONSIGNOR_UPLOAD"})
REFUSAL = "Scan photos are not shown or approved (owner rule, 21 Dec 2026)."


def scan_photo_sql(alias: str) -> str:
    """SQL condition, true for a scan photo. ``alias`` is a fixed table alias from our own code."""
    if not alias.isidentifier():
        raise ValueError("alias must be a plain SQL identifier")
    reference = f"coalesce({alias}.source_reference,'')"
    return (f"({alias}.source_type in ('FOUNDER_UPLOAD','CONSIGNOR_UPLOAD') and not ("
            f"{reference} ~ '\"filename\":\\s*\"[^\"]' "
            f"and {reference} !~* '\"filename\":\\s*\"scan-'))")


def _filename(reference: object) -> str | None:
    if isinstance(reference, str):
        try:
            reference = json.loads(reference)
        except ValueError:
            return None
    if not isinstance(reference, Mapping):
        return None
    name = reference.get("filename")
    return name.strip() if isinstance(name, str) and name.strip() else None


def is_scan_photo(asset: Mapping[str, Any]) -> bool:
    """True for an upload the scanner attached, or one whose origin cannot be read."""
    if str(asset.get("source_type") or "").strip() not in UPLOAD_SOURCES:
        return False
    name = _filename(asset.get("source_reference"))
    return name is None or name.lower().startswith("scan-")
