"""Yu-Gi-Oh! picture copy run from the live service (4 Dec 2026): resumable, guarded, shown in the catalogue."""
import asyncio
import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image

from app import yugioh_pictures as job


def jpeg():
    out = io.BytesIO()
    Image.new("RGB", (421, 614), (120, 40, 40)).save(out, "JPEG", quality=85)
    return out.getvalue()


def card(card_id, code):
    return {"id": card_id, "name": f"Card {card_id}",
            "card_sets": [{"set_code": code, "set_name": "Legend", "set_rarity": "Ultra Rare",
                           "set_rarity_code": "(UR)"}],
            "card_images": [{"id": card_id, "image_url": f"https://images.ygoprodeck.com/images/cards/{card_id}.jpg"}]}


CARDS = {"data": [card(46986414, "LOB-005"), card(89631139, "LOB-001"), card(12345678, "LOB-009")]}


class Response:
    def __init__(self, payload=None, content=b"", content_type="application/json", status=200):
        self.status_code, self._payload, self.content = status, payload, content
        self.headers = {"content-type": content_type}

    def json(self):
        return self._payload


class Client:
    def __init__(self):
        self.urls = []

    async def get(self, url):
        self.urls.append(url)
        if url == job.CARDINFO_URL:
            return Response(payload=json.loads(json.dumps(CARDS)))
        return Response(content=jpeg(), content_type="image/jpeg")


class Storage:
    def __init__(self):
        self.objects, self.media = {}, []

    def put_job_state(self, name, payload):
        self.objects[name] = payload

    def read_job_state(self, name):
        return self.objects.get(name)

    def put_verified_media(self, data):
        assert data.startswith(b"RIFF") and data[8:12] == b"WEBP"
        self.media.append(data)
        return {"key": f"p/private-media/{len(self.media):064x}.webp", "size_bytes": len(data), "sha256": "0" * 64}

    def signed_media_url(self, key):
        return "https://storage.example/" + key


async def no_sleep(_):
    return None


def state(storage):
    return json.loads(storage.objects[job.STATE])


def test_copy_resumes_from_stored_progress_after_a_restart():
    storage = Storage()
    storage.objects[job.STATE] = json.dumps({"status": "RUNNING", "instance": "old", "stored_bytes": 10,
        "copied": {"46986414": {"key": "p/private-media/" + "a" * 64 + ".webp", "size_bytes": 10}},
        "failed": {}, "total": 3}).encode()
    client = Client()
    result = asyncio.run(job.run_copy(storage, client=client, sleep=no_sleep))
    assert result["status"] == "COMPLETE" and len(result["copied"]) == 3
    assert len(storage.media) == 2  # the one already copied is not fetched again
    assert "https://images.ygoprodeck.com/images/cards/46986414.jpg" not in client.urls
    assert len(json.loads(storage.objects[job.PRINTINGS])) == 3


def test_size_guard_stops_before_passing_two_gigabytes(monkeypatch):
    storage = Storage()
    monkeypatch.setattr(job, "MAX_STORED_BYTES", 1)
    result = asyncio.run(job.run_copy(storage, client=Client(), sleep=no_sleep))
    assert result["status"] == "STOPPED" and result["stopped"] == "SIZE_GUARD" and storage.media == []
    assert job.MAX_STORED_BYTES == 1 and job.RATE_PER_SECOND == 8


def test_one_run_at_a_time_across_instances():
    now = datetime.now(timezone.utc)
    other = {"status": "RUNNING", "instance": "another", "saved_at": now.isoformat()}
    assert job._lease_held_elsewhere(other, now)
    assert not job._lease_held_elsewhere({**other, "saved_at": (now - timedelta(minutes=10)).isoformat()}, now)
    assert not job._lease_held_elsewhere({**other, "instance": job._instance}, now)


def test_catalogue_shows_a_copied_picture_by_exact_printing(monkeypatch):
    storage = Storage()
    asyncio.run(job.run_copy(storage, client=Client(), sleep=no_sleep))
    import app.object_storage as object_storage
    monkeypatch.setattr(object_storage, "configured_object_storage", lambda: storage)
    monkeypatch.setitem(job._display, "loaded_at", None)
    printings = json.loads(storage.objects[job.PRINTINGS])
    provider_id = next(iter(printings))
    rows = [{"system_code": "YUGIOH", "provider": "ygoprodeck", "provider_id": provider_id, "image_url": None},
            {"system_code": "YUGIOH", "provider": "ygoprodeck", "provider_id": "ygoprodeck:unknown", "image_url": None}]
    asyncio.run(job.attach_pictures(rows))
    assert rows[0]["r2_image_url"].startswith("https://storage.example/p/private-media/")
    assert "r2_image_url" not in rows[1]


def test_routes_need_the_founder_and_the_confirm_word():
    import inspect
    paths = {(route.path, method) for route in job.router.routes for method in route.methods}
    assert ("/api/v1/founder/catalogue/yugioh-pictures/copy", "POST") in paths
    assert ("/api/v1/founder/catalogue/yugioh-pictures/status", "GET") in paths
    assert "require_business_founder" in inspect.getsource(job._founder)
    source = inspect.getsource(job.copy)
    assert "payload.confirm != CONFIRM_WORD" in source and job.CONFIRM_WORD == "COPY-YUGIOH-PICTURES"
    assert "await _founder(request, user)" in source
    assert "await _founder(request, user)" in inspect.getsource(job.status)


def test_pictures_are_stored_at_catalogue_size():
    from PIL import Image as PILImage
    big = io.BytesIO()
    PILImage.new("RGB", (813, 1185), (10, 120, 200)).save(big, "JPEG", quality=90)
    webp = job.catalogue_webp(big.getvalue())
    assert webp.startswith(b"RIFF") and webp[8:12] == b"WEBP"
    assert PILImage.open(io.BytesIO(webp)).size == (480, 700)


def test_storage_writes_run_in_parallel_but_fetches_stay_one_at_a_time(monkeypatch):
    import threading
    import time as clock
    storage, active, peak = Storage(), [0], [0]
    lock = threading.Lock()
    original = storage.put_verified_media

    def slow_put(data):
        with lock:
            active[0] += 1; peak[0] = max(peak[0], active[0])
        clock.sleep(0.05)
        with lock:
            active[0] -= 1
        return original(data)

    storage.put_verified_media = slow_put
    many = {"data": [card(10_000_000 + i, f"LOB-{i:03d}") for i in range(12)]}

    class ManyClient(Client):
        async def get(self, url):
            self.urls.append(url)
            if url == job.CARDINFO_URL:
                return Response(payload=json.loads(json.dumps(many)))
            return Response(content=jpeg(), content_type="image/jpeg")

    result = asyncio.run(job.run_copy(storage, client=ManyClient(), sleep=no_sleep))
    assert result["status"] == "COMPLETE" and len(result["copied"]) == 12
    assert 1 < peak[0] <= job.STORE_WORKERS
