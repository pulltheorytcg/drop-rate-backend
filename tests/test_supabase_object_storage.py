"""Plan 22: Drop Rate's private bucket moves from Cloudflare R2 to Supabase Storage.

One switch (TCG_OBJECT_STORE_PROVIDER) picks the store, so rollback is a single
variable. Supabase's S3 endpoint carries a fixed path, which must not loosen the
endpoint, CSP or signed-link guards for anything else.
"""
from __future__ import annotations

import io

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
R2 = "https://account.eu.r2.cloudflarestorage.com"
MEDIA_KEY = "drop-rate/private-media/" + "a" * 64 + ".webp"

R2_ENV = {
    "TCG_OBJECT_STORE_ENABLED": "true",
    "TCG_OBJECT_STORE_ENDPOINT": R2,
    "TCG_OBJECT_STORE_BUCKET": "drop-rate-private",
    "TCG_OBJECT_STORE_REGION": "auto",
    "TCG_OBJECT_STORE_ACCESS_KEY_ID": "r2-key",
    "TCG_OBJECT_STORE_SECRET_ACCESS_KEY": "r2-secret",
}
SUPABASE_ENV = {
    "TCG_SUPABASE_STORAGE_ENDPOINT": SUPABASE,
    "TCG_SUPABASE_STORAGE_REGION": "eu-west-2",
    "TCG_SUPABASE_STORAGE_ACCESS_KEY_ID": "sb-key",
    "TCG_SUPABASE_STORAGE_SECRET_ACCESS_KEY": "sb-secret",
}


@pytest.fixture
def env(monkeypatch):
    for name in ("TCG_OBJECT_STORE_PROVIDER", "TCG_OBJECT_STORE_PREFIX",
                 "TCG_OBJECT_STORE_LEGACY_ORIGINS", *SUPABASE_ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in R2_ENV.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def supabase_config(**changes):
    values = dict(endpoint=SUPABASE, bucket="drop-rate-private", region="eu-west-2",
                  access_key_id="k", secret_access_key="s", provider="supabase")
    values.update(changes)
    return ObjectStorageConfig(**values)


def test_default_provider_is_unchanged_r2(env):
    config = ObjectStorageConfig.from_env()
    assert (config.provider, config.endpoint, config.access_key_id) == ("r2", R2, "r2-key")
    assert config.receipt_endpoint == R2


def test_supabase_switch_uses_its_own_keys_and_shared_bucket_and_prefix(env):
    for name, value in SUPABASE_ENV.items():
        env.setenv(name, value)
    env.setenv("TCG_OBJECT_STORE_PROVIDER", "supabase")
    config = ObjectStorageConfig.from_env()
    assert config.provider == "supabase"
    assert (config.endpoint, config.region, config.access_key_id, config.secret_access_key) == (
        SUPABASE, "eu-west-2", "sb-key", "sb-secret")
    # Same bucket name and key prefix: every stored object key stays valid.
    assert (config.bucket, config.prefix) == ("drop-rate-private", "drop-rate")
    assert config.origin == "https://projectref.storage.supabase.co"
    assert config.receipt_endpoint == config.origin
    # The copy tool can still build the R2 source config explicitly.
    assert ObjectStorageConfig.from_env(provider="r2").endpoint == R2


def test_switch_to_supabase_without_its_keys_fails_closed_without_leaking(env):
    env.setenv("TCG_OBJECT_STORE_PROVIDER", "supabase")
    with pytest.raises(ObjectStorageError) as error:
        ObjectStorageConfig.from_env()
    message = str(error.value)
    assert "TCG_SUPABASE_STORAGE_ACCESS_KEY_ID" in message
    assert "r2-secret" not in message and "r2-key" not in message


@pytest.mark.parametrize("value", ["cloudflare", "s3", "R2 ", "supabase;r2"])
def test_unknown_provider_fails_closed(env, value):
    env.setenv("TCG_OBJECT_STORE_PROVIDER", value)
    if value.strip().lower() == "r2":
        assert ObjectStorageConfig.from_env().provider == "r2"
        return
    with pytest.raises(ObjectStorageError):
        ObjectStorageConfig.from_env()


def test_storage_disabled_still_returns_none_for_both_providers(env):
    env.setenv("TCG_OBJECT_STORE_ENABLED", "false")
    env.setenv("TCG_OBJECT_STORE_PROVIDER", "supabase")
    assert ObjectStorageConfig.from_env() is None


@pytest.mark.parametrize("endpoint", [
    SUPABASE, SUPABASE + "/", "https://projectref.supabase.co/storage/v1/s3",
])
def test_supabase_endpoint_accepted(endpoint):
    supabase_config(endpoint=endpoint).validate()


@pytest.mark.parametrize("endpoint", [
    "http://projectref.storage.supabase.co/storage/v1/s3",
    "https://projectref.storage.supabase.co",
    "https://projectref.storage.supabase.co/storage/v1",
    "https://projectref.storage.supabase.co/storage/v1/s3/drop-rate-private",
    "https://evil.example/storage/v1/s3",
    "https://projectref.storage.supabase.co.evil.example/storage/v1/s3",
    "https://user:pw@projectref.storage.supabase.co/storage/v1/s3",
    "https://projectref.storage.supabase.co/storage/v1/s3?x=1",
])
def test_supabase_endpoint_rejected(endpoint):
    with pytest.raises(ObjectStorageError):
        supabase_config(endpoint=endpoint).validate()


def test_r2_still_rejects_any_path_including_the_supabase_one():
    with pytest.raises(ObjectStorageError):
        ObjectStorageConfig(R2 + "/storage/v1/s3", "b", "auto", "k", "s").validate()
    with pytest.raises(ObjectStorageError):
        supabase_config(provider="other").validate()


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


def test_supabase_signed_links_must_stay_under_the_s3_path():
    good = S3ObjectStorage(supabase_config(), client=SigningS3(
        SUPABASE + "/drop-rate-private/{key}?X-Amz-Signature=x"))
    assert good.signed_media_url(MEDIA_KEY).startswith(SUPABASE + "/drop-rate-private/")
    # Same host, but outside the S3 path (e.g. a public object route) is refused.
    for url in ("https://projectref.storage.supabase.co/storage/v1/object/public/{key}",
                "https://projectref.storage.supabase.co/storage/v1/s3x/{key}",
                "https://other.storage.supabase.co/storage/v1/s3/drop-rate-private/{key}"):
        storage = S3ObjectStorage(supabase_config(), client=SigningS3(url))
        with pytest.raises(ObjectStorageError):
            storage.signed_media_url(MEDIA_KEY)


def test_r2_signed_links_unchanged():
    storage = S3ObjectStorage(ObjectStorageConfig(R2, "drop-rate-private", "auto", "k", "s"),
                              client=SigningS3(R2 + "/drop-rate-private/{key}?X-Amz-Signature=x"))
    assert storage.signed_media_url(MEDIA_KEY).startswith(R2 + "/")


def test_legacy_origins_are_bare_https_only(monkeypatch):
    monkeypatch.setenv("TCG_OBJECT_STORE_LEGACY_ORIGINS", f" {R2}/ ,https://old.example:8443")
    assert legacy_storage_origins() == {R2, "https://old.example:8443"}
    monkeypatch.setenv("TCG_OBJECT_STORE_LEGACY_ORIGINS", "")
    assert legacy_storage_origins() == frozenset()
    for bad in ("http://old.example", "https://old.example/path", "old.example"):
        monkeypatch.setenv("TCG_OBJECT_STORE_LEGACY_ORIGINS", bad)
        with pytest.raises(ObjectStorageError):
            legacy_storage_origins()


@pytest.mark.asyncio
async def test_csp_allows_the_supabase_origin_not_a_path(env):
    for name, value in SUPABASE_ENV.items():
        env.setenv(name, value)
    env.setenv("TCG_OBJECT_STORE_PROVIDER", "supabase")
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
    assert R2 not in policy
    assert "sb-secret" not in policy and "sb-key" not in policy


def test_cached_accessor_follows_provider(env):
    object_storage.configured_object_storage.cache_clear()
    try:
        for name, value in SUPABASE_ENV.items():
            env.setenv(name, value)
        env.setenv("TCG_OBJECT_STORE_PROVIDER", "supabase")
        store = object_storage.configured_object_storage()
        assert store.config.provider == "supabase"
        assert store.client.meta.endpoint_url == SUPABASE
    finally:
        object_storage.configured_object_storage.cache_clear()
