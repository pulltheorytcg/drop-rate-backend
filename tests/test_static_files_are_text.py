"""7 Dec 2026: a NUL byte written into scanner-flow.js made git and grep treat it as binary (diffs went
blind). Every static script, page and style stays plain text."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_static_files_have_no_nul_bytes():
    files = [p for p in (ROOT / "backend/app/static").rglob("*") if p.suffix in {".js", ".css", ".html"}]
    assert files
    assert [str(p.relative_to(ROOT)) for p in files if b"\x00" in p.read_bytes()] == []
