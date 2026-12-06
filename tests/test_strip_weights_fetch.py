"""Training-image weights download (6 Dec 2026): timeouts, resume, fallback, pinned checksum, clear failure."""
from __future__ import annotations

import hashlib
import importlib.util
import io
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fetch_weights", ROOT / "tools/strip_training_job/fetch_weights.py")
fw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fw)

DATA = b"weights-" * 5000


class Response(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body)
        self.status = status
        self.headers = {"Content-Length": str(len(body))}


def opener_for(script):
    """script: url -> list of actions, each 'ok', 'drop' (half then timeout) or 'timeout'."""
    calls = []

    def opener(request, timeout):
        assert timeout == fw.READ_TIMEOUT_SECONDS
        url, rng = request.full_url, request.headers.get("Range")
        calls.append((url, rng))
        action = script[url].pop(0)
        if action == "timeout":
            raise TimeoutError("timed out")
        start = int(rng.split("=")[1].rstrip("-")) if rng else 0
        body = DATA[start:]
        if action == "drop":
            half = body[: len(body) // 2]

            class Dropping(Response):
                def read(self, n=-1):
                    chunk = super().read(n)
                    if not chunk:
                        raise TimeoutError("stalled")
                    return chunk
            r = Dropping(half, 206 if rng else 200)
            r.headers = {"Content-Length": str(len(body))}
            return r
        return Response(body, 206 if rng else 200)
    return opener, calls


@pytest.fixture(autouse=True)
def pinned(monkeypatch):
    monkeypatch.setattr(fw, "WANT_SHA256", hashlib.sha256(DATA).hexdigest())


def test_sources_try_our_mirror_first_then_both_baidu_hosts():
    assert fw.sources({}) == [fw.PUBLISHED_URL, fw.PATH_STYLE_URL]
    assert fw.sources({"STRIP_WEIGHTS_MIRROR_URL": "https://mirror.example/w.tar"})[0] == "https://mirror.example/w.tar"
    assert fw.sources({"STRIP_WEIGHTS_MIRROR_URL": "http://plain.example/w.tar"}) == [fw.PUBLISHED_URL, fw.PATH_STYLE_URL]


def test_a_stalled_download_resumes_where_it_stopped(tmp_path):
    opener, calls = opener_for({fw.PUBLISHED_URL: ["drop", "ok"]})
    used = fw.fetch(str(tmp_path / "w.tar"), env={}, opener=opener, sleep=lambda s: None, log=lambda m: None)
    assert used == fw.PUBLISHED_URL
    assert calls[0][1] is None and calls[1][1] and calls[1][1] != "bytes=0-"
    assert (tmp_path / "w.tar").read_bytes() == DATA


def test_falls_back_to_the_next_host_after_the_attempts_run_out(tmp_path):
    opener, calls = opener_for({fw.PUBLISHED_URL: ["timeout"] * fw.ATTEMPTS_PER_SOURCE, fw.PATH_STYLE_URL: ["ok"]})
    used = fw.fetch(str(tmp_path / "w.tar"), env={}, opener=opener, sleep=lambda s: None, log=lambda m: None)
    assert used == fw.PATH_STYLE_URL and len(calls) == fw.ATTEMPTS_PER_SOURCE + 1


def test_a_wrong_file_is_never_accepted_and_failure_is_clear(tmp_path, monkeypatch):
    monkeypatch.setattr(fw, "WANT_SHA256", "0" * 64)
    opener, _ = opener_for({fw.PUBLISHED_URL: ["ok"], fw.PATH_STYLE_URL: ["ok"]})
    with pytest.raises(SystemExit) as stop:
        fw.fetch(str(tmp_path / "w.tar"), env={}, opener=opener, sleep=lambda s: None, log=lambda m: None)
    assert "Could not download" in str(stop.value) and "checksum" in str(stop.value)
