"""Video review 4 Dec: strip cards drawn over each other, a black "Start camera"
view while the camera was opening, and a search left on "Searching…"."""
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "backend/app/static"
JS = (STATIC / "scanner-flow.js").read_text(encoding="utf-8")
CSS = (STATIC / "scanner-flow.css").read_text(encoding="utf-8")


def test_strip_cards_paint_only_inside_their_own_box():
    assert ".dr-scan-queued { contain: layout paint;" in CSS
    assert ".dr-scan-tile-copy > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" in CSS


def test_start_camera_is_hidden_while_the_camera_opens():
    start = JS.index("async startCamera(")
    body = JS[start:JS.index("getUserMedia({audio", start)]
    assert body.index('this.stopCamera("reopen")') < body.index('.dr-scan-camera-resume").hidden = true')


def test_search_never_stays_on_searching():
    start = JS.index("async search(query, revision, more = false)")
    body = JS[start:JS.index("async chooseSearch(row)", start)]
    assert "SEARCH_STILL" in body and "clearTimeout(slow)" in body
    assert 'else if (current) failed(error.name === "AbortError" ? SEARCH_SLOW' in body
    assert "this.searchController === controller" in body
