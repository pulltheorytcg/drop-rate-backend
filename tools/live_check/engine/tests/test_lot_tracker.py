import pytest

from engine.lot_tracker import GRID_H, GRID_W, Detection, LotTracker, Settings

BOX = ((0.25, 0.30), (0.75, 0.30), (0.75, 0.70), (0.25, 0.70))
SMALL = ((0.05, 0.05), (0.20, 0.05), (0.20, 0.20), (0.05, 0.20))


def frame(shade=80, box=None, box_shade=220):
    g = [shade] * (GRID_W * GRID_H)
    if box:
        xs, ys = [x for x, _ in box], [y for _, y in box]
        for y in range(int(min(ys) * GRID_H), int(max(ys) * GRID_H)):
            for x in range(int(min(xs) * GRID_W), int(max(xs) * GRID_W)):
                g[y * GRID_W + x] = box_shade
    return g


def crop(v):
    return bytes([v]) * 256


def warm(tracker, n=12, t0=0):
    for i in range(n):
        tracker.look(t0 + i * 250, frame(), [])
    return t0 + n * 250


def card(corners=BOX, cls="card_front", c=200):
    return Detection(cls, corners, 0.9, crop(c))


def test_no_send_while_warming_up():
    tr = LotTracker()
    a = tr.look(0, frame(box=BOX), [card()])
    assert not a.send and "warming up" in a.reason


def test_new_steady_card_is_sent_once():
    tr = LotTracker()
    t = warm(tr)
    first = tr.look(t, frame(box=BOX), [card()])
    assert not first.send and "first look" in first.reason
    second = tr.look(t + 250, frame(box=BOX), [card()])
    assert second.send and second.detection.corners == BOX
    third = tr.look(t + 500, frame(box=BOX), [card()])
    assert not third.send and "unchanged" in third.reason


def test_a_moving_card_is_not_sent():
    tr = LotTracker()
    t = warm(tr)
    tr.look(t, frame(box=BOX), [card()])
    moved = tuple((x + 0.05, y) for x, y in BOX)
    a = tr.look(t + 250, frame(box=moved), [card(moved)])
    assert not a.send and "moving" in a.reason


def test_a_resting_card_in_the_background_is_ignored():
    tr = LotTracker()
    t = 0
    for i in range(80):  # the card sits there from the start: memory learns it
        tr.look(t, frame(box=BOX), [card()])
        t += 250
    a = tr.look(t, frame(box=BOX), [card()])
    b = tr.look(t + 250, frame(box=BOX), [card()])
    assert not a.send and not b.send and b.reason == "only resting cards"


def test_card_backs_are_never_sent():
    tr = LotTracker()
    t = warm(tr)
    tr.look(t, frame(box=BOX), [card(cls="card_back")])
    a = tr.look(t + 250, frame(box=BOX), [card(cls="card_back")])
    assert not a.send and a.reason == "card back"


def test_largest_new_card_wins_then_nearest_centre():
    tr = LotTracker()
    t = warm(tr)
    both = frame(box=BOX)
    for i, v in enumerate(frame(box=SMALL)):
        if v != 80:
            both[i] = v
    tr.look(t, both, [card(SMALL, c=50), card(BOX)])
    a = tr.look(t + 250, both, [card(SMALL, c=50), card(BOX)])
    assert a.send and a.detection.corners == BOX


def test_a_different_card_in_the_same_place_is_sent_again():
    tr = LotTracker()
    t = warm(tr)
    tr.look(t, frame(box=BOX), [card(c=200)])
    assert tr.look(t + 250, frame(box=BOX), [card(c=200)]).send
    # same place, so it is steady at once; its picture changed, so it is sent straight away
    assert tr.look(t + 500, frame(box=BOX, box_shade=20), [card(c=30)]).send
    assert not tr.look(t + 750, frame(box=BOX, box_shade=20), [card(c=30)]).send


def test_unsure_answer_is_retried_after_3_seconds():
    tr = LotTracker()
    t = warm(tr)
    tr.look(t, frame(box=BOX), [card()])
    assert tr.look(t + 250, frame(box=BOX), [card()]).send
    tr.answered("UNSURE")
    assert not tr.look(t + 1000, frame(box=BOX), [card()]).send
    a = tr.look(t + 3300, frame(box=BOX), [card()])
    assert a.send and "retry" in a.reason
    tr.answered("ARTWORK")
    assert not tr.look(t + 7000, frame(box=BOX), [card()]).send


def test_panel_clears_after_90_seconds_with_no_new_card():
    tr = LotTracker(Settings(rest_clear_ms=2000))
    t = warm(tr)
    tr.look(t, frame(box=BOX), [card()])
    tr.look(t + 250, frame(box=BOX), [card()])
    tr.answered("ARTWORK")
    assert not tr.look(t + 1000, frame(), []).clear_panel
    assert tr.look(t + 2500, frame(), []).clear_panel
    assert not tr.look(t + 2750, frame(), []).clear_panel  # only once


def test_bad_input_is_refused():
    with pytest.raises(ValueError):
        LotTracker().look(0, [0] * 10, [])
