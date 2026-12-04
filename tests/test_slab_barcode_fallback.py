"""iPhone slab-label reader (4 Dec 2026): self-hosted, pinned, lazily loaded, no security-policy change."""
from __future__ import annotations

import hashlib
from pathlib import Path

from app import asset_versions

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend" / "app" / "static"
VENDOR = STATIC / "vendor" / "zxing-library-0.23.0.min.js"
PINNED_SHA256 = "3ede94153fb0c5b67a12d7adff6decd827c2b22714fdc6faecf27a8f20937ea6"
TEMPLATE = ('<template id="dr-slab-barcode-reader"><script src="/assets/vendor/zxing-library-0.23.0.min.js">'
            '</script></template>')


def test_the_vendored_library_is_the_pinned_upstream_file_and_its_licence_is_recorded():
    assert hashlib.sha256(VENDOR.read_bytes()).hexdigest() == PINNED_SHA256
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "@zxing/library 0.23.0" in notices and PINNED_SHA256 in notices and "Apache License 2.0" in notices
    assert "Apache License" in (ROOT / "third_party" / "zxing-library" / "LICENSE").read_text(encoding="utf-8")
    source = VENDOR.read_text(encoding="utf-8")
    assert "eval(" not in source and "new Function" not in source   # the policy forbids both


def test_the_library_is_only_referenced_inside_the_lazy_template():
    owner = (STATIC / "owner.html").read_text(encoding="utf-8")
    main = (ROOT / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    for page in (owner, main):
        assert TEMPLATE in page
        assert '<script src="/assets/slab-barcode-fallback.js' in page
        assert page.count("zxing-library-0.23.0.min.js") == 1          # never a plain <script> tag
    for name in ("scanner-flow.js", "owner-recognition.js"):
        assert "zxing" not in (STATIC / name).read_text(encoding="utf-8").casefold()


def test_the_template_url_carries_the_file_fingerprint():
    stamped = asset_versions.version_assets(TEMPLATE)
    fingerprint = asset_versions.asset_fingerprint("vendor/zxing-library-0.23.0.min.js")
    assert fingerprint and f'src="/assets/vendor/zxing-library-0.23.0.min.js?v={fingerprint}"' in stamped
    assert fingerprint == PINNED_SHA256[:12]
    # A request with that fingerprint is cached for a year, like every other fingerprinted script.
    assert asset_versions.asset_cache_control(
        "/assets/vendor/zxing-library-0.23.0.min.js", fingerprint) == asset_versions.IMMUTABLE


def test_the_fallback_loads_only_without_barcode_detector_and_only_from_the_scanners_slab_paths():
    helper = (STATIC / "slab-barcode-fallback.js").read_text(encoding="utf-8")
    assert 'if ("BarcodeDetector" in globalThis) return null;' in helper
    assert 'document.getElementById("dr-slab-barcode-reader")' in helper
    assert "https://" not in helper.split("*/", 1)[1]                      # self-hosted only, no CDN
    flow = (STATIC / "scanner-flow.js").read_text(encoding="utf-8")
    owner = (STATIC / "owner-recognition.js").read_text(encoding="utf-8")
    assert flow.count("DropRateSlabBarcode") == 1 and owner.count("DropRateSlabBarcode") == 1
    slab_qr = flow[flow.index("async captureSlabQr()"):flow.index("manualSlab(parsed = {})")]
    assert "DropRateSlabBarcode" in slab_qr
    ensure = owner[owner.index("async function ownerSlabEnsureQrDetector"):owner.index("async function ownerSlabDetectQr")]
    assert "DropRateSlabBarcode" in ensure
