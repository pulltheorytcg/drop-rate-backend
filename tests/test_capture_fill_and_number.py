"""The card fills more of the camera frame; the number's height is measured (4 Dec 2026).

Scan test 4 Dec: every iPhone scan recorded number_px 33. That was the photo
cap (2048 x 1.6%), not a measurement, and the guide covered 68% of the camera
frame's width because the preview cropped the frame's sides (object-fit cover).
These checks pin the change: raw cards in portrait show the whole frame so the
same guide covers more camera pixels, the guide may take 90% of the width, the
photo keeps up to 2800 px, and number_px is the measured height of the number
line in the photo sent.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app import recognition_speed
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend" / "app" / "static"
JS = (STATIC / "scanner-flow.js").read_text(encoding="utf-8")
CSS = (STATIC / "scanner-flow.css").read_text(encoding="utf-8")
node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")


def _run(expression: str):
    script = ("globalThis.window = globalThis; globalThis.document = {}; "
              + f"eval(require('fs').readFileSync({json.dumps(str(STATIC / 'scanner-flow.js'))}, 'utf8'));"
              + f"process.stdout.write(JSON.stringify((() => {{ const S = window.DropRateScanner; {expression} }})()));")
    return json.loads(subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True).stdout)


def test_raw_cards_in_portrait_show_the_whole_frame_and_a_wider_guide():
    portrait = CSS[CSS.index("Scan test 4 Dec: the card filled 68%"):]
    block = portrait[:portrait.index("/* A camera with no zoom")]
    assert '.dr-scanner[data-mode="RAW"] .dr-scan-camera > video { object-fit: contain; }' in block
    assert '.dr-scanner[data-mode="RAW"] .dr-scan-guide { width: min(90%,' in block
    assert "@media (orientation: portrait)" in block
    # The no-zoom smaller guide still wins where it applies (more specific selector).
    assert '.dr-scanner[data-mode="RAW"][data-guide="far"] .dr-scan-guide' in CSS


def test_the_crop_and_tap_focus_read_the_videos_fit():
    crop = JS[JS.index("    crop() {"):JS.index("    frame() {")]
    assert "videoScaleOf(this.video)" in crop and "Math.min(width - sx" in crop
    focus = JS[JS.index("async focusAt(event)"):JS.index("async toggleTorch()")]
    assert "videoScaleOf(this.video)" in focus and "Math.max(viewport.width / width" not in focus


@node
def test_contain_maps_the_same_guide_onto_more_camera_pixels():
    scales = _run("""
      const video = {videoWidth: 2160, videoHeight: 3840, getBoundingClientRect: () => ({width: 440, height: 956})};
      const cover = S.videoScaleOf(video);
      globalThis.getComputedStyle = () => ({objectFit: "contain"});
      const contain = S.videoScaleOf(video);
      return {cover, contain};""")
    assert scales["cover"] == pytest.approx(956 / 3840)
    assert scales["contain"] == pytest.approx(440 / 2160)
    # A 356 px guide: 1430 camera px with cover, 1748 (81% of the frame width) with contain.
    assert 356 / scales["contain"] / (356 / scales["cover"]) == pytest.approx(1.222, abs=0.01)


@node
def test_the_number_line_is_measured_not_estimated():
    measured = _run("""
      const width = 400, height = 60, data = new Uint8ClampedArray(width * height * 4).fill(235);
      // A line of eight 'digits' 18 px tall (rows 20 to 37), 2 px strokes.
      for (let y = 20; y < 38; y += 1) for (let d = 0; d < 8; d += 1) for (const x of [40 + d * 30, 52 + d * 30])
        for (const dx of [0, 1]) { const at = (y * width + x + dx) * 4; data[at] = data[at + 1] = data[at + 2] = 30; }
      const line = S.numberTextHeight({data, width, height}, {x: 0, y: 0, w: width, h: height});
      const blank = S.numberTextHeight({data: new Uint8ClampedArray(width * height * 4).fill(235), width, height},
        {x: 0, y: 0, w: width, h: height});
      return {line, blank};""")
    assert measured == {"line": 18, "blank": None}
    record = JS[JS.index("const captureQualityRecord"):]
    assert "const numberPx = Math.round(shot.numberPx || 0);" in record
    assert "NUMBER_HEIGHT_SHARE" not in JS and 'version: "pq4"' in JS


def test_the_photo_keeps_up_to_2800_px_by_default_and_stays_a_setting(monkeypatch):
    for name, value in {"TCG_DATABASE_URL": "postgresql://example", "TCG_AUTH_ISSUER": "https://example.test/auth/v1",
                        "TCG_AUTH_AUDIENCE": "authenticated", "TCG_SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test"}.items():
        monkeypatch.setenv(name, value)
    assert recognition_speed.client_scan_settings(Settings.from_env())["capture"]["output_long_edge"] == 2800
    monkeypatch.setenv("TCG_CAPTURE_OUTPUT_LONG_EDGE", "2048")
    assert recognition_speed.client_scan_settings(Settings.from_env())["capture"]["output_long_edge"] == 2048
    assert "outputLongEdge: 2800," in JS
