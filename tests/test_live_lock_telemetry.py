"""Overnight 6-7 Dec 2026, step 4: why the live number lock did (not) form, kept per scan."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.recognition_capture_quality import PreReadStats

OLD = {"on": True, "sent": 17, "answered": 16, "no_strip": 0, "timeouts": 0, "refused": 0}


def test_older_phones_still_send_the_old_counts():
    stats = PreReadStats(**OLD)
    assert stats.numbered is None and stats.causes is None


def test_the_new_counts_are_kept():
    stats = PreReadStats(**OLD, numbered=3, exact=1, best_agree=2, causes={"NOT_VALID_NUMBER": 9, "UNREADABLE": 4},
                         reply_ms_p50=640, first_number_ms=1800, numbers=["OP08-118", "OP08-183"])
    dumped = stats.model_dump(mode="json")
    assert dumped["best_agree"] == 2 and dumped["causes"]["NOT_VALID_NUMBER"] == 9 and dumped["numbers"][1] == "OP08-183"


@pytest.mark.parametrize("bad", [{"numbered": -1}, {"reply_ms_p50": 10**9}, {"numbers": ["x"] * 6},
                                 {"causes": {f"C{i}": 1 for i in range(9)}}, {"unknown": 1}])
def test_bad_or_oversized_counts_are_refused(bad):
    with pytest.raises(ValidationError):
        PreReadStats(**OLD, **bad)


def test_the_captured_photo_read_is_counted():
    """Overnight 7 Dec (section D): the taken photo's number band joins the vote before a lock."""
    assert PreReadStats(**OLD, from_capture=1).from_capture == 1
    with pytest.raises(ValidationError):
        PreReadStats(**OLD, from_capture=-1)

