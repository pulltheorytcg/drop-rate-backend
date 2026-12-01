"""Plan 22 copy tool: R2 is only read; Supabase copies are byte-verified."""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import sys
import threading
from pathlib import Path

import pytest

from app.object_storage import ObjectStorageConfig

SCRIPT = Path(__file__).parents[1] / "backend/scripts/copy_object_store_to_supabase.py"
spec = importlib.util.spec_from_file_location("plan22_copy", SCRIPT)
tool = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tool
spec.loader.exec_module(tool)

R2 = "https://account.eu.r2.cloudflarestorage.com"
SUPABASE = "https://projectref.storage.supabase.co/storage/v1/s3"
BUCKET = "drop-rate-private"


class ClientError(Exception):
    def __init__(self, code, status):
        super().__init__(f"secret-bearing provider message {R2}")
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class FakeStore:
    def __init__(self, endpoint, *, read_only=False):
        self.endpoint = endpoint
        self.read_only = read_only
        self.objects: dict[str, tuple[bytes, dict]] = {}
        self.writes: list[str] = []
        self.lock = threading.Lock()
        self.corrupt_puts = False
        self.fail_get: set[str] = set()
        self.missing_code = ("NoSuchKey", 404)
        self.enforce_if_none_match = True

    def put(self, key, data, **headers):
        self.objects[key] = (data, headers)

    def list_objects_v2(self, *, Bucket, MaxKeys, Prefix="", ContinuationToken=None, StartAfter=None):
        assert Bucket == BUCKET
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        if StartAfter:
            keys = [k for k in keys if k > StartAfter]
        start = int(ContinuationToken or 0)
        page = keys[start:start + MaxKeys]
        more = start + MaxKeys < len(keys)
        result = {"Contents": [{"Key": k, "Size": len(self.objects[k][0])} for k in page],
                  "IsTruncated": more}
        if more:
            result["NextContinuationToken"] = str(start + MaxKeys)
        return result

    def get_object(self, *, Bucket, Key):
        assert Bucket == BUCKET
        if Key in self.fail_get:
            raise ClientError("InternalError", 500)
        if Key not in self.objects:
            raise ClientError(*self.missing_code)
        data, headers = self.objects[Key]
        return {"Body": io.BytesIO(data), **headers}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, ContentLength=None, **headers):
        assert Bucket == BUCKET
        if self.read_only:
            raise AssertionError("the R2 source must never be written")
        data = Body if isinstance(Body, bytes) else Body.read()
        if ContentLength is not None:
            assert ContentLength == len(data)
        with self.lock:
            if IfNoneMatch == "*" and self.enforce_if_none_match and Key in self.objects:
                raise ClientError("PreconditionFailed", 412)
            if self.corrupt_puts:
                data = bytes([data[0] ^ 1]) + data[1:]
            self.objects[Key] = (data, headers)
            self.writes.append(Key)

    def delete_object(self, *, Bucket, Key):
        if self.read_only:
            raise AssertionError("the R2 source must never be deleted from")
        self.objects.pop(Key, None)

    def generate_presigned_url(self, operation, *, Params, ExpiresIn):
        return f"{self.endpoint}/{Params['Bucket']}/{Params['Key']}?X-Amz-Signature=t"


def config(kind, endpoint, region, **changes):
    values = dict(endpoint=endpoint, bucket=BUCKET, region=region, access_key_id="key-id",
                  secret_access_key="very-secret")
    values.update(changes)
    return tool.R2Source(**values) if kind == "r2" else ObjectStorageConfig(**values)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def seed(source):
    picture = b"RIFF....WEBPpicture"
    source.put(f"drop-rate/private-media/{sha(picture)}.webp", picture,
               ContentType="image/webp", CacheControl="private, max-age=31536000, immutable",
               Metadata={"sha256": sha(picture)})
    payload = b'{"cards":[1,2,3]}'
    source.put(f"drop-rate/catalogue-reference-inputs/{sha(payload)}.json.gz",
               gzip.compress(payload, mtime=0), ContentType="application/gzip")
    archive = gzip.compress(b'{"row":1}\n', mtime=0)
    source.put(f"drop-rate/reference-history/{sha(archive)}.ndjson.gz", archive,
               ContentType="application/gzip")
    source.put("drop-rate/drive-archive-copy/v1/x/complete/a.json", b"{}",
               ContentType="application/json")


@pytest.fixture
def stores():
    source, target = FakeStore(R2, read_only=True), FakeStore(SUPABASE)
    seed(source)
    return source, target


def migration(stores, **kw):
    source, target = stores

    def fetch(url):
        key = url.split(f"/{BUCKET}/", 1)[1].split("?", 1)[0]
        return target.objects[key][0]

    return tool.Migration(config("r2", R2, "auto"), config("supabase", SUPABASE, "eu-west-2"),
                          workers=4, source_client=source, target_client=target,
                          fetch=kw.pop("fetch", fetch), **kw)


def test_copy_then_verify_moves_every_object_with_headers_and_same_keys(stores):
    source, target = stores
    before = {k: v for k, v in source.objects.items()}
    receipt, ok = tool.run(["inventory", "copy", "verify"], migration(stores))
    assert ok and receipt["result"] == "PASS"
    assert set(target.objects) == set(source.objects)
    for key, (data, headers) in source.objects.items():
        assert target.objects[key][0] == data
        assert target.objects[key][1] == headers
    assert source.objects == before and source.writes == []
    assert receipt["inventory"]["source"]["objects"] == 4
    assert receipt["inventory"]["target"]["objects"] == 0
    assert receipt["copy"]["events"]["copied"] == 4
    assert receipt["verify"]["events"]["sha256_match"] == 4
    # Picture, archive and gzip snapshot names are their own fingerprints.
    assert receipt["verify"]["events"]["name_fingerprint_match"] == 3
    folders = receipt["verify"]["source"]["folders"]
    assert set(folders) == {"private-media", "catalogue-reference-inputs",
                            "reference-history", "drive-archive-copy"}


def test_rerun_is_idempotent_and_picks_up_only_new_objects(stores):
    source, target = stores
    tool.run(["copy"], migration(stores))
    target.writes.clear()
    late = b"written to R2 just before the switch"
    source.put(f"drop-rate/private-media/{sha(late)}.webp", late, ContentType="image/webp")
    receipt, ok = tool.run(["copy", "verify"], migration(stores))
    assert ok
    assert target.writes == [f"drop-rate/private-media/{sha(late)}.webp"]
    assert receipt["copy"]["events"] == {"already_present": 4, "copied": 1, "copied_bytes": len(late)}


def test_readback_mismatch_fails_the_run(stores):
    stores[1].corrupt_puts = True
    receipt, ok = tool.run(["copy"], migration(stores))
    assert not ok and receipt["result"] == "FAIL"
    assert {f["code"] for f in receipt["copy"]["failures"]} == {"READBACK_MISMATCH"}


def test_different_size_in_target_is_never_overwritten(stores):
    source, target = stores
    key = next(k for k in source.objects if "private-media" in k)
    target.put(key, b"short")
    receipt, ok = tool.run(["copy"], migration(stores))
    assert not ok
    assert target.objects[key][0] == b"short"
    assert receipt["copy"]["failures"] == [{"key": key, "code": "TARGET_EXISTS_WITH_DIFFERENT_SIZE"}]


def test_verify_catches_same_size_corruption_missing_and_extra_objects(stores):
    source, target = stores
    tool.run(["copy"], migration(stores))
    key = next(k for k in source.objects if "private-media" in k)
    data, headers = target.objects[key]
    target.objects[key] = (bytes([data[0] ^ 1]) + data[1:], headers)
    gone = next(k for k in source.objects if "reference-history" in k)
    del target.objects[gone]
    target.put("drop-rate/unexpected/extra.bin", b"x")
    receipt, ok = tool.run(["verify"], migration(stores))
    assert not ok
    codes = {f["key"]: f["code"] for f in receipt["verify"]["failures"]}
    assert codes == {key: "SHA256_MISMATCH", gone: "MISSING_IN_TARGET"}
    assert receipt["verify"]["target_only_objects"] == 1


def test_source_errors_are_reported_by_code_only(stores):
    source, _ = stores
    key = next(k for k in source.objects if "drive-archive" in k)
    source.fail_get.add(key)
    receipt, ok = tool.run(["copy"], migration(stores))
    assert not ok
    assert receipt["copy"]["failures"] == [{"key": key, "code": "InternalError:500"}]
    assert R2 not in json.dumps(receipt) and "very-secret" not in json.dumps(receipt)


def test_pagination_covers_more_than_one_listing_page():
    source, target = FakeStore(R2, read_only=True), FakeStore(SUPABASE)
    for index in range(2105):
        data = f"object {index}".encode()
        source.put(f"drop-rate/private-media/{sha(data)}.webp", data, ContentType="image/webp")
    receipt, ok = tool.run(["copy", "verify"], migration((source, target)))
    assert ok and len(target.objects) == 2105
    assert receipt["verify"]["events"]["sha256_match"] == 2105


def test_probe_passes_and_leaves_nothing_behind(stores):
    receipt, ok = tool.run(["probe"], migration(stores))
    assert ok and receipt["probe"]["all_passed"]
    assert set(receipt["probe"]["checks"]) == {
        "missing_object_is_not_found", "put_with_app_headers", "read_back_sha256",
        "list_prefix_and_start_after", "signed_link_download"}
    assert receipt["probe"]["info"] == {"conditional_put_if_none_match": "ENFORCED"}
    assert stores[1].objects == {}


def test_unenforced_if_none_match_is_reported_but_does_not_block(stores):
    # What the real Supabase probe found on 1 Dec 2026: the guard is ignored.
    stores[1].enforce_if_none_match = False
    receipt, ok = tool.run(["probe", "copy", "verify"], migration(stores))
    assert ok
    assert receipt["probe"]["info"] == {"conditional_put_if_none_match": "NOT_ENFORCED"}
    assert not any("plan22-probe" in k for k in stores[1].objects)


@pytest.mark.parametrize("breakage,check", [
    ("missing_code", "missing_object_is_not_found"),
    ("signed_bytes", "signed_link_download"),
])
def test_failed_probe_blocks_the_copy(stores, breakage, check):
    source, target = stores
    kwargs = {}
    if breakage == "missing_code":
        target.missing_code = ("AccessDenied", 403)
    else:
        kwargs["fetch"] = lambda url: b"something else"
    receipt, ok = tool.run(["probe", "copy", "verify"], migration(stores, **kwargs))
    assert not ok and receipt["result"] == "FAIL"
    assert receipt["probe"]["checks"][check].startswith("FAIL:")
    assert "copy" not in receipt and "verify" not in receipt
    assert not any("private-media" in k for k in target.objects)


@pytest.mark.parametrize("source_cfg,target_cfg", [
    (("supabase", SUPABASE, "eu-west-2"), ("supabase", SUPABASE, "eu-west-2")),
    (("r2", R2, "auto"), ("r2", R2, "auto")),
    (("r2", R2, "auto", {"bucket": "other"}), ("supabase", SUPABASE, "eu-west-2")),
    (("r2", R2, "auto", {"prefix": "other"}), ("supabase", SUPABASE, "eu-west-2")),
])
def test_refuses_wrong_direction_or_mismatched_bucket(source_cfg, target_cfg):
    def build(spec):
        return config(*spec[:3], **(spec[3] if len(spec) > 3 else {}))
    with pytest.raises(tool.CopyFailure):
        tool.Migration(build(source_cfg), build(target_cfg), workers=1,
                       source_client=object(), target_client=object())


def test_main_prints_receipt_without_endpoints_or_secrets(monkeypatch, capsys):
    source, target = FakeStore(R2, read_only=True), FakeStore(SUPABASE)
    seed(source)
    env = {"TCG_OBJECT_STORE_ENABLED": "true", "TCG_OBJECT_STORE_ENDPOINT": R2,
           "TCG_OBJECT_STORE_BUCKET": BUCKET, "TCG_OBJECT_STORE_REGION": "auto",
           "TCG_OBJECT_STORE_ACCESS_KEY_ID": "r2-key-id",
           "TCG_OBJECT_STORE_SECRET_ACCESS_KEY": "r2-very-secret",
           "TCG_SUPABASE_STORAGE_ENDPOINT": SUPABASE, "TCG_SUPABASE_STORAGE_REGION": "eu-west-2",
           "TCG_SUPABASE_STORAGE_ACCESS_KEY_ID": "sb-key-id",
           "TCG_SUPABASE_STORAGE_SECRET_ACCESS_KEY": "sb-very-secret"}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("TCG_OBJECT_STORE_PREFIX", raising=False)
    monkeypatch.setattr(tool, "make_client",
                        lambda cfg, workers: source if isinstance(cfg, tool.R2Source) else target)
    assert tool.main(["--mode", "inventory,copy,verify", "--workers", "2"]) == 0
    out = capsys.readouterr()
    text = out.out + out.err
    receipt = json.loads(text.split("PLAN22_RECEIPT ", 1)[1].splitlines()[0])
    assert receipt["result"] == "PASS"
    for secret in ("r2-key-id", "r2-very-secret", "sb-key-id", "sb-very-secret", R2, SUPABASE):
        assert secret not in text


@pytest.mark.parametrize("argv", [["--mode", "delete"], ["--mode", ""], ["--mode", "copy", "--workers", "0"]])
def test_bad_arguments_do_nothing(argv, capsys):
    assert tool.main(argv) == 2
    assert "PLAN22_FAILED:BAD_ARGUMENTS" in capsys.readouterr().err


def test_missing_supabase_settings_fail_before_any_listing(monkeypatch, capsys):
    monkeypatch.setenv("TCG_OBJECT_STORE_ENABLED", "true")
    for name in ("TCG_SUPABASE_STORAGE_ENDPOINT", "TCG_SUPABASE_STORAGE_REGION",
                 "TCG_SUPABASE_STORAGE_ACCESS_KEY_ID", "TCG_SUPABASE_STORAGE_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tool, "make_client", lambda *a, **k: pytest.fail("must not connect"))
    assert tool.main(["--mode", "inventory"]) == 1
    assert "PLAN22_FAILED:" in capsys.readouterr().err


@pytest.mark.parametrize("endpoint", [
    "https://projectref.storage.supabase.co/storage/v1/s3",
    "http://account.eu.r2.cloudflarestorage.com",
    "https://account.eu.r2.cloudflarestorage.com/path",
    "https://evil.example",
])
def test_r2_source_must_be_a_cloudflare_r2_origin(monkeypatch, endpoint):
    for name, value in {"TCG_OBJECT_STORE_ENDPOINT": endpoint, "TCG_OBJECT_STORE_BUCKET": BUCKET,
                        "TCG_OBJECT_STORE_REGION": "auto", "TCG_OBJECT_STORE_ACCESS_KEY_ID": "k",
                        "TCG_OBJECT_STORE_SECRET_ACCESS_KEY": "s"}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(tool.CopyFailure):
        tool.R2Source.from_env()
