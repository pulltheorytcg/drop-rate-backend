"""Plan 22: Drop Rate's private bucket is Supabase Storage only.

Cloudflare R2 is no longer part of the stack: the app reads only the Supabase
settings and refuses any other endpoint. Supabase's S3 endpoint carries a fixed
path, which must not loosen the CSP or signed-link guards.
"""
from __future__ import annotations

import pytest
from fastapi import Request
from fastapi.responses import Response

from app import object_storage
from app.object_storage import (
    ObjectStorageConfig,
    ObjectStorageError,
    S3ObjectStorage,
    legacy_storage_origins,
    s3_client_config,
)
from test_r2_csp import middleware

SUPABASE = "https://projectref.storage.supabase.co/storage/v1/s3"
OLD_R2 = "https://account.eu.r2.cloudflarestorage.com"
MEDIA_KEY = "drop-rate/private-media/" + "a" * 64 + ".webp"

ENV = {
    "TCG_OBJECT_STORE_ENABLED": "true",
    "TCG_OBJECT_STORE_BUCKET": "drop-rate-private",
    "TCG_SUPABASE_STORAGE_ENDPOINT": SUPABASE,
    "TCG_SUPABASE_STORAGE_REGION": "eu-west-2",
    "TCG_SUPABASE_STORAGE_ACCESS_KEY_ID": "sb-key",
    "TCG_SUPABASE_STORAGE_SECRET_ACCESS_KEY": "sb-secret",
}
# Left on Railway until the clean-up after Cloudflare is cancelled; ignored by the app.
OLD_R2_ENV = {
    "TCG_OBJECT_STORE_ENDPOINT": OLD_R2,
    "TCG_OBJECT_STORE_REGION": "auto",
    "TCG_OBJECT_STORE_ACCESS_KEY_ID": "r2-key",
    "TCG_OBJECT_STORE_SECRET_ACCESS_KEY": "r2-secret",
}


@pytest.fixture
def env(monkeypatch):
    for name in ("TCG_OBJECT_STORE_PREFIX", "TCG_OBJECT_STORE_LEGACY_ORIGINS",
                 "TCG_OBJECT_STORE_PROVIDER", *OLD_R2_ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def supabase_config(**changes):
    values = dict(endpoint=SUPABASE, bucket="drop-rate-private", region="eu-west-2",
                  access_key_id="k", secret_access_key="s")
    values.update(changes)
    return ObjectStorageConfig(**values)


def test_reads_only_supabase_settings_with_shared_bucket_and_prefix(env):
    config = ObjectStorageConfig.from_env()
    assert (config.endpoint, config.region, config.access_key_id, config.secret_access_key) == (
        SUPABASE, "eu-west-2", "sb-key", "sb-secret")
    # Same bucket name and key prefix as before: every stored object key stays valid.
    assert (config.bucket, config.prefix) == ("drop-rate-private", "drop-rate")
    assert config.origin == "https://projectref.storage.supabase.co"


def test_old_r2_settings_are_ignored_and_cannot_be_selected(env):
    for name, value in OLD_R2_ENV.items():
        env.setenv(name, value)
    env.setenv("TCG_OBJECT_STORE_PROVIDER", "r2")
    config = ObjectStorageConfig.from_env()
    assert config.endpoint == SUPABASE and config.access_key_id == "sb-key"


def test_missing_supabase_settings_fail_closed_even_with_old_r2_settings(env):
    for name, value in OLD_R2_ENV.items():
        env.setenv(name, value)
    env.delenv("TCG_SUPABASE_STORAGE_ACCESS_KEY_ID")
    with pytest.raises(ObjectStorageError) as error:
        ObjectStorageConfig.from_env()
    message = str(error.value)
    assert "TCG_SUPABASE_STORAGE_ACCESS_KEY_ID" in message
    assert "secret" not in message.replace("SECRET_ACCESS_KEY", "")


def test_storage_disabled_returns_none(env):
    env.setenv("TCG_OBJECT_STORE_ENABLED", "false")
    assert ObjectStorageConfig.from_env() is None


@pytest.mark.parametrize("endpoint", [
    SUPABASE, SUPABASE + "/", "https://projectref.supabase.co/storage/v1/s3",
])
def test_supabase_endpoint_accepted(endpoint):
    supabase_config(endpoint=endpoint).validate()


@pytest.mark.parametrize("endpoint", [
    OLD_R2,
    OLD_R2 + "/storage/v1/s3",
    "http://projectref.storage.supabase.co/storage/v1/s3",
    "https://projectref.storage.supabase.co",
    "https://projectref.storage.supabase.co/storage/v1",
    "https://projectref.storage.supabase.co/storage/v1/s3/drop-rate-private",
    "https://projectref.storage.supabase.co:8443/storage/v1/s3",
    "https://evil.example/storage/v1/s3",
    "https://projectref.storage.supabase.co.evil.example/storage/v1/s3",
    "https://user:pw@projectref.storage.supabase.co/storage/v1/s3",
    "https://projectref.storage.supabase.co/storage/v1/s3?x=1",
])
def test_anything_but_a_supabase_s3_endpoint_is_rejected(endpoint):
    with pytest.raises(ObjectStorageError):
        supabase_config(endpoint=endpoint).validate()


def test_client_config_is_path_style_and_skips_optional_checksums():
    config = s3_client_config(connect_timeout=1)
    assert config.s3 == {"addressing_style": "path"}
    assert config.signature_version == "s3v4"
    assert config.request_checksum_calculation == "when_required"
    assert config.response_checksum_validation == "when_required"
    assert config.connect_timeout == 1


class SigningS3:
    def __init__(self, url):
        self.url = url

    def generate_presigned_url(self, operation, *, Params, ExpiresIn):
        assert operation == "get_object" and Params["Bucket"] == "drop-rate-private"
        return self.url.format(key=Params["Key"])


def test_signed_links_must_stay_under_the_s3_path():
    good = S3ObjectStorage(supabase_config(), client=SigningS3(
        SUPABASE + "/drop-rate-private/{key}?X-Amz-Signature=x"))
    assert good.signed_media_url(MEDIA_KEY).startswith(SUPABASE + "/drop-rate-private/")
    # Same host but outside the S3 path (e.g. a public object route), or another host, is refused.
    for url in ("https://projectref.storage.supabase.co/storage/v1/object/public/{key}",
                "https://projectref.storage.supabase.co/storage/v1/s3x/{key}",
                "https://other.storage.supabase.co/storage/v1/s3/drop-rate-private/{key}",
                OLD_R2 + "/drop-rate-private/{key}"):
        storage = S3ObjectStorage(supabase_config(), client=SigningS3(url))
        with pytest.raises(ObjectStorageError):
            storage.signed_media_url(MEDIA_KEY)


def test_legacy_origins_are_bare_https_only(monkeypatch):
    monkeypatch.setenv("TCG_OBJECT_STORE_LEGACY_ORIGINS", f" {OLD_R2}/ ,https://old.example:8443")
    assert legacy_storage_origins() == {OLD_R2, "https://old.example:8443"}
    monkeypatch.setenv("TCG_OBJECT_STORE_LEGACY_ORIGINS", "")
    assert legacy_storage_origins() == frozenset()
    for bad in ("http://old.example", "https://old.example/path", "old.example"):
        monkeypatch.setenv("TCG_OBJECT_STORE_LEGACY_ORIGINS", bad)
        with pytest.raises(ObjectStorageError):
            legacy_storage_origins()


@pytest.mark.asyncio
async def test_csp_allows_the_supabase_origin_not_a_path_and_never_r2(env):
    for name, value in OLD_R2_ENV.items():
        env.setenv(name, value)
    env.setenv("TCG_R2_MEDIA_DELIVERY_ENABLED", "false")
    env.setenv("TCG_R2_REFERENCE_CACHE_DELIVERY_ENABLED", "true")

    async def response(_):
        return Response("ok")

    result = await middleware()(Request({"type": "http", "method": "GET", "path": "/", "headers": []}),
                                response)
    policy = result.headers["Content-Security-Policy"]
    image = next(part for part in policy.split(";") if part.strip().startswith("img-src")).split()
    assert "https://projectref.storage.supabase.co" in image
    assert not any("/storage/v1" in source for source in image)
    assert "r2.cloudflarestorage.com" not in policy
    assert "sb-secret" not in policy and "sb-key" not in policy


def test_cached_accessor_talks_to_supabase(env):
    object_storage.configured_object_storage.cache_clear()
    try:
        store = object_storage.configured_object_storage()
        assert store.client.meta.endpoint_url == SUPABASE
    finally:
        object_storage.configured_object_storage.cache_clear()
