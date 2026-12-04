"""The one-off Yu-Gi-Oh! picture copy: dry run by default, confirm word, size guard, resume."""
import asyncio
import importlib.util
import io
import json
from argparse import Namespace
from pathlib import Path

import pytest
from PIL import Image

SCRIPT = Path(__file__).resolve().parents[1] / "backend" / "scripts" / "copy_yugioh_pictures.py"
spec = importlib.util.spec_from_file_location("copy_yugioh_pictures", SCRIPT)
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)


def jpeg():
    out = io.BytesIO()
    Image.new("RGB", (421, 614), (120, 40, 40)).save(out, "JPEG", quality=85)
    return out.getvalue()


class Response:
    def __init__(self, status=200, payload=None, content=b"", content_type="application/json"):
        self.status_code, self._payload, self.content = status, payload, content
        self.headers = {"content-type": content_type}

    def json(self):
        return self._payload


CARDS = {"data": [
    {"id": 46986414, "card_images": [{"id": 46986414, "image_url": "https://images.ygoprodeck.com/images/cards/46986414.jpg"},
                                     {"id": 46986415, "image_url": "https://images.ygoprodeck.com/images/cards/46986415.jpg"}]},
    {"id": 89631139, "card_images": [{"id": 89631139, "image_url": "https://images.ygoprodeck.com/images/cards/89631139.jpg"}]},
    {"id": 12345678, "card_images": [{"id": 12345678, "image_url": "https://evil.example/12345678.jpg"}]},
]}


class Client:
    def __init__(self):
        self.urls = []

    async def get(self, url):
        self.urls.append(url)
        if url == job.CARDINFO_URL:
            return Response(payload=CARDS)
        return Response(content=jpeg(), content_type="image/jpeg")


class Storage:
    def __init__(self):
        self.media, self.snapshots = [], []

    def put_verified_media(self, data):
        assert data.startswith(b"RIFF") and data[8:12] == b"WEBP"
        self.media.append(data)
        return {"key": f"p/private-media/{len(self.media)}.webp", "sha256": "0" * 64, "size_bytes": len(data)}

    def put_verified_reference_snapshot(self, payload):
        self.snapshots.append(json.loads(payload))
        return {"key": "p/manifest", "sha256": "1" * 64}


def args(**overrides):
    base = dict(apply=False, confirm="", state="", max_gb="2.0", rate="15", limit="")
    return Namespace(**{**base, **overrides})


async def no_sleep(_):
    return None


def test_only_the_main_picture_on_ygoprodecks_own_host_is_taken():
    assert job.pictures_from_cardinfo(CARDS) == {
        "46986414": "https://images.ygoprodeck.com/images/cards/46986414.jpg",
        "89631139": "https://images.ygoprodeck.com/images/cards/89631139.jpg"}


def test_dry_run_reads_the_card_list_once_and_copies_nothing():
    client, storage = Client(), Storage()
    report = asyncio.run(job.run(args(), client=client, storage=storage, sleep=no_sleep))
    assert report["mode"] == "DRY_RUN" and report["to_copy"] == 2 and report["picture_requests"] == 0
    assert client.urls == [job.CARDINFO_URL] and storage.media == []


@pytest.mark.parametrize("confirm", ["", "yes", "copy-yugioh-pictures"])
def test_apply_needs_the_exact_confirm_word(confirm, tmp_path):
    client, storage = Client(), Storage()
    with pytest.raises(job.CopyStopped):
        asyncio.run(job.run(args(apply=True, confirm=confirm, state=str(tmp_path / "s.json")),
                            client=client, storage=storage, sleep=no_sleep))
    assert client.urls == [] and storage.media == []


def test_apply_copies_resumes_and_stores_the_manifest(tmp_path):
    state = tmp_path / "state.json"
    client, storage = Client(), Storage()
    first = asyncio.run(job.run(args(apply=True, confirm=job.CONFIRM_WORD, state=str(state), limit="1"),
                                client=client, storage=storage, sleep=no_sleep))
    assert first["copied"] == 1 and "manifest" not in first
    second = asyncio.run(job.run(args(apply=True, confirm=job.CONFIRM_WORD, state=str(state)),
                                 client=Client(), storage=storage, sleep=no_sleep))
    assert second["already_copied"] == 1 and second["copied"] == 1 and second["copied_total"] == 2
    assert len(storage.media) == 2
    assert set(storage.snapshots[0]["pictures"]) == {"46986414", "89631139"}


def test_size_guard_stops_before_passing_the_limit(tmp_path):
    client, storage = Client(), Storage()
    report = asyncio.run(job.run(args(apply=True, confirm=job.CONFIRM_WORD, state=str(tmp_path / "s.json"),
                                      max_gb="0.000000001"), client=client, storage=storage, sleep=no_sleep))
    assert report["stopped"] == "SIZE_GUARD" and storage.media == []


def test_a_picture_from_another_host_or_not_a_jpeg_is_refused():
    with pytest.raises(job.CopyStopped):
        job.check_picture("https://evil.example/1.jpg", 200, "image/jpeg", jpeg())
    with pytest.raises(ValueError):
        job.check_picture("https://images.ygoprodeck.com/images/cards/1.jpg", 200, "text/html", b"<html>")
