"""Enlarging a stock picture to Google's 500px minimum (owner decision 2 Dec 2026)."""
from __future__ import annotations

import io

import pytest
from PIL import Image

from app import listing_image_size as sizing


def picture(width, height, *, fmt="JPEG", mode="RGB"):
    out = io.BytesIO()
    Image.new(mode, (width, height), (200, 40, 40, 255) if mode == "RGBA" else (200, 40, 40)).save(out, format=fmt)
    return out.getvalue()


def test_a_picture_already_big_enough_is_returned_unchanged():
    data = picture(600, 838)
    plan = sizing.plan_listing_picture(data)
    assert isinstance(plan, sizing.Picture) and not plan.enlarged
    assert plan.data == data and (plan.width, plan.height) == (600, 838)


@pytest.mark.parametrize("size,expected", [
    ((251, 350), (500, 698)),   # CardTrader BT13 original
    ((313, 437), (500, 699)),   # CardTrader BT18 original
    ((470, 656), (500, 698)),   # CardTrader BT20/23/24 original
    ((260, 364), (500, 700)),   # Bandai pre-release card list image
])
def test_small_dragon_ball_pictures_are_enlarged_to_500_keeping_shape(size, expected):
    plan = sizing.plan_listing_picture(picture(*size))
    assert isinstance(plan, sizing.Picture) and plan.enlarged
    assert (plan.width, plan.height) == expected
    assert (plan.source_width, plan.source_height) == size
    assert sizing.big_enough(plan.width, plan.height)
    assert sizing.image_size(plan.data) == expected
    assert abs(plan.width / plan.height - size[0] / size[1]) < 0.005  # no stretching or cropping


def test_more_than_2x_enlargement_is_refused_and_left_alone():
    plan = sizing.plan_listing_picture(picture(180, 251))  # CardTrader "preview_" thumbnail size
    assert isinstance(plan, sizing.Refusal) and plan.code == "TOO_SMALL_TO_ENLARGE"


@pytest.mark.parametrize("data", [b"", b"not an image", picture(300, 400, fmt="GIF")])
def test_unreadable_or_unsupported_pictures_are_refused(data):
    plan = sizing.plan_listing_picture(data)
    assert isinstance(plan, sizing.Refusal) and plan.code == "UNREADABLE"


def test_transparency_is_kept_as_png():
    plan = sizing.plan_listing_picture(picture(300, 420, fmt="PNG", mode="RGBA"))
    assert plan.mime_type == "image/png" and plan.extension == "png"


def test_provenance_note_says_exactly_what_was_done():
    note = sizing.provenance_note(sizing.plan_listing_picture(picture(251, 350)))
    assert sizing.NOTE_MARKER in note and "251x350" in note and "500x698" in note
    assert "no crop, border, text or other change" in note
