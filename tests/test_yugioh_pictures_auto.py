"""Yu-Gi-Oh! picture copy that starts and resumes itself (19 Dec 2026): switch off by default,
each picture downloaded once, stops honoured, failures retried on a schedule."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from app import yugioh_pictures as job
from tests.test_yugioh_pictures_routes import CARDS, Client, Response, Storage, card, jpeg, no_sleep


def ago(**kw):
    # Fresh each call: a long test session must not age a lease or a wait.
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


@pytest.fixture
def world(monkeypatch):
    storage, started = Storage(), []
    import app.object_storage as object_storage
    monkeypatch.setattr(object_storage, "configured_object_storage", lambda: storage)
    monkeypatch.setattr(job, "_start", lambda s: started.append(s))
    monkeypatch.setattr(job, "_task", None)
    monkeypatch.setenv(job.AUTO_FLAG, "true")
    monkeypatch.delenv("DROP_RATE_CATALOGUE_BULK_HOLD", raising=False)
    storage.started = started

    def put(**state):
        storage.objects[job.STATE] = json.dumps({"copied": {}, "failed": {}, "stored_bytes": 0, **state}).encode()
    storage.put = put
    storage.state = lambda: json.loads(storage.objects[job.STATE])
    return storage


def test_switch_is_off_by_default(monkeypatch):
    monkeypatch.delenv(job.AUTO_FLAG, raising=False)
    assert job.auto_enabled() is False


@pytest.mark.parametrize("state", [
    None,
    {"status": "COMPLETE", "finished_at": ago(days=30)},
    {"status": "STOPPED", "stopped": "YGOPRODeck card list returned HTTP 503", "saved_at": ago(days=2)},
])
def test_switch_off_keeps_the_manual_behaviour(world, monkeypatch, state):
    monkeypatch.delenv(job.AUTO_FLAG)
    if state:
        world.put(**state)
    before = dict(world.objects)
    assert asyncio.run(job.resume_if_due()) is False
    assert world.started == [] and world.objects == before   # nothing started, nothing written


def test_switch_off_still_resumes_a_founder_started_run_after_a_restart(world, monkeypatch):
    monkeypatch.delenv(job.AUTO_FLAG)
    world.put(status="RUNNING", instance="old", saved_at=ago(minutes=10), started_by="FOUNDER")
    assert asyncio.run(job.resume_if_due()) is True and len(world.started) == 1


def test_first_run_starts_by_itself_and_claims_the_lease_first(world):
    assert asyncio.run(job.resume_if_due()) is True
    state = world.state()
    assert (state["status"], state["instance"], state["started_by"], state["auto_reason"]) == (
        "RUNNING", job._instance, "AUTO", "FIRST_RUN")
    assert len(world.started) == 1


def test_a_second_tick_or_a_second_instance_does_not_start_twice(world, monkeypatch):
    world.put(status="RUNNING", instance="another", saved_at=ago(seconds=1))
    assert asyncio.run(job.resume_if_due()) is False and world.started == []

    class Running:
        def done(self):
            return False
    monkeypatch.setattr(job, "_task", Running())
    world.objects.pop(job.STATE)
    assert asyncio.run(job.resume_if_due()) is False and world.started == []


@pytest.mark.parametrize("state,reason", [
    ({"status": "NEVER_RUN"}, "FIRST_RUN"),
    ({"status": "COMPLETE", "finished_at": ago(days=8)}, "WEEKLY_RECHECK"),
    ({"status": "COMPLETE", "finished_at": ago(days=6)}, None),
    ({"status": "COMPLETE"}, "WEEKLY_RECHECK"),                      # an older record with no finish time
    ({"status": "STOPPED", "stopped": "YGOPRODeck card list returned HTTP 503", "saved_at": ago(minutes=61)},
     "RETRY_AFTER_STOP"),
    ({"status": "STOPPED", "stopped": "YGOPRODeck card list returned HTTP 503", "saved_at": ago(minutes=30)}, None),
    ({"status": "STOPPED", "stopped": "SIZE_GUARD", "saved_at": ago(days=90)}, None),   # a person decides
    ({"status": "RUNNING"}, None), ({"status": "SOMETHING_ELSE"}, None),
])
def test_when_automatic_mode_starts_a_run(state, reason):
    assert job.auto_start_reason(state, datetime.now(timezone.utc)) == reason


def test_size_guard_stop_is_never_restarted_automatically(world):
    world.put(status="STOPPED", stopped="SIZE_GUARD", saved_at=ago(days=30))
    assert asyncio.run(job.resume_if_due()) is False and world.started == []


def test_bulk_hold_pauses_automatic_starts(world, monkeypatch):
    monkeypatch.setenv("DROP_RATE_CATALOGUE_BULK_HOLD", "true")
    assert asyncio.run(job.resume_if_due()) is False
    assert world.started == [] and job.STATE not in world.objects


def test_an_automatic_run_that_keeps_failing_waits_an_hour_between_tries(world):
    world.put(status="INTERRUPTED", started_by="AUTO", saved_at=ago(minutes=10), last_error="OSError")
    assert asyncio.run(job.resume_if_due()) is False and world.started == []
    world.put(status="INTERRUPTED", started_by="AUTO", saved_at=ago(minutes=61), last_error="OSError")
    assert asyncio.run(job.resume_if_due()) is True


def test_damaged_progress_record_fails_closed(world):
    world.objects[job.STATE] = json.dumps({"status": "COMPLETE", "copied": []}).encode()
    with pytest.raises(job.CopyStopped):
        asyncio.run(job.resume_if_due())
    assert world.started == []


def test_storage_not_configured_does_nothing(world, monkeypatch):
    import app.object_storage as object_storage
    monkeypatch.setattr(object_storage, "configured_object_storage", lambda: None)
    assert asyncio.run(job.resume_if_due()) is False and world.started == []


def test_weekly_recheck_downloads_only_the_new_card_and_each_picture_once():
    storage, client = Storage(), Client()
    first = asyncio.run(job.run_copy(storage, client=client, sleep=no_sleep))
    assert first["status"] == "COMPLETE" and len(storage.media) == 3

    class Later(Client):
        async def get(self, url):
            self.urls.append(url)
            if url == job.CARDINFO_URL:
                return Response(payload={"data": CARDS["data"] + [card(55555555, "LOB-010")]})
            return Response(content=jpeg(), content_type="image/jpeg")
    later = Later()
    second = asyncio.run(job.run_copy(storage, client=later, sleep=no_sleep))
    assert second["status"] == "COMPLETE" and len(second["copied"]) == 4 and second["total"] == 4
    assert later.urls == [job.CARDINFO_URL, "https://images.ygoprodeck.com/images/cards/55555555.jpg"]
    assert len(json.loads(storage.objects[job.PRINTINGS])) == 4


def test_a_failed_picture_is_tried_again_at_the_next_run_and_the_rest_are_kept():
    storage = Storage()

    class Flaky(Client):
        async def get(self, url):
            if url.endswith("/12345678.jpg"):
                self.urls.append(url)
                return Response(status=503)
            return await super().get(url)
    first = asyncio.run(job.run_copy(storage, client=Flaky(), sleep=no_sleep))
    assert first["status"] == "COMPLETE" and len(first["copied"]) == 2 and list(first["failed"]) == ["12345678"]
    client = Client()
    second = asyncio.run(job.run_copy(storage, client=client, sleep=no_sleep))
    assert len(second["copied"]) == 3 and second["failed"] == {}
    assert client.urls == [job.CARDINFO_URL, "https://images.ygoprodeck.com/images/cards/12345678.jpg"]


@pytest.mark.parametrize("payload,status", [({"data": []}, 200), ({"error": "x"}, 200), (None, 503)])
def test_card_list_failure_or_bad_data_stops_and_keeps_what_we_hold(payload, status):
    storage = Storage()
    asyncio.run(job.run_copy(storage, client=Client(), sleep=no_sleep))
    held = json.loads(storage.objects[job.STATE])["copied"]

    class Broken(Client):
        async def get(self, url):
            self.urls.append(url)
            return Response(payload=payload, status=status)
    broken = Broken()
    result = asyncio.run(job.run_copy(storage, client=broken, sleep=no_sleep))
    assert result["status"] == "STOPPED" and result["copied"] == held and broken.urls == [job.CARDINFO_URL]
    # Automatic mode tries again an hour later, not at the next five-minute tick.
    assert job.auto_start_reason(result, datetime.now(timezone.utc)) is None
    assert job.auto_start_reason(result, datetime.now(timezone.utc) + timedelta(minutes=61)) == "RETRY_AFTER_STOP"


def test_pictured_printings_is_what_the_catalogue_view_shows(monkeypatch):
    storage = Storage()
    asyncio.run(job.run_copy(storage, client=Client(), sleep=no_sleep))
    import app.object_storage as object_storage
    monkeypatch.setattr(object_storage, "configured_object_storage", lambda: storage)
    monkeypatch.setitem(job._display, "loaded_at", None)
    assert asyncio.run(job.pictured_printings()) == frozenset(json.loads(storage.objects[job.PRINTINGS]))
    # Unreadable record: unknown, never zero.
    monkeypatch.setitem(job._display, "loaded_at", None)
    monkeypatch.setattr(storage, "read_job_state", lambda name: (_ for _ in ()).throw(OSError("down")))
    assert asyncio.run(job.pictured_printings()) is None
    monkeypatch.setattr(object_storage, "configured_object_storage", lambda: None)
    assert asyncio.run(job.pictured_printings()) is None


def test_status_says_who_started_the_run_and_what_automatic_mode_would_do(monkeypatch):
    monkeypatch.setenv(job.AUTO_FLAG, "true")
    summary = job._summary({"status": "COMPLETE", "copied": {}, "started_by": "AUTO"})
    assert summary["automatic"] is True and summary["automatic_would_start"] == "WEEKLY_RECHECK"
    monkeypatch.delenv(job.AUTO_FLAG)
    assert job._summary({"status": "NEVER_RUN", "copied": {}})["automatic_would_start"] is None
