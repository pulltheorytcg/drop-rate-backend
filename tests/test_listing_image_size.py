"""Enlarging a stock picture to Google's 500px minimum (owner decision 2 Dec 2026)."""
from __future__ import annotations

import io
import re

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


def test_upload_name_follows_the_source_picture_so_a_retry_can_find_it():
    small = picture(251, 350)
    first, again = sizing.plan_listing_picture(small), sizing.plan_listing_picture(small)
    other = sizing.plan_listing_picture(picture(313, 437))
    name = sizing.upload_filename(first, "Android 20 · BT13-116")
    assert name == sizing.upload_filename(again, "Android 20 · BT13-116")
    assert name != sizing.upload_filename(other, "Android 20 · BT13-116")
    assert name.endswith("-500x698.jpg") and first.source_sha256[:16] in name
    assert re.fullmatch(r"[a-z0-9][a-z0-9.-]*", name)


class Files:
    def __init__(self, rows):
        self.rows, self.staged, self.created = rows, [], []

    async def find_image_files(self, *, filename):
        return self.rows

    async def create_staged_image_upload(self, *, filename, mime_type, file_size):
        self.staged.append(filename)
        return {"url": "https://shopify-staged-uploads.storage.googleapis.com/",
                "resourceUrl": "https://shopify-staged-uploads.storage.googleapis.com/tmp/" + filename,
                "parameters": [{"name": "key", "value": filename}]}

    async def create_file_from_url(self, *, source_url, alt_text):
        self.created.append(source_url)
        return {"id": "gid://shopify/MediaImage/7", "fileStatus": "UPLOADED"}


def _found(plan, **change):
    name = sizing.upload_filename(plan, "card")
    row = {"id": "gid://shopify/MediaImage/5", "fileStatus": "READY",
           "image": {"url": f"https://cdn.shopify.com/s/files/1/{name}?v=2", "width": plan.width,
                     "height": plan.height}}
    for key, value in change.items():
        if key in {"url", "width", "height"}:
            row["image"][key] = value
        else:
            row[key] = value
    return row


@pytest.mark.asyncio
async def test_a_ready_earlier_upload_of_the_same_source_is_reused(monkeypatch):
    plan = sizing.plan_listing_picture(picture(251, 350))
    shop = Files([_found(plan)])
    row = await sizing.upload_picture(shop, plan, filename="card", alt_text="Card")
    assert row["id"] == "gid://shopify/MediaImage/5" and shop.staged == [] and shop.created == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"fileStatus": "PROCESSING"}, {"width": 251}, {"url": "https://cdn.shopify.com/x.jpg"},
                                    {"id": "gid://shopify/Video/5"}])
async def test_an_earlier_upload_that_does_not_match_exactly_is_not_reused(monkeypatch, change):
    async def no_transfer(target, picture, filename, *, seconds):
        return None

    monkeypatch.setattr(sizing, "_transfer", no_transfer)
    plan = sizing.plan_listing_picture(picture(251, 350))
    shop = Files([_found(plan, **change)])
    row = await sizing.upload_picture(shop, plan, filename="card", alt_text="Card")
    assert row["id"] == "gid://shopify/MediaImage/7" and len(shop.staged) == 1


def _mock_client(monkeypatch, handler):
    import httpx

    from app import recognition_images
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(recognition_images, "_reference_http_client", lambda: client)
    return client


@pytest.mark.asyncio
async def test_probe_reads_only_the_start_of_the_picture(monkeypatch):
    seen = []
    big = picture(600, 838, fmt="PNG")

    def handler(request):
        seen.append(request.headers.get("range"))
        return httpx_response(206, big[:sizing.PROBE_BYTES])

    _mock_client(monkeypatch, handler)
    url = "https://cardtrader.com/uploads/blueprints/image/1/probe-a.png"
    assert await sizing.probe_size(url, timeout_seconds=2) == (600, 838)
    assert seen == [f"bytes=0-{sizing.PROBE_BYTES - 1}"]
    assert sizing.known_size(url) == (600, 838)  # remembered: the next Sell makes no request


@pytest.mark.asyncio
async def test_probe_gives_up_quietly_on_untrusted_hosts_errors_and_non_pictures(monkeypatch):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx_response(200, b"<html>not a picture</html>")

    _mock_client(monkeypatch, handler)
    assert await sizing.probe_size("https://evil.example/x.png", timeout_seconds=2) is None
    assert calls == []
    assert await sizing.probe_size("https://cardtrader.com/uploads/x-not-a-picture.png", timeout_seconds=2) is None


def httpx_response(status, body):
    import httpx
    return httpx.Response(status, content=body, headers={"content-type": "image/png"})


def test_size_known_from_the_reference_picture_cache_without_a_request(monkeypatch):
    from app import recognition_images
    url = "https://cardtrader.com/uploads/blueprints/image/1/cached.jpg"
    monkeypatch.setitem(recognition_images._REFERENCE_IMAGE_BYTES_CACHE, url,
                        (10**12, recognition_images.ReferenceImagePayload("image/jpeg", picture(251, 350))))
    assert sizing.known_size(url) == (251, 350)
    assert sizing.enlargeable(251, 350) and not sizing.enlargeable(180, 251)
