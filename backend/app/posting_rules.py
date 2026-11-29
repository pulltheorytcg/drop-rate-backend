"""Posting rules decided by the owner on 29 Nov 2026 (plan 16, decisions 3 and 4).

* Post within **2 working days** of the sale (weekends and England & Wales
  bank holidays do not count).
* **Tracked postage always**; **Royal Mail Special Delivery** when the card
  sold for **more than £75** (Royal Mail Tracked cover stops at £75).
* With no carrier delivery update, treat a card as **delivered 5 days after
  it was posted**, unless the carrier reported a problem.

Pure functions; no database or network access.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

POSTING_WORKING_DAYS = 2
SPECIAL_DELIVERY_OVER_MINOR = 7_500
ASSUMED_DELIVERY_DAYS = 5

TRACKED = "ROYAL_MAIL_TRACKED"
SPECIAL_DELIVERY = "ROYAL_MAIL_SPECIAL_DELIVERY"
SERVICE_LABELS = {
    TRACKED: "Royal Mail Tracked",
    SPECIAL_DELIVERY: "Royal Mail Special Delivery",
}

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


def may_assume_delivered(posted_at: datetime, now: datetime, carrier_status: str | None) -> bool:
    """True once 5 days have passed since posting and the carrier reported no problem."""

    if carrier_status in CARRIER_PROBLEM_STATUSES or carrier_status == "DELIVERED":
        return False
    return now - posted_at >= timedelta(days=ASSUMED_DELIVERY_DAYS)
