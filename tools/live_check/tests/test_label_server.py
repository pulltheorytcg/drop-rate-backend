from __future__ import annotations

import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest
from conftest import KEY_A, KEY_C

import common
import extract_appearances as ex
import label_server as ls


@pytest.fixture
def server(bench):
    ex.main(["--bench", str(bench)])
    state = ls.State(bench, "owner")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), ls.make_handler(state))
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield httpd, bench
    httpd.shutdown()


def call(httpd, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    data = json.dumps(body).encode() if body is not None else None
    h = {"Host": f"127.0.0.1:{httpd.server_address[1]}", **(headers or {})}
    if data is not None:
        h["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=h)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    return r.status, raw


def test_meta_and_spans(server):
    httpd, bench = server
    status, raw = call(httpd, "GET", "/api/meta")
    meta = json.loads(raw)
    assert status == 200 and meta["cards"] == 3
    s5 = next(f for f in meta["folders"] if f["folder"] == "s5-pokemon-vintage")
    assert s5["spans"] == 5 and s5["labelled"] == 0
    status, raw = call(httpd, "GET", "/api/spans?folder=s5-pokemon-vintage")
    spans = json.loads(raw)
    assert status == 200 and len(spans) == 5 and spans[0]["frame_files"]


def test_search_folds_accents_and_unescapes_names(server):
    httpd, _ = server
    _, raw = call(httpd, "GET", "/api/search?q=pokemon%20center")
    assert [r["name"] for r in json.loads(raw)] == ["Pokémon Center Lady"]
    _, raw = call(httpd, "GET", "/api/search?q=OP13-007")
    assert json.loads(raw)[0]["name"] == "Ace & Sabo & Luffy" and json.loads(raw)[0]["ref_key"] == KEY_C
    _, raw = call(httpd, "GET", "/api/search?q=4%2F102&game=ONE_PIECE_CARD_GAME")
    assert json.loads(raw) == []


@pytest.mark.parametrize("path", [
    "/frame/s5-pokemon-vintage/..%2F..%2Freference_cards_export.csv",
    "/frame/..%2Fbench/f000001_000000000.jpg",
    "/frame/not-a-folder/f000001_000000000.jpg",
    "/frame/s5-pokemon-vintage/f999999_000000000.jpg",
])
def test_frames_cannot_escape_the_capture_folders(server, path):
    httpd, _ = server
    status, _ = call(httpd, "GET", path)
    assert status == 404


def test_frame_is_served_and_resized(server):
    httpd, _ = server
    status, raw = call(httpd, "GET", "/frame/s5-pokemon-vintage/f000001_000000000.jpg?w=64")
    assert status == 200 and raw[:2] == b"\xff\xd8"


def test_other_hosts_and_origins_are_refused(server):
    httpd, _ = server
    assert call(httpd, "GET", "/api/meta", headers={"Host": "evil.example"})[0] == 403
    status, _ = call(httpd, "POST", "/api/label", {"folder": "s5-pokemon-vintage"},
                     headers={"Origin": "https://evil.example"})
    assert status == 403


def test_save_appends_and_last_label_wins(server):
    httpd, bench = server
    spans = common.read_spans(bench / "spans" / "s5-pokemon-vintage.csv")
    sid = spans[1]["span_id"]
    first = {"folder": "s5-pokemon-vintage", "span_id": sid, "shown": "card_front", "ref_key": None,
             "needs_owner": True, "owner_question": "Which card?", "confidence": "low",
             "labelled_by": "claude-opus-5-5"}
    assert call(httpd, "POST", "/api/label", first)[0] == 200
    second = {"folder": "s5-pokemon-vintage", "span_id": sid, "shown": "card_front", "ref_key": KEY_A,
              "confidence": "high"}  # the page leaves labelled_by to the server: "owner"
    status, raw = call(httpd, "POST", "/api/label", second)
    assert status == 200 and json.loads(raw)["label"]["labelled_by"] == "owner"
    lines = (bench / "labels" / "s5-pokemon-vintage.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    latest = common.latest_labels([json.loads(x) for x in lines])
    assert latest[sid]["ref_key"] == KEY_A


def test_bad_labels_are_refused_and_not_written(server):
    httpd, bench = server
    spans = common.read_spans(bench / "spans" / "s5-pokemon-vintage.csv")
    bad = {"folder": "s5-pokemon-vintage", "span_id": spans[0]["span_id"], "shown": "card_front",
           "ref_key": "r:" + "e" * 32, "confidence": "high"}
    assert call(httpd, "POST", "/api/label", bad)[0] == 400
    assert call(httpd, "POST", "/api/label", {**bad, "span_id": "nope"})[0] == 400
    assert not (bench / "labels" / "s5-pokemon-vintage.jsonl").exists()
