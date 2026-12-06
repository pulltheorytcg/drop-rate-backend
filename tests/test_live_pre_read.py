"""Plan 25 step (c): live number pre-read, founder accounts only, off by default (5 Dec 2026)."""
from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace

from app import live_pre_read as pre_read
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "backend/app/static/scanner-flow.js").read_text(encoding="utf-8")
SOURCE = (ROOT / "backend/app/live_pre_read.py").read_text(encoding="utf-8")


def test_off_by_default_and_needs_the_reader():
    assert Settings.__dataclass_fields__["live_pre_read_enabled"].default is False
    assert not pre_read.enabled(SimpleNamespace(live_pre_read_enabled=True, ocr_reader_url=None, ocr_reader_secret="k"))
    assert pre_read.enabled(SimpleNamespace(live_pre_read_enabled=True, ocr_reader_url="http://ocr", ocr_reader_secret="k"))


def test_founder_accounts_only_and_nothing_is_stored():
    assert "if not await pre_read_allowed(connection, settings):" in SOURCE        # founders + listed test owners
    assert "insert into" not in SOURCE.lower() and "update tcg." not in SOURCE.lower()


def test_strips_are_small_jpegs_and_reads_are_rate_limited():
    jpeg = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8 strip").decode()
    assert pre_read.strip_bytes(jpeg).startswith(b"\xff\xd8")
    for bad in ("data:image/png;base64,AAAA", "data:image/jpeg;base64,", "data:image/jpeg;base64,!!!",
                "data:image/jpeg;base64," + base64.b64encode(b"x" * (pre_read.MAX_STRIP_BYTES + 1)).decode()):
        try:
            pre_read.strip_bytes(bad)
            raise AssertionError(bad[:30])
        except ValueError:
            pass
    assert all(pre_read.allow("u1", now=10.0 + i * 0.01) for i in range(pre_read.PER_USER_PER_SECOND))
    assert not pre_read.allow("u1", now=10.1)
    assert pre_read.allow("u1", now=11.2)


def test_the_scanner_votes_three_of_five_and_stops_on_a_refusal():
    assert "PRE_READ_WINDOW = 5, PRE_READ_AGREE = 3, PRE_READ_AGREE_EXACT = 2" in JS
    assert "this.preReadOn = settings.live_pre_read === true;" in JS
    assert "[401, 403, 404].includes(error?.status)" in JS and "error?.status === 422" in JS   # 422 shrinks the strip and "this.preReadOn = false" in JS
    assert "this.preReadTick(Boolean(analysis.present));" in JS
    assert '"/api/v1/recognition/pre-read"' in JS


def test_the_route_is_registered():
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "from .live_pre_read import router as live_pre_read_router" in main
    assert "app.include_router(live_pre_read_router)" in main
    assert any(getattr(r, "path", "") == "/api/v1/recognition/pre-read" for r in pre_read.router.routes)


def test_step_g_capture_waits_coaches_then_captures_and_never_holds_the_shutter():
    assert "PRE_READ_COACH_MS = 5000, PRE_READ_HOLD_MS = 6000" in JS
    assert JS.count("if (this.preReadHolds()) return;") == 2           # the two automatic capture paths only
    start = JS.index("    preReadHolds() {")
    body = JS[start:JS.index("    }", start)]
    assert "!this.preReadOn" in body and 'this.mode !== "RAW"' in body and "this.preReadNumber" in body
    assert "waited >= PRE_READ_HOLD_MS) return false" in body          # never trapped: captures after 6 s
    capture = JS[JS.index("    capture({auto = false} = {}) {"):]
    capture = capture[:capture.index("\n    }\n")]
    assert capture and "preReadHolds" not in capture                    # the shutter path is not held
    for cause in ("NO_STRIP_TEXT", "UNREADABLE", "NOT_VALID_NUMBER"):
        assert cause + ":" in JS
    assert '"cause": silence_cause(text, reads, snapped, True)' in SOURCE
