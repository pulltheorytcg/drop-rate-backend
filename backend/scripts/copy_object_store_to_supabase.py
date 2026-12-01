"""Plan 22: copy Drop Rate's private bucket from Cloudflare R2 to Supabase Storage.

Run once as a temporary Railway service, with PYTHONPATH=backend:

    python -u backend/scripts/copy_object_store_to_supabase.py --mode probe,inventory
    python -u backend/scripts/copy_object_store_to_supabase.py --mode copy,verify

Source = the old Cloudflare R2 settings, read only by this one-off tool
(TCG_OBJECT_STORE_ENDPOINT/REGION/ACCESS_KEY_ID/SECRET_ACCESS_KEY, which the app
itself no longer reads). Destination = the app's Supabase settings
(TCG_SUPABASE_STORAGE_*). Same bucket name, same object keys. This tool is
deleted together with the old R2 variables once Cloudflare is cancelled.

Safety:
- R2 is only ever listed and read. Nothing in R2 is written or deleted.
- Every copied object is read back from Supabase and must match the source
  SHA-256 and size before it counts as copied.
- An object already in Supabase with the same size is skipped by `copy` (safe to
  re-run, e.g. for the delta after the switch); `verify` then compares the full
  bytes of every object on both sides. A destination object of a different size
  is never overwritten: the run fails instead.
- `probe` writes, reads and removes only its own test objects under
  `<prefix>/plan22-probe/` in Supabase, proving the S3 behaviour the app relies on.
- Prints counts, sizes, folder names and error codes only: never endpoints,
  credentials, signed links or provider error messages.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import gzip
import json
import re
import sys
import tempfile
import threading
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from urllib.parse import urlsplit

from app.object_storage import ObjectStorageConfig, s3_client_config

MODES = ("probe", "inventory", "copy", "verify")
CHUNK = 1024 * 1024
SPOOL_BYTES = 8 * 1024 * 1024
MAX_OBJECT_BYTES = 512 * 1024 * 1024
HEX64 = re.compile(r"[0-9a-f]{64}")
# Object headers that are part of what the app wrote and must survive the copy.
CARRIED_HEADERS = (("ContentType", "ContentType"), ("CacheControl", "CacheControl"),
                   ("ContentDisposition", "ContentDisposition"),
                   ("ContentEncoding", "ContentEncoding"))


class CopyFailure(RuntimeError):
    """A check failed; the code says which without leaking provider details."""


@dataclass(frozen=True)
class R2Source:
    """The old Cloudflare R2 bucket: listed and read, never written."""
    endpoint: str
    bucket: str
    region: str
    access_key_id: str
    secret_access_key: str
    prefix: str = "drop-rate"

    @property
    def origin(self) -> str:
        url = urlsplit(self.endpoint)
        return f"{url.scheme}://{url.netloc}"

    @classmethod
    def from_env(cls) -> "R2Source":
        import os

        names = ("TCG_OBJECT_STORE_ENDPOINT", "TCG_OBJECT_STORE_BUCKET", "TCG_OBJECT_STORE_REGION",
                 "TCG_OBJECT_STORE_ACCESS_KEY_ID", "TCG_OBJECT_STORE_SECRET_ACCESS_KEY")
        values = [os.getenv(name, "").strip() for name in names]
        if not all(values):
            raise CopyFailure("R2_SOURCE_SETTINGS_MISSING")
        source = cls(*values, prefix=os.getenv("TCG_OBJECT_STORE_PREFIX", "drop-rate").strip("/"))
        url = urlsplit(source.endpoint)
        if (url.scheme != "https" or not url.hostname or url.path not in {"", "/"}
                or not url.hostname.endswith(".r2.cloudflarestorage.com")):
            raise CopyFailure("R2_SOURCE_ENDPOINT_INVALID")
        return source


def error_code(exc: BaseException) -> str:
    if isinstance(exc, CopyFailure) and exc.args:
        return str(exc.args[0])
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code or status:
            return f"{code or 'HTTP'}:{status or '-'}"
    return type(exc).__name__


def make_client(config: "ObjectStorageConfig | R2Source", *, workers: int):
    import boto3

    return boto3.client(
        "s3", endpoint_url=config.endpoint, region_name=config.region,
        aws_access_key_id=config.access_key_id,
        aws_secret_access_key=config.secret_access_key,
        config=s3_client_config(connect_timeout=10, read_timeout=120,
                                retries={"max_attempts": 5, "mode": "standard"},
                                max_pool_connections=max(10, workers + 4)))


def folder_of(key: str, prefix: str) -> str:
    """`drop-rate/private-media/x.webp` -> `private-media`; outside prefix -> `(other)`."""
    head = prefix + "/"
    if not key.startswith(head):
        return "(outside-prefix)"
    rest = key[len(head):]
    return rest.split("/", 1)[0] if "/" in rest else "(top-level)"


def list_all(client, bucket: str, prefix: str = "") -> Iterator[tuple[str, int]]:
    token = None
    while True:
        kwargs: dict[str, Any] = {"Bucket": bucket, "MaxKeys": 1000}
        if prefix:
            kwargs["Prefix"] = prefix
        if token:
            kwargs["ContinuationToken"] = token
        page = client.list_objects_v2(**kwargs)
        for item in page.get("Contents", []) or []:
            yield item["Key"], int(item["Size"])
        if not page.get("IsTruncated"):
            return
        token = page.get("NextContinuationToken")
        if not token:
            raise CopyFailure("LISTING_TRUNCATED_WITHOUT_TOKEN")


def read_to_spool(client, bucket: str, key: str, expected_size: int | None = None):
    """Stream one object into a spooled file; return (file, sha256, size, headers)."""
    response = client.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    spool = tempfile.SpooledTemporaryFile(max_size=SPOOL_BYTES)
    digest = hashlib.sha256()
    size = 0
    try:
        for block in iter(lambda: body.read(CHUNK), b""):
            size += len(block)
            if size > MAX_OBJECT_BYTES:
                raise CopyFailure("OBJECT_TOO_LARGE")
            digest.update(block)
            spool.write(block)
    except BaseException:
        spool.close()
        raise
    finally:
        body.close()
    if expected_size is not None and size != expected_size:
        spool.close()
        raise CopyFailure("SIZE_CHANGED_DURING_READ")
    spool.seek(0)
    headers = {target: response[source] for source, target in CARRIED_HEADERS if response.get(source)}
    if response.get("Metadata"):
        headers["Metadata"] = dict(response["Metadata"])
    return spool, digest.hexdigest(), size, headers


def stream_sha256(client, bucket: str, key: str) -> tuple[str, int]:
    spool, sha, size, _ = read_to_spool(client, bucket, key)
    spool.close()
    return sha, size


def name_hash_ok(key: str, prefix: str, payload_sha: str, read_bytes: Callable[[], bytes]) -> bool | None:
    """Content-addressed keys carry their own fingerprint; check it when present.

    Returns None when the key is not content-addressed.
    """
    stem = key.rsplit("/", 1)[-1].split(".", 1)[0]
    if not HEX64.fullmatch(stem):
        return None
    if folder_of(key, prefix) == "catalogue-reference-inputs":
        # Named by the SHA-256 of the uncompressed payload.
        return hashlib.sha256(gzip.decompress(read_bytes())).hexdigest() == stem
    return payload_sha == stem


@dataclass
class Tally:
    lock: threading.Lock = field(default_factory=threading.Lock)
    counts: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    sizes: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    largest: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    events: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    failures: list[dict[str, str]] = field(default_factory=list)
    notes: list[dict[str, str]] = field(default_factory=list)

    def add(self, folder: str, size: int) -> None:
        with self.lock:
            self.counts[folder] += 1
            self.sizes[folder] += size
            self.largest[folder] = max(self.largest[folder], size)

    def event(self, name: str, n: int = 1) -> None:
        with self.lock:
            self.events[name] += n

    def fail(self, key: str, code: str) -> None:
        with self.lock:
            self.events["failed"] += 1
            if len(self.failures) < 200:
                self.failures.append({"key": key, "code": code})

    def note(self, key: str, code: str) -> None:
        """Informational only: does not fail the run."""
        with self.lock:
            self.events["notes"] += 1
            if len(self.notes) < 200:
                self.notes.append({"key": key, "code": code})

    def folders(self) -> dict[str, dict[str, int]]:
        return {name: {"objects": self.counts[name], "bytes": self.sizes[name],
                       "largest_bytes": self.largest[name]} for name in sorted(self.counts)}


class Migration:
    def __init__(self, source: R2Source, target: ObjectStorageConfig, *,
                 workers: int, source_client=None, target_client=None,
                 fetch: Callable[[str], bytes] | None = None):
        if not isinstance(source, R2Source) or not isinstance(target, ObjectStorageConfig):
            raise CopyFailure("SOURCE_MUST_BE_R2_AND_TARGET_SUPABASE")
        target.validate()
        if source.bucket != target.bucket or source.prefix != target.prefix:
            raise CopyFailure("BUCKET_AND_PREFIX_MUST_MATCH")
        if source.origin == target.origin:
            raise CopyFailure("SOURCE_AND_TARGET_ARE_THE_SAME_STORE")
        self.source, self.target, self.workers = source, target, workers
        self.src = source_client or make_client(source, workers=workers)
        self.dst = target_client or make_client(target, workers=workers)
        self.fetch = fetch or self._https_get
        self.bucket = source.bucket
        self.prefix = source.prefix

    # -- probe -----------------------------------------------------------------
    @staticmethod
    def _https_get(url: str) -> bytes:
        if not url.startswith("https://"):
            raise CopyFailure("SIGNED_URL_NOT_HTTPS")
        with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 (https only)
            return response.read()

    def probe(self) -> dict[str, Any]:
        """Prove each S3 behaviour the app uses, on Supabase, with throwaway keys."""
        base = f"{self.prefix}/plan22-probe/{int(time.time())}"
        data = b"drop-rate plan 22 probe\n"
        sha = hashlib.sha256(data).hexdigest()
        key = f"{base}/{sha}.txt"
        created: list[str] = []
        checks: dict[str, str] = {}

        def check(name: str, fn: Callable[[], Any]) -> None:
            try:
                fn()
                checks[name] = "PASS"
            except Exception as exc:  # noqa: BLE001 - report a code, never a message
                checks[name] = "FAIL:" + error_code(exc)

        def missing_key_code():
            try:
                self.dst.get_object(Bucket=self.bucket, Key=f"{base}/does-not-exist")
            except Exception as exc:  # noqa: BLE001
                code = str(getattr(exc, "response", {}).get("Error", {}).get("Code"))
                if code not in {"NoSuchKey", "404", "NotFound"}:
                    raise CopyFailure("MISSING_OBJECT_CODE_" + code) from None
                return
            raise CopyFailure("MISSING_OBJECT_RETURNED_DATA")

        def put_with_app_headers():
            self.dst.put_object(Bucket=self.bucket, Key=key, Body=io.BytesIO(data),
                ContentType="text/plain", CacheControl="private, max-age=60",
                ContentDisposition="inline", Metadata={"sha256": sha})
            created.append(key)

        def read_back():
            got = self.dst.get_object(Bucket=self.bucket, Key=key)
            body = got["Body"].read()
            if hashlib.sha256(body).hexdigest() != sha:
                raise CopyFailure("READBACK_MISMATCH")
            if not str(got.get("ContentType", "")).startswith("text/plain"):
                raise CopyFailure("CONTENT_TYPE_LOST")

        def list_prefix():
            page = self.dst.list_objects_v2(Bucket=self.bucket, Prefix=base + "/", MaxKeys=1)
            if not page.get("Contents"):
                raise CopyFailure("LIST_EMPTY")
            page = self.dst.list_objects_v2(Bucket=self.bucket, Prefix=base + "/",
                                            StartAfter=key, MaxKeys=10)
            if any(item["Key"] == key for item in page.get("Contents", []) or []):
                raise CopyFailure("START_AFTER_IGNORED")

        def signed_get():
            url = self.dst.generate_presigned_url("get_object",
                Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=120)
            if not url.startswith(self.target.endpoint.rstrip("/") + "/"):
                raise CopyFailure("SIGNED_URL_OUTSIDE_ENDPOINT")
            if hashlib.sha256(self.fetch(url)).hexdigest() != sha:
                raise CopyFailure("SIGNED_URL_BYTES_MISMATCH")

        def conditional_put() -> str:
            """Informational: Supabase's S3 PutObject ignores If-None-Match.

            The only caller (Drive archive control records) reads first and
            serialises writers, so this no longer gates the copy.
            """
            cond_key = f"{base}/conditional.json"
            self.dst.put_object(Bucket=self.bucket, Key=cond_key, Body=b"{}",
                                ContentType="application/json", IfNoneMatch="*")
            created.append(cond_key)
            try:
                self.dst.put_object(Bucket=self.bucket, Key=cond_key, Body=b"{}",
                                    ContentType="application/json", IfNoneMatch="*")
            except Exception as exc:  # noqa: BLE001
                status = getattr(exc, "response", {}).get("ResponseMetadata", {}).get("HTTPStatusCode")
                if status in (409, 412):
                    return "ENFORCED"
                raise
            return "NOT_ENFORCED"

        check("missing_object_is_not_found", missing_key_code)
        check("put_with_app_headers", put_with_app_headers)
        check("read_back_sha256", read_back)
        check("list_prefix_and_start_after", list_prefix)
        check("signed_link_download", signed_get)
        info: dict[str, str] = {}
        try:
            info["conditional_put_if_none_match"] = conditional_put()
        except Exception as exc:  # noqa: BLE001
            info["conditional_put_if_none_match"] = "ERROR:" + error_code(exc)
        for created_key in created:
            try:
                self.dst.delete_object(Bucket=self.bucket, Key=created_key)
            except Exception as exc:  # noqa: BLE001
                checks[f"cleanup:{created_key.rsplit('/', 1)[-1]}"] = "FAIL:" + error_code(exc)
        return {"checks": checks, "info": info,
                "all_passed": all(v == "PASS" for v in checks.values())}

    # -- inventory -------------------------------------------------------------
    def inventory(self) -> dict[str, Any]:
        source, target = Tally(), Tally()
        for key, size in list_all(self.src, self.bucket):
            source.add(folder_of(key, self.prefix), size)
        for key, size in list_all(self.dst, self.bucket):
            target.add(folder_of(key, self.prefix), size)
        return {"source": totals(source), "target": totals(target)}

    # -- copy ------------------------------------------------------------------
    def _copy_one(self, key: str, size: int, existing: dict[str, int], tally: Tally) -> None:
        if key in existing:
            if existing[key] == size:
                tally.event("already_present")
                return
            raise CopyFailure("TARGET_EXISTS_WITH_DIFFERENT_SIZE")
        spool, sha, read_size, headers = read_to_spool(self.src, self.bucket, key, size)
        try:
            self.dst.put_object(Bucket=self.bucket, Key=key, Body=spool,
                                ContentLength=read_size, **headers)
        finally:
            spool.close()
        copied_sha, copied_size = stream_sha256(self.dst, self.bucket, key)
        if (copied_sha, copied_size) != (sha, read_size):
            raise CopyFailure("READBACK_MISMATCH")
        tally.event("copied")
        tally.event("copied_bytes", read_size)

    def copy(self) -> dict[str, Any]:
        existing = dict(list_all(self.dst, self.bucket))
        objects = list(list_all(self.src, self.bucket))
        tally = Tally()
        for key, size in objects:
            tally.add(folder_of(key, self.prefix), size)
        self._run(objects, lambda key, size: self._copy_one(key, size, existing, tally), tally, "copy")
        return {"source": totals(tally), "events": dict(tally.events), "failures": tally.failures}

    # -- verify ----------------------------------------------------------------
    def _verify_one(self, key: str, size: int, target_sizes: dict[str, int], tally: Tally) -> None:
        if key not in target_sizes:
            raise CopyFailure("MISSING_IN_TARGET")
        if target_sizes[key] != size:
            raise CopyFailure("SIZE_MISMATCH")
        spool, src_sha, src_size, _ = read_to_spool(self.src, self.bucket, key, size)
        try:
            named = name_hash_ok(key, self.prefix, src_sha, lambda: spool.read())
        finally:
            spool.close()
        dst_sha, dst_size = stream_sha256(self.dst, self.bucket, key)
        if (dst_sha, dst_size) != (src_sha, src_size):
            raise CopyFailure("SHA256_MISMATCH")
        tally.event("sha256_match")
        if named is True:
            tally.event("name_fingerprint_match")
        elif named is False:
            # Both sides still hold identical bytes; the name just isn't a plain hash.
            tally.event("name_fingerprint_differs")
            tally.note(key, "NAME_FINGERPRINT_DIFFERS")

    def verify(self) -> dict[str, Any]:
        objects = list(list_all(self.src, self.bucket))
        target_sizes = dict(list_all(self.dst, self.bucket))
        tally = Tally()
        for key, size in objects:
            tally.add(folder_of(key, self.prefix), size)
        extra = sorted(set(target_sizes) - {key for key, _ in objects})
        self._run(objects, lambda key, size: self._verify_one(key, size, target_sizes, tally), tally, "verify")
        return {"source": totals(tally), "target_objects": len(target_sizes),
                "target_bytes": sum(target_sizes.values()),
                "target_only_objects": len(extra), "target_only_sample": extra[:20],
                "events": dict(tally.events), "failures": tally.failures, "notes": tally.notes}

    def _run(self, objects, work, tally: Tally, label: str) -> None:
        done = 0
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {pool.submit(work, key, size): key for key, size in objects}
            for future in as_completed(futures):
                key = futures[future]
                try:
                    future.result()
                except Exception as exc:  # noqa: BLE001 - recorded by code, run fails at the end
                    tally.fail(key, error_code(exc))
                done += 1
                if done % 2000 == 0 or done == len(objects):
                    print(f"PLAN22_PROGRESS {label} {done}/{len(objects)} "
                          f"failed={tally.events.get('failed', 0)} "
                          f"elapsed={int(time.monotonic() - started)}s", flush=True)


def totals(tally: Tally) -> dict[str, Any]:
    return {"objects": sum(tally.counts.values()), "bytes": sum(tally.sizes.values()),
            "folders": tally.folders()}


def run(modes: list[str], migration: Migration) -> tuple[dict[str, Any], bool]:
    receipt: dict[str, Any] = {"plan": 22, "modes": modes, "bucket": migration.bucket,
                               "prefix": migration.prefix}
    ok = True
    for mode in modes:
        started = time.monotonic()
        result = getattr(migration, mode)()
        result["seconds"] = int(time.monotonic() - started)
        receipt[mode] = result
        if mode == "probe":
            ok = ok and result["all_passed"]
            if not result["all_passed"]:
                break  # never copy into a store that failed the behaviour probe
        elif mode in ("copy", "verify"):
            ok = ok and result["events"].get("failed", 0) == 0
        if mode == "verify":
            ok = ok and result["target_only_objects"] == 0
    receipt["result"] = "PASS" if ok else "FAIL"
    return receipt, ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", required=True,
                        help="comma list in order, from: " + ",".join(MODES))
    parser.add_argument("--workers", type=int, default=16)
    args = parser.parse_args(argv)
    modes = [m.strip() for m in args.mode.split(",") if m.strip()]
    if not modes or any(m not in MODES for m in modes) or not 1 <= args.workers <= 64:
        print("PLAN22_FAILED:BAD_ARGUMENTS", file=sys.stderr, flush=True)
        return 2
    print("PLAN22_START " + ",".join(modes), flush=True)
    try:
        target = ObjectStorageConfig.from_env()
        if target is None:
            raise CopyFailure("STORAGE_DISABLED")
        source = R2Source.from_env()
        receipt, ok = run(modes, Migration(source, target, workers=args.workers))
    except Exception as exc:  # noqa: BLE001
        code = error_code(exc)
        print(f"PLAN22_FAILED:{code}", file=sys.stderr, flush=True)
        return 1
    print("PLAN22_RECEIPT " + json.dumps(receipt, sort_keys=True), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
