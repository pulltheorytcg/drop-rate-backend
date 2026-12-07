"""Founder download of one private export by key (7 Dec 2026): what can be read, and only by whom."""
from __future__ import annotations

import hashlib
import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import founder_exports as fe
from app.access_control import require_platform_admin_request

ROOT = Path(__file__).resolve().parents[1]
DIGEST = "ab" * 32


def test_only_an_exports_zip_named_by_its_hash_is_a_key():
    assert fe.digest_of(f"drop-rate/exports/{DIGEST}.zip", "drop-rate") == DIGEST
    for bad in (f"drop-rate/private-media/{DIGEST}.webp", f"drop-rate/exports/{DIGEST}.json",
                f"drop-rate/exports/../private-media/{DIGEST}.zip", f"other/exports/{DIGEST}.zip",
                f"drop-rate/exports/{DIGEST[:-1]}.zip", "drop-rate/job-state/strip-reader-pilot-export", ""):
        assert fe.digest_of(bad, "drop-rate") is None, bad


def storage_with(data: bytes):
    class Body(io.BytesIO):
        pass
    calls = []

    def get_object(Bucket, Key):
        calls.append(Key)
        return {"Body": Body(data)}
    return SimpleNamespace(client=SimpleNamespace(get_object=get_object), config=SimpleNamespace(bucket="b")), calls


def test_the_bytes_must_hash_to_the_key_and_stay_under_the_cap(monkeypatch):
    data = b"PK zip bytes"
    good = hashlib.sha256(data).hexdigest()
    storage, calls = storage_with(data)
    assert fe.read_export(storage, f"p/exports/{good}.zip", good) == data and calls == [f"p/exports/{good}.zip"]
    with pytest.raises(HTTPException) as refused:
        fe.read_export(storage, f"p/exports/{DIGEST}.zip", DIGEST)
    assert refused.value.status_code == 409
    monkeypatch.setattr(fe, "MAX_BYTES", 4)
    with pytest.raises(HTTPException):
        fe.read_export(storage, f"p/exports/{good}.zip", good)


def test_platform_admins_only_audited_and_registered():
    assert any(d.dependency is require_platform_admin_request for d in fe.router.dependencies)
    source = (ROOT / "backend/app/founder_exports.py").read_text(encoding="utf-8")
    assert "await require_platform_admin(connection)" in source and "AUDIT_SQL" in source
    assert '"Cache-Control": "no-store"' in source and "put_" not in source and "delete" not in source.lower()
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(founder_exports_router)" in main
    routes = [r.path for r in fe.router.routes]
    assert routes == ["/api/v1/founder/exports/{key:path}"]
