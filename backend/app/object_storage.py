"""Optional S3-compatible cold storage for verified Drop Rate files.

This module never stores login details or inventory ownership. Current prices
remain authoritative in Postgres; bounded reference-input copies can support
verified catalogue delivery. It never deletes an object or a database row,
except kept scan photos under ``scan-photos/`` (``delete_scan_photo``, retention
cleanup only). All uploads are private by default;
public image delivery needs a separate rights and CDN approval workflow.
"""
from __future__ import annotations

import hashlib
import gzip
import io
import os
import re
import time
from collections import OrderedDict
from functools import lru_cache
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


class ObjectStorageError(RuntimeError):
    """A storage operation could not be verified; no cleanup is authorised."""


# The same immutable, rights-checked public reference image appears in many
# owner-scoped browse responses. Reusing a short-lived signed link lets the
# browser reuse its private HTTP cache without extending the S3 grant lifetime.
MEDIA_SIGN_CACHE_TTL_SECONDS = 300
MEDIA_SIGN_CACHE_MAX_ENTRIES = 2048


# Postage labels attached to sold order lines (order_labels.py). They show the
# buyer's name and address, so they are stored privately and never signed.
ORDER_LABEL_MAX_BYTES = 5_000_000
ORDER_LABEL_TYPES = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg"}


# Scan photos kept to measure and tune scanning (owner decision 2 Dec 2026,
# recognition_scan_photos.py). Private like order labels: never signed, never
# public, read back only as bytes by the founder benchmark. This is the one
# prefix the app may delete from (retention cleanup).
SCAN_PHOTO_MAX_BYTES = 12_000_000
SCAN_PHOTO_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
SCAN_FRAME_MAX_BYTES = 400_000   # the pre-read route's own strip limit (live_pre_read.MAX_STRIP_BYTES)
SCAN_FRAMES_PER_SCAN = 5
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def _media_sign_cache_clock() -> float:
    return time.monotonic()


# Plan 22 (Dec 2026): Drop Rate's private bucket lives in Supabase Storage,
# reached through its S3-compatible endpoint. Cloudflare R2 is no longer part
# of the stack. Bucket name, key prefix and every object key are unchanged
# from the R2 era, so no database pointer changed in the move.
SUPABASE_S3_PATH = "/storage/v1/s3"
_ENV_NAMES = (
    "TCG_SUPABASE_STORAGE_ENDPOINT",
    "TCG_OBJECT_STORE_BUCKET",
    "TCG_SUPABASE_STORAGE_REGION",
    "TCG_SUPABASE_STORAGE_ACCESS_KEY_ID",
    "TCG_SUPABASE_STORAGE_SECRET_ACCESS_KEY",
)


def s3_client_config(**overrides: Any):
    """Shared botocore settings for the Supabase S3 endpoint.

    Path-style addressing is what Supabase serves. Newer botocore adds
    optional CRC checksum headers that Supabase Storage does not implement;
    Drop Rate already verifies every object by reading back its SHA-256, so
    send them only where an operation strictly requires one.
    """
    from botocore.config import Config

    options: dict[str, Any] = {
        "signature_version": "s3v4",
        "s3": {"addressing_style": "path"},
        "request_checksum_calculation": "when_required",
        "response_checksum_validation": "when_required",
    }
    options.update(overrides)
    return Config(**options)


@dataclass(frozen=True, slots=True)
class ObjectStorageConfig:
    endpoint: str
    bucket: str
    region: str
    access_key_id: str
    secret_access_key: str
    prefix: str = "drop-rate"

    @classmethod
    def from_env(cls) -> ObjectStorageConfig | None:
        enabled = os.getenv("TCG_OBJECT_STORE_ENABLED", "false").strip().lower()
        if enabled in {"false", "0", "no", "off", ""}:
            return None
        if enabled not in {"true", "1", "yes", "on"}:
            raise ObjectStorageError("TCG_OBJECT_STORE_ENABLED must be true or false")
        values = [os.getenv(name, "").strip() for name in _ENV_NAMES]
        if not all(values):
            missing = ", ".join(name for name, value in zip(_ENV_NAMES, values) if not value)
            raise ObjectStorageError(f"Missing object storage configuration: {missing}")
        prefix = os.getenv("TCG_OBJECT_STORE_PREFIX", "drop-rate").strip("/")
        config = cls(*values, prefix=prefix)
        config.validate()
        return config

    @property
    def origin(self) -> str:
        """Scheme and host only: for browser CSP and archive receipts."""
        url = urlsplit(self.endpoint)
        return f"{url.scheme}://{url.netloc}"

    @property
    def endpoint_path(self) -> str:
        return urlsplit(self.endpoint).path.rstrip("/")

    def validate(self) -> None:
        url = urlsplit(self.endpoint)
        # Only Supabase Storage's S3 endpoint for a project is accepted.
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.port is not None or url.query or url.fragment
                or url.path.rstrip("/") != SUPABASE_S3_PATH
                or not url.hostname.endswith(".supabase.co")):
            raise ObjectStorageError(
                "Object storage endpoint must be the Supabase HTTPS S3 endpoint "
                "(https://<project>.storage.supabase.co/storage/v1/s3)")
        if not self.bucket or any(character in self.bucket for character in "/\\ \r\n"):
            raise ObjectStorageError("Invalid object storage bucket name")
        if not self.prefix or not all(char.isalnum() or char in "-_" for char in self.prefix):
            raise ObjectStorageError("Invalid object storage key prefix")


def legacy_storage_origins() -> frozenset[str]:
    """Origins named by archive manifests written before plan 22.

    Those manifests record the store that wrote them. Their bytes were copied
    into Supabase with identical keys and SHA-256-verified, so a manifest that
    names a listed origin is still accepted. This is a string match on old
    records only: nothing connects to these origins.
    """
    raw = os.getenv("TCG_OBJECT_STORE_LEGACY_ORIGINS", "")
    origins = set()
    for item in raw.split(","):
        item = item.strip().rstrip("/")
        if not item:
            continue
        url = urlsplit(item)
        if url.scheme != "https" or not url.hostname or url.path or url.query or url.fragment:
            raise ObjectStorageError(
                "TCG_OBJECT_STORE_LEGACY_ORIGINS must list bare HTTPS origins")
        origins.add(f"{url.scheme}://{url.netloc}")
    return frozenset(origins)


def sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


class S3ObjectStorage:
    def __init__(self, config: ObjectStorageConfig, *, client: Any = None):
        config.validate()
        self.config = config
        self._injected_client = client is not None
        self._reference_read_client = None
        self._signed_media_cache = OrderedDict()
        if client is None:
            # Import only for enabled storage, so existing deployments stay inert.
            import boto3

            client = boto3.client(
                "s3",
                endpoint_url=config.endpoint,
                region_name=config.region,
                aws_access_key_id=config.access_key_id,
                aws_secret_access_key=config.secret_access_key,
                config=s3_client_config(
                    connect_timeout=5,
                    read_timeout=30,
                    retries={"max_attempts": 3, "mode": "standard"},
                ),
            )
        self.client = client

    def _bounded_reference_client(self):
        """A short, non-retrying read budget for optional catalogue delivery."""
        if self._injected_client:
            return self.client
        if self._reference_read_client is None:
            import boto3
            self._reference_read_client = boto3.client(
                's3', endpoint_url=self.config.endpoint, region_name=self.config.region,
                aws_access_key_id=self.config.access_key_id,
                aws_secret_access_key=self.config.secret_access_key,
                config=s3_client_config(connect_timeout=1, read_timeout=2,
                    retries={'total_max_attempts': 1, 'mode': 'standard'}))
        return self._reference_read_client

    def _reference_snapshot_key(self, digest: str) -> str:
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise ObjectStorageError('Invalid reference snapshot digest')
        return f'{self.config.prefix}/catalogue-reference-inputs/{digest}.json.gz'

    def put_verified_reference_snapshot(self, payload: bytes) -> dict:
        """Store a trusted owner-free projection at its uncompressed content hash.

        The cache producer validates the closed schema. No caller-selected key,
        public URL, arbitrary local path or database mutation is accepted here.
        """
        if not isinstance(payload, bytes) or not 0 < len(payload) <= 4_000_000:
            raise ObjectStorageError('Reference snapshot exceeds the raw byte bound')
        digest = hashlib.sha256(payload).hexdigest()
        key = self._reference_snapshot_key(digest)
        output = io.BytesIO()
        with gzip.GzipFile(filename='', fileobj=output, mode='wb', compresslevel=6, mtime=0) as archive:
            archive.write(payload)
        compressed = output.getvalue()
        if len(compressed) > 2_000_000:
            raise ObjectStorageError('Reference snapshot exceeds the compressed byte bound')
        compressed_digest = hashlib.sha256(compressed).hexdigest()
        try:
            self._verify_remote_file(key, compressed_digest, len(compressed))
        except ObjectStorageError:
            raise
        except Exception as exc:
            response = getattr(exc, 'response', {})
            code = response.get('Error', {}).get('Code') if isinstance(response, dict) else None
            if str(code) not in {'NoSuchKey', '404', 'NotFound'}:
                raise ObjectStorageError('Unable to establish reference snapshot state') from exc
            self.client.put_object(Bucket=self.config.bucket, Key=key,
                Body=io.BytesIO(compressed), ContentType='application/gzip',
                Metadata={'sha256': compressed_digest, 'payload-sha256': digest})
            self._verify_remote_file(key, compressed_digest, len(compressed))
        return {'key': key, 'sha256': digest, 'size_bytes': len(compressed),
                'compressed_sha256': compressed_digest, 'verified': True}

    def read_verified_reference_snapshot(self, expected_sha256: str) -> bytes:
        """Read only the raw content hash selected by a current database check.

        The authenticated route receives bytes, never a signed archive URL.
        Decompression is bounded and the complete raw payload must match the
        independently obtained database fingerprint before it can be used.
        """
        key = self._reference_snapshot_key(expected_sha256)
        try:
            response = self._bounded_reference_client().get_object(
                Bucket=self.config.bucket, Key=key)
            body = response['Body']
            compressed = bytearray()
            try:
                while True:
                    chunk = body.read(min(65536, 2_000_001 - len(compressed)))
                    if not chunk:
                        break
                    compressed.extend(chunk)
                    if len(compressed) > 2_000_000:
                        raise ObjectStorageError('Reference snapshot exceeds the compressed byte bound')
            finally:
                body.close()
            with gzip.GzipFile(fileobj=io.BytesIO(compressed), mode='rb') as archive:
                payload = archive.read(4_000_001)
            if (not 0 < len(payload) <= 4_000_000
                    or hashlib.sha256(payload).hexdigest() != expected_sha256):
                raise ObjectStorageError('Reference snapshot failed raw SHA-256 verification')
            return payload
        except ObjectStorageError:
            raise
        except Exception as exc:
            raise ObjectStorageError('Reference snapshot unavailable or invalid') from exc

    def connectivity(self) -> None:
        """Verify bucket-scoped object listing without requiring account-level admin rights."""
        self.client.list_objects_v2(
            Bucket=self.config.bucket,
            Prefix=f"{self.config.prefix}/",
            MaxKeys=1,
        )

    def _verify_remote_file(self, key: str, expected_sha256: str, expected_size: int) -> None:
        """Read the *actual remote bytes*, not just untrusted ETag or metadata."""
        response = self.client.get_object(Bucket=self.config.bucket, Key=key)
        digest = hashlib.sha256()
        size = 0
        body = response["Body"]
        try:
            for block in iter(lambda: body.read(1024 * 1024), b""):
                size += len(block)
                digest.update(block)
                if size > expected_size:
                    raise ObjectStorageError("Remote object length differs from source")
        finally:
            body.close()
        if size != expected_size or digest.hexdigest() != expected_sha256:
            raise ObjectStorageError("Remote object failed byte-for-byte SHA-256 verification")

    def download_verified_file(self, key: str, target: Path, *, expected_sha256: str, expected_size: int) -> None:
        """Download a bounded private archive for typed restore verification.

        Only trusted worker-created paths and content-addressed history keys are
        accepted. Never use this as a public arbitrary-object download endpoint.
        """
        history_pattern = (
            re.escape(f"{self.config.prefix}/reference-history/")
            + re.escape(expected_sha256)
            + r"\.(?:ndjson\.gz|manifest\.json|json)"
        ) if isinstance(expected_sha256, str) else ""
        export_pattern = (
            re.escape(f"{self.config.prefix}/exports/")
            + re.escape(expected_sha256)
            + r"\.(?:ndjson\.gz|manifest\.json)"
        ) if isinstance(expected_sha256, str) else ""
        if (not isinstance(expected_sha256, str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
                or not isinstance(key, str)
                or not (re.fullmatch(history_pattern, key)
                        or re.fullmatch(export_pattern, key))):
            raise ObjectStorageError("Invalid private archive object identity")
        if type(expected_size) is not int or not 0 < expected_size <= 130_000_000:
            raise ObjectStorageError("Invalid bounded archive size")
        if target.exists() or target.is_symlink():
            raise ObjectStorageError("Archive download destination must be new")
        digest, size = hashlib.sha256(), 0
        response = self.client.get_object(Bucket=self.config.bucket, Key=key)
        body = response["Body"]
        try:
            with target.open("xb") as output:
                for block in iter(lambda: body.read(1024 * 1024), b""):
                    size += len(block)
                    if size > expected_size:
                        raise ObjectStorageError("Downloaded archive length differs")
                    digest.update(block)
                    output.write(block)
            if size != expected_size or digest.hexdigest() != expected_sha256:
                raise ObjectStorageError("Downloaded archive failed SHA-256 verification")
        finally:
            body.close()

    def put_verified_file(
        self,
        path: Path,
        *,
        category: str,
        content_type: str,
    ) -> dict[str, str | int]:
        """Upload a content-addressed file, read back and verify; never delete.

        Files must be created and validated by trusted backend workers; do not
        accept arbitrary client paths or categories through HTTP endpoints.
        """
        if category not in {"reference-history", "exports", "private-media"}:
            raise ObjectStorageError("Unsupported private storage category")
        if not path.is_file() or path.is_symlink():
            raise ObjectStorageError("Source must be a regular file")
        digest, size = sha256_file(path)
        if size == 0:
            raise ObjectStorageError("Refusing to archive an empty file")
        suffix = "".join(path.suffixes)[-20:]
        if not suffix or any(character not in ".abcdefghijklmnopqrstuvwxyz0123456789" for character in suffix.lower()):
            raise ObjectStorageError("Invalid source file extension")
        key = f"{self.config.prefix}/{category}/{digest}{suffix.lower()}"
        # Reusing a digest key is idempotent, but still verify the remote bytes.
        try:
            self._verify_remote_file(key, digest, size)
        except ObjectStorageError:
            # An existing corrupted object must not be overwritten automatically.
            raise
        except Exception as exc:
            response = getattr(exc, "response", {})
            error_code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
            if str(error_code) not in {"NoSuchKey", "404", "NotFound"}:
                raise ObjectStorageError("Unable to establish remote object state") from exc
            with path.open("rb") as source:
                self.client.put_object(
                    Bucket=self.config.bucket,
                    Key=key,
                    Body=source,
                    ContentType=content_type,
                    Metadata={"sha256": digest},
                )
            self._verify_remote_file(key, digest, size)
        return {"key": key, "size_bytes": size, "sha256": digest, "verified": True}

    def put_verified_media(self, data: bytes) -> dict[str, str | int | bool]:
        """Upload a bounded, already decoded WebP to the *private* media area.

        Source ownership and reproduction rights must be checked by the caller;
        neither a successful upload nor an R2 object ever grants publication.
        """
        if not isinstance(data, bytes) or not 0 < len(data) <= 10_000_000:
            raise ObjectStorageError("Media bytes must be nonempty and at most 10 MB")
        if not data.startswith(b"RIFF") or data[8:12] != b"WEBP":
            raise ObjectStorageError("Only validated WebP media may be mirrored")
        digest = hashlib.sha256(data).hexdigest()
        key = f"{self.config.prefix}/private-media/{digest}.webp"
        try:
            self._verify_remote_file(key, digest, len(data))
        except ObjectStorageError:
            raise
        except Exception as exc:
            response = getattr(exc, "response", {})
            code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
            if str(code) not in {"NoSuchKey", "404", "NotFound"}:
                raise ObjectStorageError("Unable to establish private media object state") from exc
            self.client.put_object(
                Bucket=self.config.bucket,
                Key=key,
                Body=io.BytesIO(data),
                ContentType="image/webp",
                ContentDisposition="inline",
                CacheControl="private, max-age=3600",
                Metadata={"sha256": digest},
            )
            self._verify_remote_file(key, digest, len(data))
        return {"key": key, "size_bytes": len(data), "sha256": digest, "verified": True}

    def read_verified_media(self, key: str, *, expected_sha256: str, expected_size: int) -> bytes:
        """Read a database-selected mirror without exposing a private bearer URL.

        Callers must first check current media rights and inventory access. The
        exact content-addressed key, size and bytes are independently verified;
        missing/corrupt objects never authorize writes or a different image.
        """
        if (not isinstance(expected_sha256, str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
                or key != f"{self.config.prefix}/private-media/{expected_sha256}.webp"):
            raise ObjectStorageError("Invalid private media object identity")
        if type(expected_size) is not int or not 0 < expected_size <= 10_000_000:
            raise ObjectStorageError("Invalid bounded media size")
        try:
            response = self._bounded_reference_client().get_object(
                Bucket=self.config.bucket, Key=key)
            body = response["Body"]
            data = bytearray()
            try:
                while True:
                    chunk = body.read(min(65536, expected_size + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > expected_size:
                        raise ObjectStorageError("Mirrored media exceeds its verified size")
            finally:
                body.close()
            if (len(data) != expected_size
                    or hashlib.sha256(data).hexdigest() != expected_sha256
                    or not data.startswith(b"RIFF") or data[8:12] != b"WEBP"):
                raise ObjectStorageError("Mirrored media failed byte-for-byte verification")
            return bytes(data)
        except ObjectStorageError:
            raise
        except Exception as exc:
            raise ObjectStorageError("Mirrored media unavailable or invalid") from exc

    def _order_label_key(self, digest: str, extension: str) -> str:
        if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or extension not in ORDER_LABEL_TYPES):
            raise ObjectStorageError("Invalid order label object identity")
        return f"{self.config.prefix}/order-labels/{digest}.{extension}"

    def put_order_label(self, data: bytes, *, extension: str) -> dict[str, str | int | bool]:
        """Store one postage label privately at its content hash; never delete.

        A label shows the buyer's name and address. The caller has already
        checked the file type by content and the uploader's permission. No
        signed or public link is ever produced for this prefix: the bytes are
        only served back through ``read_order_label`` behind an owner check.
        """
        if not isinstance(data, bytes) or not 0 < len(data) <= ORDER_LABEL_MAX_BYTES:
            raise ObjectStorageError("Label bytes must be nonempty and within the size limit")
        digest = hashlib.sha256(data).hexdigest()
        key = self._order_label_key(digest, extension)
        try:
            self._verify_remote_file(key, digest, len(data))
        except ObjectStorageError:
            raise
        except Exception as exc:
            response = getattr(exc, "response", {})
            code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
            if str(code) not in {"NoSuchKey", "404", "NotFound"}:
                raise ObjectStorageError("Unable to establish order label object state") from exc
            self.client.put_object(
                Bucket=self.config.bucket,
                Key=key,
                Body=io.BytesIO(data),
                ContentType=ORDER_LABEL_TYPES[extension],
                CacheControl="no-store",
                Metadata={"sha256": digest},
            )
            self._verify_remote_file(key, digest, len(data))
        return {"key": key, "size_bytes": len(data), "sha256": digest, "verified": True}

    def read_order_label(self, key: str, *, expected_sha256: str, expected_size: int) -> bytes:
        """Read one database-selected label; the caller checks who may see it first."""
        extension = key.rsplit(".", 1)[-1] if isinstance(key, str) else ""
        if (extension not in ORDER_LABEL_TYPES
                or key != self._order_label_key(expected_sha256, extension)):
            raise ObjectStorageError("Invalid order label object identity")
        if type(expected_size) is not int or not 0 < expected_size <= ORDER_LABEL_MAX_BYTES:
            raise ObjectStorageError("Invalid bounded label size")
        try:
            response = self.client.get_object(Bucket=self.config.bucket, Key=key)
            body = response["Body"]
            data = bytearray()
            try:
                while True:
                    chunk = body.read(min(65536, expected_size + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > expected_size:
                        raise ObjectStorageError("Stored label exceeds its recorded size")
            finally:
                body.close()
            if len(data) != expected_size or hashlib.sha256(data).hexdigest() != expected_sha256:
                raise ObjectStorageError("Stored label failed byte-for-byte verification")
            return bytes(data)
        except ObjectStorageError:
            raise
        except Exception as exc:
            raise ObjectStorageError("Stored label unavailable") from exc

    def scan_photo_key(self, *, owner_id: Any, run_id: Any, content_type: str) -> str:
        extension = SCAN_PHOTO_TYPES.get(content_type)
        owner, run = str(owner_id).lower(), str(run_id).lower()
        if extension is None or not re.fullmatch(_UUID, owner) or not re.fullmatch(_UUID, run):
            raise ObjectStorageError("Invalid scan photo object identity")
        return f"{self.config.prefix}/scan-photos/{owner}/{run}.{extension}"

    def _check_scan_photo_key(self, key: Any) -> str:
        pattern = (re.escape(f"{self.config.prefix}/scan-photos/") + _UUID + "/" + _UUID
                   + r"\.(?:jpg|png|webp)")
        if not isinstance(key, str) or not re.fullmatch(pattern, key):
            raise ObjectStorageError("Invalid scan photo object identity")
        return key

    def put_scan_photo(self, data: bytes, *, owner_id: Any, run_id: Any,
                       content_type: str) -> dict[str, str | int | bool]:
        """Keep one scan photo privately, keyed by owner and scan; read back and verify.

        Retrying the same scan is idempotent. Different bytes already at the key
        are never overwritten. No signed or public link is ever produced for
        this prefix (``signed_media_url`` refuses it).
        """
        if not isinstance(data, bytes) or not 0 < len(data) <= SCAN_PHOTO_MAX_BYTES:
            raise ObjectStorageError("Scan photo bytes must be nonempty and within the size limit")
        key = self.scan_photo_key(owner_id=owner_id, run_id=run_id, content_type=content_type)
        digest = hashlib.sha256(data).hexdigest()
        try:
            self._verify_remote_file(key, digest, len(data))
        except ObjectStorageError:
            raise
        except Exception as exc:
            response = getattr(exc, "response", {})
            code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
            if str(code) not in {"NoSuchKey", "404", "NotFound"}:
                raise ObjectStorageError("Unable to establish scan photo object state") from exc
            self.client.put_object(
                Bucket=self.config.bucket,
                Key=key,
                Body=io.BytesIO(data),
                ContentType=content_type,
                CacheControl="no-store",
                Metadata={"sha256": digest},
            )
            self._verify_remote_file(key, digest, len(data))
        return {"key": key, "size_bytes": len(data), "sha256": digest, "verified": True}

    def read_scan_photo(self, key: str, *, expected_sha256: str, expected_size: int) -> bytes:
        """Read one database-selected kept scan photo as bytes (founder benchmark only)."""
        self._check_scan_photo_key(key)
        if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise ObjectStorageError("Invalid scan photo hash")
        if type(expected_size) is not int or not 0 < expected_size <= SCAN_PHOTO_MAX_BYTES:
            raise ObjectStorageError("Invalid bounded scan photo size")
        try:
            response = self._bounded_reference_client().get_object(Bucket=self.config.bucket, Key=key)
            body = response["Body"]
            data = bytearray()
            try:
                while True:
                    chunk = body.read(min(65536, expected_size + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > expected_size:
                        raise ObjectStorageError("Stored scan photo exceeds its recorded size")
            finally:
                body.close()
            if len(data) != expected_size or hashlib.sha256(data).hexdigest() != expected_sha256:
                raise ObjectStorageError("Stored scan photo failed byte-for-byte verification")
            return bytes(data)
        except ObjectStorageError:
            raise
        except Exception as exc:
            raise ObjectStorageError("Stored scan photo unavailable") from exc

    def delete_scan_photo(self, key: str) -> None:
        """Remove one kept scan photo (retention). Deleting a missing object succeeds."""
        self._check_scan_photo_key(key)
        try:
            self.client.delete_object(Bucket=self.config.bucket, Key=key)
        except Exception as exc:
            response = getattr(exc, "response", {})
            code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
            if str(code) in {"NoSuchKey", "404", "NotFound"}:
                return
            raise ObjectStorageError("Unable to delete scan photo object") from exc

    # --- live pre-read frames kept with a scan (scan bench, 8 Dec 2026) -------------------

    def scan_frame_key(self, *, owner_id: Any, run_id: Any, index: int) -> str:
        owner, run = str(owner_id).lower(), str(run_id).lower()
        if (not re.fullmatch(_UUID, owner) or not re.fullmatch(_UUID, run)
                or type(index) is not int or not 0 <= index < SCAN_FRAMES_PER_SCAN):
            raise ObjectStorageError("Invalid scan frame object identity")
        return f"{self.config.prefix}/scan-frames/{owner}/{run}/{index}.jpg"

    def _check_scan_frame_key(self, key: Any) -> str:
        pattern = (re.escape(f"{self.config.prefix}/scan-frames/") + _UUID + "/" + _UUID
                   + f"/[0-{SCAN_FRAMES_PER_SCAN - 1}]" + r"\.jpg")
        if not isinstance(key, str) or not re.fullmatch(pattern, key):
            raise ObjectStorageError("Invalid scan frame object identity")
        return key

    def put_scan_frame(self, data: bytes, *, owner_id: Any, run_id: Any, index: int) -> dict[str, str | int | bool]:
        """Keep one pre-read strip of a kept scan privately; read back and verify. Never signed or public."""
        if not isinstance(data, bytes) or not 0 < len(data) <= SCAN_FRAME_MAX_BYTES:
            raise ObjectStorageError("Scan frame bytes must be nonempty and within the size limit")
        key = self.scan_frame_key(owner_id=owner_id, run_id=run_id, index=index)
        digest = hashlib.sha256(data).hexdigest()
        try:
            self._verify_remote_file(key, digest, len(data))
        except ObjectStorageError:
            raise
        except Exception as exc:
            response = getattr(exc, "response", {})
            code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
            if str(code) not in {"NoSuchKey", "404", "NotFound"}:
                raise ObjectStorageError("Unable to establish scan frame object state") from exc
            self.client.put_object(
                Bucket=self.config.bucket,
                Key=key,
                Body=io.BytesIO(data),
                ContentType="image/jpeg",
                CacheControl="no-store",
                Metadata={"sha256": digest},
            )
            self._verify_remote_file(key, digest, len(data))
        return {"key": key, "size_bytes": len(data), "sha256": digest, "verified": True}

    def delete_scan_frame(self, key: str) -> None:
        """Remove one kept scan frame (goes with its scan photo). Deleting a missing object succeeds."""
        self._check_scan_frame_key(key)
        try:
            self.client.delete_object(Bucket=self.config.bucket, Key=key)
        except Exception as exc:
            response = getattr(exc, "response", {})
            code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
            if str(code) in {"NoSuchKey", "404", "NotFound"}:
                return
            raise ObjectStorageError("Unable to delete scan frame object") from exc

    def _job_state_key(self, name: str) -> str:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", name):
            raise ObjectStorageError("Invalid job state name")
        return f"{self.config.prefix}/job-state/{name}.json"

    def put_job_state(self, name: str, payload: bytes) -> None:
        """Overwrite one small, private, fixed-name progress record of a founder job.

        Only names chosen in code; never a client-supplied key or a public URL.
        """
        if not isinstance(payload, bytes) or not 0 < len(payload) <= 8_000_000:
            raise ObjectStorageError("Job state must be nonempty and at most 8 MB")
        self.client.put_object(Bucket=self.config.bucket, Key=self._job_state_key(name),
                               Body=io.BytesIO(payload), ContentType="application/json")

    def read_job_state(self, name: str) -> bytes | None:
        """The job's last progress record, or None when it has never been written."""
        try:
            response = self.client.get_object(Bucket=self.config.bucket, Key=self._job_state_key(name))
        except Exception as exc:
            error = getattr(exc, "response", {})
            code = error.get("Error", {}).get("Code") if isinstance(error, dict) else None
            if str(code) in {"NoSuchKey", "404", "NotFound"}:
                return None
            raise ObjectStorageError("Unable to read job state") from exc
        body = response["Body"]
        try:
            data = body.read(8_000_001)
        finally:
            body.close()
        if len(data) > 8_000_000:
            raise ObjectStorageError("Job state exceeds 8 MB")
        return data

    def _price_archive_key(self, source: str, game_id: int, day: str) -> str:
        if (source != "cardmarket-price-guide" or type(game_id) is not int or not 1 <= game_id <= 999
                or not isinstance(day, str) or not re.fullmatch(r"20\d\d-[01]\d-[0-3]\d", day)):
            raise ObjectStorageError("Invalid price archive name")
        return f"{self.config.prefix}/price-archive/{source}/{game_id}/{day}.json.gz"

    def price_archive_exists(self, source: str, game_id: int, day: str) -> bool:
        """Whether that day's file of that game is already kept. Private; never signed."""
        try:
            self.client.head_object(Bucket=self.config.bucket, Key=self._price_archive_key(source, game_id, day))
        except Exception as exc:
            error = getattr(exc, "response", {})
            code = error.get("Error", {}).get("Code") if isinstance(error, dict) else None
            if str(code) in {"NoSuchKey", "404", "NotFound"}:
                return False
            raise ObjectStorageError("Unable to establish price archive object state") from exc
        return True

    def put_price_archive(self, source: str, game_id: int, day: str, payload: bytes) -> dict[str, str | int | bool]:
        """Keep one day's price file of one game, once. A day already kept is never overwritten.

        Fixed names chosen in code only (source, Cardmarket game number, the file's own date).
        The stored bytes are read back and compared before this returns.
        """
        if not isinstance(payload, bytes) or not 0 < len(payload) <= 32_000_000:
            raise ObjectStorageError("Price archive must be nonempty and at most 32 MB")
        key = self._price_archive_key(source, game_id, day)
        if self.price_archive_exists(source, game_id, day):
            return {"key": key, "written": False}
        digest = hashlib.sha256(payload).hexdigest()
        self.client.put_object(Bucket=self.config.bucket, Key=key, Body=io.BytesIO(payload),
                               ContentType="application/gzip", CacheControl="no-store",
                               Metadata={"sha256": digest})
        self._verify_remote_file(key, digest, len(payload))
        return {"key": key, "written": True, "size_bytes": len(payload), "sha256": digest}

    # --- Read back for price history (19 Dec 2026, price_history_reader.py). Read only. ---------

    def reference_history_object_size(self, key: str, expected_sha256: str) -> int:
        """Stored length of one content-addressed reference-history object (head only).

        Only ``<prefix>/reference-history/<sha256>.(ndjson.gz|manifest.json|json)`` keys are
        accepted. The length is a hint for ``download_verified_file``; the bytes are still checked
        against the SHA-256 recorded in the database receipt, so a wrong length simply fails.
        """
        pattern = (re.escape(f"{self.config.prefix}/reference-history/") + re.escape(str(expected_sha256))
                   + r"\.(?:ndjson\.gz|manifest\.json|json)")
        if (not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
                or not isinstance(key, str) or not re.fullmatch(pattern, key)):
            raise ObjectStorageError("Invalid private archive object identity")
        head = self.client.head_object(Bucket=self.config.bucket, Key=key)
        size = head.get("ContentLength") if isinstance(head, dict) else None
        if type(size) is not int or not 0 < size <= 130_000_000:
            raise ObjectStorageError("Invalid bounded archive size")
        return size

    def list_price_archive_days(self, source: str, game_id: int, *, limit: int = 4000) -> list[str]:
        """The days kept for one game (``YYYY-MM-DD``), oldest first. Other names are ignored."""
        prefix = self._price_archive_key(source, game_id, "2000-01-01").rsplit("/", 1)[0] + "/"
        days: list[str] = []
        token = None
        while True:
            arguments = {"Bucket": self.config.bucket, "Prefix": prefix, "MaxKeys": 1000}
            if token:
                arguments["ContinuationToken"] = token
            response = self.client.list_objects_v2(**arguments)
            for item in response.get("Contents") or []:
                match = re.fullmatch(re.escape(prefix) + r"(20\d\d-[01]\d-[0-3]\d)\.json\.gz", str(item.get("Key")))
                if match:
                    days.append(match.group(1))
            if len(days) > limit:
                raise ObjectStorageError("Too many price archive files to list")
            token = response.get("NextContinuationToken") if response.get("IsTruncated") else None
            if not token:
                return sorted(set(days))

    def download_price_archive(self, source: str, game_id: int, day: str, target: Path,
                               *, max_bytes: int = 32_000_000) -> dict[str, str | int]:
        """Download one kept day to a new local file, checked against the SHA-256 recorded at upload.

        ``put_price_archive`` stores the payload's SHA-256 as object metadata. A file without that
        record, or whose bytes differ from it, or longer than ``max_bytes``, is refused.
        """
        key = self._price_archive_key(source, game_id, day)
        if target.exists() or target.is_symlink():
            raise ObjectStorageError("Archive download destination must be new")
        head = self.client.head_object(Bucket=self.config.bucket, Key=key)
        metadata = (head.get("Metadata") or {}) if isinstance(head, dict) else {}
        expected = metadata.get("sha256")
        size = head.get("ContentLength") if isinstance(head, dict) else None
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise ObjectStorageError("Price archive has no recorded SHA-256")
        if type(size) is not int or not 0 < size <= max_bytes:
            raise ObjectStorageError("Price archive size is missing or over the limit")
        digest, length = hashlib.sha256(), 0
        response = self.client.get_object(Bucket=self.config.bucket, Key=key)
        body = response["Body"]
        try:
            with target.open("xb") as output:
                for block in iter(lambda: body.read(1024 * 1024), b""):
                    length += len(block)
                    if length > size:
                        raise ObjectStorageError("Price archive length differs")
                    digest.update(block)
                    output.write(block)
        finally:
            body.close()
        if length != size or digest.hexdigest() != expected:
            raise ObjectStorageError("Price archive failed SHA-256 verification")
        return {"key": key, "sha256": expected, "size_bytes": size}

    def signed_media_url(self, key: str, *, expires_seconds: int = 3600) -> str:
        """Temporary GET for one content-addressed media object, never a bucket.

        Returned URLs are bearer links for approved *public-facing* catalogue
        media only. Do not sign scans, archives or arbitrary client-supplied keys.
        A bounded per-process cache keeps URLs stable for repeat browser visits;
        entries expire well before the signed GET itself does.
        """
        prefix = re.escape(f"{self.config.prefix}/private-media/")
        if not isinstance(key, str) or not re.fullmatch(prefix + r"[0-9a-f]{64}\.webp", key):
            raise ObjectStorageError("Refusing to sign an unrecognised media object key")
        if not isinstance(expires_seconds, int) or not 60 <= expires_seconds <= 3600:
            raise ObjectStorageError("Media link lifetime must be between 1 and 60 minutes")
        cache_key = (key, expires_seconds)
        now = _media_sign_cache_clock()
        cached = self._signed_media_cache.get(cache_key)
        if cached is not None:
            if cached[0] > now:
                self._signed_media_cache.move_to_end(cache_key)
                return cached[1]
            self._signed_media_cache.pop(cache_key, None)
        url = self.client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.config.bucket, "Key": key},
            ExpiresIn=expires_seconds,
        )
        destination = urlsplit(url)
        allowed = urlsplit(self.config.endpoint)
        if (destination.scheme != "https" or destination.hostname != allowed.hostname
                or not destination.path.startswith(self.config.endpoint_path + "/")):
            raise ObjectStorageError("Storage client produced an untrusted signed URL")
        ttl = min(MEDIA_SIGN_CACHE_TTL_SECONDS, expires_seconds // 2)
        self._signed_media_cache[cache_key] = (now + ttl, url)
        self._signed_media_cache.move_to_end(cache_key)
        while len(self._signed_media_cache) > MEDIA_SIGN_CACHE_MAX_ENTRIES:
            self._signed_media_cache.popitem(last=False)
        return url


@lru_cache(maxsize=1)
def configured_object_storage() -> S3ObjectStorage | None:
    """One SDK client per app process; storage configuration changes restart Railway."""
    config = ObjectStorageConfig.from_env()
    return S3ObjectStorage(config) if config else None

