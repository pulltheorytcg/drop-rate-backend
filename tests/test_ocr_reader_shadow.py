"""Plan 25 stage 0 (5 Dec 2026): the free number reader runs as a shadow through an internal service."""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import free_number_reader as shadow

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ocr_reader_service", ROOT / "tools" / "ocr_reader" / "ocr_reader_service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)

PREFIXES = {"OP05": [3], "EB01": [3], "P": [3], "BT18": [3]}


def test_reads_are_held_to_real_set_codes_and_snapped():
    assert shadow.restricted_numbers("Luffy | OPO5-1I9", PREFIXES) == ["OP05-119"]
    assert shadow.restricted_numbers("ZZ99-123", PREFIXES) == []
    assert shadow.restricted_numbers("O78 / O66", PREFIXES) == ["078/066"]
    assert shadow.snap_number(["OP05-118"], {"OP05-119", "OP05-060"}) == ("OP05-119", 1)
    assert shadow.snap_number(["OP05-0"], {"OP05-060", "OP05-001"})[0] is None      # tie: no answer
    assert shadow.bare("op05-0119") == shadow.bare("OP05-119")


def test_would_accept_needs_a_snapped_number_and_the_name():
    candidates = {"OP05-119": {"Monkey.D.Luffy"}, "OP05-118": {"Kaido"}}
    accepted = shadow.shadow_record(strip_text="OPO5-1I9", name_text="Monkey.D.Luffy", prefixes=PREFIXES,
                                    candidates=candidates, paid_number="OP05-119", ms_ocr=300.0, ms_total=450.0)
    assert accepted["snapped_number"] == "OP05-119" and accepted["name_agrees"] and accepted["would_accept"]
    assert accepted["agrees_with_paid"] is True and accepted["embedding_top3"] is None
    other_name = shadow.shadow_record(strip_text="OP05-119", name_text="Nami", prefixes=PREFIXES,
                                      candidates=candidates, paid_number="OP05-118", ms_ocr=1.0, ms_total=2.0)
    assert other_name["snapped"] and not other_name["name_agrees"] and not other_name["would_accept"]
    assert other_name["agrees_with_paid"] is False
    silent = shadow.shadow_record(strip_text="", name_text="", prefixes=PREFIXES, candidates={},
                                  paid_number=None, ms_ocr=1.0, ms_total=2.0)
    assert silent["free_number"] is None and not silent["would_accept"] and silent["agrees_with_paid"] is None


def test_the_shadow_is_off_unless_flag_url_and_key_are_all_set(monkeypatch):
    calls = []
    tasks = SimpleNamespace(add_task=lambda *a, **k: calls.append((a, k)))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="r"))
    kept = {"owner_id": "o", "run_id": "run", "image": SimpleNamespace(data=b"jpeg")}
    for flags in ({"ocr_shadow_enabled": False, "ocr_reader_url": "http://ocr", "ocr_reader_secret": "k"},
                  {"ocr_shadow_enabled": True, "ocr_reader_url": None, "ocr_reader_secret": "k"},
                  {"ocr_shadow_enabled": True, "ocr_reader_url": "http://ocr", "ocr_reader_secret": None}):
        monkeypatch.setattr(shadow, "get_settings", lambda flags=flags: SimpleNamespace(**flags))
        shadow.schedule_shadow(tasks, request, SimpleNamespace(user_id="u"), kept)
    assert calls == []
    monkeypatch.setattr(shadow, "get_settings", lambda: SimpleNamespace(
        ocr_shadow_enabled=True, ocr_reader_url="http://ocr", ocr_reader_secret="${{secret(48)}}"))
    shadow.schedule_shadow(tasks, request, SimpleNamespace(user_id="u"), kept)
    assert calls == []                                         # an unexpanded template is no key
    monkeypatch.setattr(shadow, "get_settings", lambda: SimpleNamespace(
        ocr_shadow_enabled=True, ocr_reader_url="http://ocr", ocr_reader_secret="z" * 40))
    shadow.schedule_shadow(tasks, request, SimpleNamespace(user_id="u"), kept)
    assert len(calls) == 1 and calls[0][1]["data"] == b"jpeg" and calls[0][1]["run_id"] == "run"
    shadow.schedule_shadow(tasks, request, SimpleNamespace(user_id="u"), {})      # no new run: nothing
    assert len(calls) == 1


def test_a_reader_failure_is_recorded_and_never_raises(monkeypatch):
    written = []

    class Connection:
        async def execute(self, sql, *args):
            written.append((sql, args))

    @asynccontextmanager
    async def fake_connection(*_args, **_kwargs):
        yield Connection()

    async def broken(*_args, **_kwargs):
        raise RuntimeError("READER_HTTP_503")

    monkeypatch.setattr(shadow, "user_connection", fake_connection)
    monkeypatch.setattr(shadow, "_read", broken)
    monkeypatch.setattr(shadow, "get_settings", lambda: SimpleNamespace())
    asyncio.run(shadow.run_shadow(object(), "u", "r", owner_id="o", run_id="run", data=b"x"))
    assert len(written) == 1 and "free_reader_shadow" in written[0][0]
    record = json.loads(written[0][1][0])
    assert record["error"] == "READER_HTTP_503" and record["version"] == shadow.SHADOW_VERSION


def test_the_api_image_still_carries_no_ocr_library():
    api = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "onnxruntime" not in api and "opencv" not in api and "rapidocr" not in api
    for path in (ROOT / "backend" / "app").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "import rapidocr" not in text and "from rapidocr" not in text, path.name
    dockerfile = (ROOT / "Dockerfile.ocr-reader").read_text(encoding="utf-8")
    assert "requirements-ocr-reader.txt" in dockerfile and "COPY backend" not in dockerfile
    assert "rapidocr-onnxruntime==1.4.4" in dockerfile


def test_the_service_refuses_without_the_key_and_cuts_the_guide_strip():
    from PIL import Image
    photo = Image.new("RGB", (1463, 2048), (255, 255, 255))
    buffer = io.BytesIO()
    photo.save(buffer, format="JPEG")
    body = {"image_b64": base64.b64encode(buffer.getvalue()).decode(), "cuts": [{"name": "strip", "fill": 0.86}]}
    assert service.handle_read(body, "wrong", "k")[0] == 401
    assert service.handle_read(body, "k", None)[0] == 401            # no configured key: nothing is read
    key = "y" * 40
    assert service.handle_read({**body, "image_b64": "not base64!"}, key, key) == (400, {"error": "BAD_IMAGE"})
    assert service.handle_read({**body, "cuts": [{"name": "everything"}]}, key, key) == (400, {"error": "BAD_CUT"})
    assert service.handle_read(body, "${{secret(48)}}", "${{secret(48)}}")[0] == 401
    strip = service.cut(photo, "strip", 0.86)
    card_w = 1463 * 0.86
    assert strip.width == round(round(card_w) * service.STRIP_UPSCALE) or abs(strip.width - card_w * 2.5) < 4
    assert service.cut(photo, "photo", 0.86) is photo


LONG = "x" * 40


@pytest.mark.parametrize("given,expected,ok", [(LONG, LONG, True), (LONG, LONG.upper(), False), (None, LONG, False),
                                               ("k", "", False), ("k", "k", False),            # too short
                                               ("${{secret(48)}}", "${{secret(48)}}", False),  # unexpanded template
                                               ("a" * 31, "a" * 31, False)])
def test_the_key_check(given, expected, ok):
    assert service.key_ok(given, expected) is ok


def test_step_e_reads_the_name_script():
    assert shadow.name_script("モンキー・D・ルフィ") == "JAPANESE"
    assert shadow.name_script("Monkey.D.Luffy | LEADER") == "LATIN"
    assert shadow.name_script("孫悟空") is None            # Han alone: Chinese or Japanese, unsure
    assert shadow.name_script("OP") is None and shadow.name_script("") is None
    assert shadow.name_script("Luffy ルフィ") == "JAPANESE"
    record = shadow.shadow_record(strip_text="", name_text="ナミ", prefixes={}, candidates={},
                                  paid_number=None, ms_ocr=1.0, ms_total=1.0)
    assert record["name_script"] == "JAPANESE"


def test_the_reader_listens_on_ipv4_and_ipv6():
    """5 Dec 2026: bound to "::" with IPV6_V6ONLY, Railway's IPv4 health check was refused."""
    import socket
    sock = service.dual_stack_socket(0)
    try:
        port = sock.getsockname()[1]
        for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            if family == socket.AF_INET6 and sock.family != socket.AF_INET6:
                continue
            with socket.socket(family, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect((host, port))
    finally:
        sock.close()


def test_health_is_200_whenever_the_engine_is_loaded_whatever_the_key(monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(service, "engine", lambda: object())
    monkeypatch.setenv("OCR_READER_SECRET", "${{secret(48)}}")
    with TestClient(service.build_app()) as client:
        response = client.get("/healthz")
    assert response.status_code == 200 and {k: v for k, v in response.json().items() if k != "deployment"} == {"ok": True, "key_configured": False}
    monkeypatch.setattr(service, "engine", lambda: None)
    with TestClient(service.build_app()) as client:
        assert client.get("/healthz").status_code == 503


def test_step_h_every_silence_has_a_cause():
    candidates = {"OP05-119": {"Monkey.D.Luffy"}}
    def cause(strip, name=""):
        return shadow.shadow_record(strip_text=strip, name_text=name, prefixes=PREFIXES, candidates=candidates,
                                    paid_number=None, ms_ocr=1.0, ms_total=1.0)["silence_cause"]
    assert cause("OP05-119", "Monkey.D.Luffy") is None                 # would accept
    assert cause("OP05-119", "Nami") == "NO_SECOND_SIGNAL"
    assert cause("OP05-450") == "NOT_VALID_NUMBER"                     # real set code, no such number near
    assert cause("ZZ99-123") == "NOT_VALID_NUMBER"                     # number-shaped, no real set code
    assert cause("Leader | Strike") == "UNREADABLE"
    assert cause("") == "NO_STRIP_TEXT" and cause(" | ") == "NO_STRIP_TEXT"
    assert set(shadow.SILENCE_CAUSES) >= {"NO_STRIP_TEXT", "UNREADABLE", "NOT_VALID_NUMBER", "NO_SECOND_SIGNAL",
                                          "READER_ERROR"}


def test_the_apis_real_request_body_is_accepted_by_the_service(monkeypatch):
    """5 Dec 2026, first wired scan: the reader answered 422 to every read (route annotations unresolved)."""
    from fastapi.testclient import TestClient
    from PIL import Image

    class FakeEngine:
        def __call__(self, _array):
            return [([[0, 0], [1, 0], [1, 1], [0, 1]], "OPO5-1I9", 0.9)], None

    monkeypatch.setattr(service, "engine", lambda: FakeEngine())
    key = "k" * 40
    monkeypatch.setenv("OCR_READER_SECRET", key)
    photo = io.BytesIO()
    Image.new("RGB", (1463, 2048), (255, 255, 255)).save(photo, format="JPEG")
    body = shadow.read_request_body(photo.getvalue())
    with TestClient(service.build_app()) as client:
        response = client.post("/v1/read", json=body, headers={"X-OCR-Reader-Key": key})
        assert response.status_code == 200, response.text
        reads = response.json()["reads"]
        assert set(reads) == {f"strip@{shadow.STRIP_FILL}", f"name@{shadow.STRIP_FILL}", f"lower@{shadow.STRIP_FILL}"}
        assert reads[f"strip@{shadow.STRIP_FILL}"]["px"][1] > 0                  # recall step 3: strip height
        assert reads[f"strip@{shadow.STRIP_FILL}"]["lines"] == ["OPO5-1I9"]
        assert client.post("/v1/read", json=body, headers={"X-OCR-Reader-Key": "wrong"}).status_code == 401


def test_a_rejected_request_logs_field_names_only():
    class Response:
        def json(self):
            return {"detail": [{"loc": ["query", "request"], "msg": "Field required", "input": "x" * 999}]}
    assert shadow.rejected_fields(Response()) == "query.request"
