"""Posting rules decided by the owner on 29 Nov 2026 (plan 16, decisions 3 and 4).

* Post within **2 working days** of the sale (weekends and England & Wales
  bank holidays do not count).
* **Tracked postage always**; **Royal Mail Special Delivery** when the card
  sold for **more than £75** (Royal Mail Tracked cover stops at £75).
* With no carrier delivery update, treat a card as **delivered 5 days after
  it was posted**, unless the carrier reported a problem.

Owner decision 30 Dec 2026 (``TCG_UNTRACKED_POSTAGE_ENABLED``, default off): a
UK buyer of an order under £10 may choose untracked 2nd Class at checkout.
``buyer_chose_untracked`` is the only way to that service; anything unclear
falls back to the rule above.

Pure functions; no database or network access.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping

POSTING_WORKING_DAYS = 2
SPECIAL_DELIVERY_OVER_MINOR = 7_500
ASSUMED_DELIVERY_DAYS = 5

TRACKED = "ROYAL_MAIL_TRACKED"
SPECIAL_DELIVERY = "ROYAL_MAIL_SPECIAL_DELIVERY"
UNTRACKED = "ROYAL_MAIL_2ND_LARGE_LETTER_UNTRACKED"
SERVICE_LABELS = {
    TRACKED: "Royal Mail Tracked",
    SPECIAL_DELIVERY: "Royal Mail Special Delivery",
    UNTRACKED: "Royal Mail 2nd Class Large Letter (untracked)",
}

# The exact name of the Shopify delivery option. Shopify copies it to the
# order's shipping line title, which is stored with the paid order. The rate in
# Shopify must be named exactly this, character for character.
UNTRACKED_OPTION_TITLE = "Royal Mail 2nd Class Large Letter, untracked (2 to 3 working days)"
UNTRACKED_ORDER_UNDER_MINOR = 1_000
UNTRACKED_INSTRUCTION = (
    "The buyer chose untracked postage. Use a Royal Mail 2nd Class Large Letter stamp. No label is sent for this "
    "order and there is no tracking number to enter. Post the card, then tap Mark as posted."
)

# England & Wales bank holidays (gov.uk). Extend each year.
BANK_HOLIDAYS = frozenset({
    date(2026, 12, 25), date(2026, 12, 28),
    date(2027, 1, 1), date(2027, 3, 26), date(2027, 3, 29), date(2027, 5, 3),
    date(2027, 5, 31), date(2027, 8, 30), date(2027, 12, 27), date(2027, 12, 28),
})

# Carrier states that mean something went wrong: never assume delivery.
CARRIER_PROBLEM_STATUSES = frozenset({
    "ATTEMPTED_DELIVERY", "NOT_DELIVERED", "FAILURE", "DELAYED", "CANCELED",
    "LABEL_VOIDED", "READY_FOR_PICKUP",
})


def is_working_day(day: date) -> bool:
    return day.weekday() < 5 and day not in BANK_HOLIDAYS


def post_by(sold_at: datetime) -> date:
    """The last day to post: 2 working days after the sale's (UK) date."""

    day = sold_at.astimezone(timezone.utc).date()
    remaining = POSTING_WORKING_DAYS
    while remaining:
        day += timedelta(days=1)
        if is_working_day(day):
            remaining -= 1
    return day


def required_service(sale_price_minor: int | None) -> str:
    return SPECIAL_DELIVERY if int(sale_price_minor or 0) > SPECIAL_DELIVERY_OVER_MINOR else TRACKED


def _pence(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def buyer_chose_untracked(evidence: Mapping[str, Any]) -> bool:
    """True only when the stored paid-order record proves the untracked option applies.

    ``evidence``: ``delivery_service`` (title of the order's only shipping
    line), ``evidence_status``, ``destination_country``,
    ``qualifying_merchandise_minor`` (goods after discounts, without postage)
    and ``card_sale_minors`` (every card on the order, whoever owns it). The
    cards must add up to the recorded goods total, so a record that disagrees
    with itself, or a partly hidden order, stays tracked.
    """

    total, cards = evidence.get("qualifying_merchandise_minor"), evidence.get("card_sale_minors")
    if not _pence(total) or not isinstance(cards, (list, tuple)) or not cards or not all(map(_pence, cards)):
        return False
    return (
        evidence.get("evidence_status") == "VERIFIED_SHIPPING_LINES"
        and evidence.get("delivery_service") == UNTRACKED_OPTION_TITLE
        and evidence.get("destination_country") == "GB"
        and total < UNTRACKED_ORDER_UNDER_MINOR
        and sum(cards) == total
        and max(cards) <= SPECIAL_DELIVERY_OVER_MINOR
    )


def is_untracked_post(row: Mapping[str, Any]) -> bool:
    """Whether one sold line goes (or went) untracked.

    ``untracked_postage`` is set by the caller from ``untracked_postage.py``. A
    card already posted that way keeps it on its own record (``carrier``), so it
    still reads correctly if the switch is turned off. A tracking number wins.
    """

    if row.get("tracking_number"):
        return False
    return bool(row.get("untracked_postage")) or row.get("carrier") == SERVICE_LABELS[UNTRACKED]


def may_assume_delivered(posted_at: datetime, now: datetime, carrier_status: str | None) -> bool:
    """True once 5 days have passed since posting and the carrier reported no problem."""

    if carrier_status in CARRIER_PROBLEM_STATUSES or carrier_status == "DELIVERED":
        return False
    return now - posted_at >= timedelta(days=ASSUMED_DELIVERY_DAYS)
