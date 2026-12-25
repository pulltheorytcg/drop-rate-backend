"""social_media_store: hosting finished files, and the stock picture a post may use.

Shopify is a fake that executes the real GraphQL documents against a bounded copy of
Shopify's schema (tests/fixtures/shopify_generic_files_2026_10.graphql). Nothing is uploaded.
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from graphql import build_schema, graphql_sync
from PIL import Image

from app import social_media_render as render
from app import social_media_store as store
from app.social_media_store import SocialMediaStoreError, describe_media, stock_picture_for_social, store_media
from app.social_posts import MediaRef

SCHEMA = build_schema((Path(__file__).parent / 'fixtures/shopify_generic_files_2026_10.graphql').read_text())
STAGED = 'https://shopify-staged-uploads.storage.googleapis.com/tmp/upload'


def feed_jpeg() -> bytes:
    item = render.RenderSpec(post_type='collector_know_how', headline='Three checks before you buy',
                             lines=('Check the certificate',), closing='Save this')
    return render.render_feed_image(item)


@pytest.fixture(scope='module')
def jpeg() -> bytes:
    return feed_jpeg()


@pytest.fixture(scope='module')
def mp4() -> bytes:
    frame = Image.new('RGB', (1080, 1920), render.NAVY)
    return render.run_encoder((frame for _ in range(180)), 180)


class FakeShopify:
    """Shopify Files as far as the store uses it, checked against the schema."""

    def __init__(self, *, cdn='https://cdn.shopify.com/s/files/1/0000/0001/files/', ready_after=1,
                 status='READY', create_errors=None, existing=None, fail_on=None):
        self.cdn, self.ready_after, self.status = cdn, ready_after, status
        self.create_errors, self.fail_on = create_errors or [], fail_on
        self.files = dict(existing or {})     # id -> row
        self.calls: list[str] = []
        self.created: list[dict] = []
        self.polls = 0

    def _row(self, file_id):
        row = dict(self.files[file_id])
        row['__typename'] = 'GenericFile'
        return row

    async def graphql(self, *, query, variables):
        name = query.split('(')[0].split()[-1]
        self.calls.append(name)
        if self.fail_on == name:
            raise RuntimeError('provider down')

        def staged(_info, *, input):
            return {'stagedTargets': [{'url': STAGED, 'resourceUrl': STAGED + '/r',
                                       'parameters': [{'name': 'key', 'value': 'tmp/x'}]}], 'userErrors': []}

        def create(_info, *, files):
            self.created.append(files[0])
            if self.create_errors:
                return {'files': [], 'userErrors': self.create_errors}
            file_id = f'gid://shopify/GenericFile/{len(self.files) + 1}'
            self.files[file_id] = {'id': file_id, 'fileStatus': 'UPLOADED', 'url': None, 'mimeType': None,
                                   'originalFileSize': None, 'fileErrors': [], '_name': files[0]['filename']}
            return {'files': [self._row(file_id)], 'userErrors': []}

        def node(_info, *, id):
            self.polls += 1
            row = self.files[id]
            if self.polls >= self.ready_after:
                row.update(fileStatus=self.status, url=self.cdn + row['_name'] + '?v=1')
            return self._row(id)

        def files(_info, *, first, query):
            wanted = query.removeprefix('filename:')
            return {'nodes': [self._row(i) for i, r in self.files.items() if r.get('_name') == wanted]}

        result = graphql_sync(SCHEMA, query, variable_values=variables,
                              root_value={'stagedUploadsCreate': staged, 'fileCreate': create, 'node': node,
                                          'files': files})
        assert not result.errors, result.errors
        return result.data


def fetch_returning(data_by_url):
    calls = []

    async def fetch(url, *, max_bytes):
        calls.append(url)
        data = data_by_url(url)
        assert len(data) <= max_bytes
        return data
    fetch.calls = calls
    return fetch


async def no_sleep(_seconds):
    return None


posted = []


async def fake_post(url, parts):
    posted.append((url, [p[0] for p in parts]))


# --- describe ---------------------------------------------------------------------------

def test_describe_probes_the_bytes(jpeg, mp4):
    image = describe_media(jpeg, kind='image', format_key='instagram_feed_image')
    assert (image['width'], image['height'], image['duration_ms']) == (1080, 1350, None)
    assert image['filename'] == f"dr-social-{hashlib.sha256(jpeg).hexdigest()}.jpg"
    video = describe_media(mp4, kind='video', format_key='instagram_reel')
    assert (video['width'], video['height'], video['duration_ms']) == (1080, 1920, 6000)
    assert video['content_type'] == 'video/mp4' and video['filename'].endswith('.mp4')


@pytest.mark.parametrize('kind,key,code', [('video', 'instagram_feed_image', 'MEDIA_KIND_INVALID'),
                                           ('image', 'instagram_reel', 'MEDIA_KIND_INVALID'),
                                           ('image', 'tiktok_photo', 'MEDIA_DIMENSIONS_INVALID')])
def test_describe_refuses_the_wrong_format(jpeg, kind, key, code):
    with pytest.raises(SocialMediaStoreError, match=code):
        describe_media(jpeg, kind=kind, format_key=key)


def test_describe_refuses_bad_bytes(mp4):
    with pytest.raises(SocialMediaStoreError, match='MEDIA_EMPTY'):
        describe_media(b'', kind='image', format_key='instagram_feed_image')
    with pytest.raises(SocialMediaStoreError, match='MEDIA_FORMAT_INVALID'):
        describe_media(b'\x89PNG' + b'0' * 100, kind='image', format_key='instagram_feed_image')
    with pytest.raises(SocialMediaStoreError, match='MEDIA_PROBE_FAILED'):
        describe_media(mp4[:5000], kind='video', format_key='youtube_short')
    with pytest.raises(SocialMediaStoreError, match='MEDIA_FORMAT_UNKNOWN'):
        describe_media(mp4, kind='video', format_key='nope')


# --- store ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_store_new_file_uploads_once_and_reads_back(jpeg):
    shopify = FakeShopify(ready_after=2)
    fetch = fetch_returning(lambda url: jpeg)
    ref = await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=shopify, fetch=fetch,
                            post=fake_post, sleep=no_sleep, alt_text='Example')
    digest = hashlib.sha256(jpeg).hexdigest()
    assert isinstance(ref, MediaRef)
    assert str(ref.url) == f'https://cdn.shopify.com/s/files/1/0000/0001/files/dr-social-{digest}.jpg?v=1'
    assert (ref.sha256, ref.byte_count, ref.width, ref.height, ref.duration_ms) == (digest, len(jpeg), 1080, 1350, None)
    assert ref.content_type == 'image/jpeg' and ref.kind == 'image'
    assert shopify.created[0]['contentType'] == 'FILE'
    assert shopify.created[0]['duplicateResolutionMode'] == 'RAISE_ERROR'
    assert shopify.created[0]['filename'] == f'dr-social-{digest}.jpg'
    assert fetch.calls == [str(ref.url)]


@pytest.mark.asyncio
async def test_store_video(mp4):
    shopify = FakeShopify()
    ref = await store_media(mp4, kind='video', format_key='tiktok_video', client=shopify,
                            fetch=fetch_returning(lambda url: mp4), post=fake_post, sleep=no_sleep)
    assert (ref.width, ref.height, ref.duration_ms, ref.content_type) == (1080, 1920, 6000, 'video/mp4')


@pytest.mark.asyncio
async def test_store_is_idempotent_same_bytes_stored_once(jpeg):
    shopify = FakeShopify()
    fetch = fetch_returning(lambda url: jpeg)
    first = await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=shopify, fetch=fetch,
                              post=fake_post, sleep=no_sleep)
    second = await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=shopify, fetch=fetch,
                               post=fake_post, sleep=no_sleep)
    assert first == second
    assert len(shopify.created) == 1
    assert shopify.calls.count('DropRateSocialStaged') == 1


@pytest.mark.asyncio
async def test_store_race_duplicate_reported_reuses_the_other_copy(jpeg):
    digest = hashlib.sha256(jpeg).hexdigest()
    shopify = FakeShopify(create_errors=[{'field': ['files'], 'message': 'exists', 'code': 'FILENAME_ALREADY_EXISTS'}])
    original_files = shopify.graphql

    async def graphql(*, query, variables):
        result = await original_files(query=query, variables=variables)
        if 'fileCreate' in query:     # the other run's file appears now
            shopify.files['gid://shopify/GenericFile/9'] = {
                'id': 'gid://shopify/GenericFile/9', 'fileStatus': 'READY', '_name': f'dr-social-{digest}.jpg',
                'url': f'https://cdn.shopify.com/s/files/1/x/files/dr-social-{digest}.jpg?v=2',
                'mimeType': 'image/jpeg', 'originalFileSize': len(jpeg), 'fileErrors': []}
        return result
    shopify.graphql = graphql
    ref = await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=shopify,
                            fetch=fetch_returning(lambda url: jpeg), post=fake_post, sleep=no_sleep)
    assert str(ref.url).endswith('?v=2')


@pytest.mark.asyncio
async def test_other_create_refusals_fail_closed(jpeg):
    shopify = FakeShopify(create_errors=[{'field': ['files'], 'message': 'mode', 'code': 'INVALID_DUPLICATE_MODE_FOR_TYPE'}])
    with pytest.raises(SocialMediaStoreError, match='PROVIDER_REFUSED:file create: INVALID_DUPLICATE_MODE_FOR_TYPE'):
        await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=shopify,
                          fetch=fetch_returning(lambda url: jpeg), post=fake_post, sleep=no_sleep)


@pytest.mark.asyncio
async def test_hash_mismatch_on_read_back_returns_nothing(jpeg):
    shopify = FakeShopify()
    altered = bytearray(jpeg)
    altered[-10] ^= 0xFF
    with pytest.raises(SocialMediaStoreError, match='READBACK_HASH_MISMATCH'):
        await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=shopify,
                          fetch=fetch_returning(lambda url: bytes(altered)), post=fake_post, sleep=no_sleep)
    # The next attempt finds the same file again and re-checks it; it never uploads a second copy.
    with pytest.raises(SocialMediaStoreError, match='READBACK_HASH_MISMATCH'):
        await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=shopify,
                          fetch=fetch_returning(lambda url: bytes(altered)), post=fake_post, sleep=no_sleep)
    assert len(shopify.created) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('step', ['DropRateSocialFind', 'DropRateSocialStaged', 'DropRateSocialFileCreate',
                                  'DropRateSocialFile'])
async def test_provider_failure_at_any_step(jpeg, step):
    shopify = FakeShopify(ready_after=2, fail_on=step)
    with pytest.raises(SocialMediaStoreError, match='PROVIDER_FAILED'):
        await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=shopify,
                          fetch=fetch_returning(lambda url: jpeg), post=fake_post, sleep=no_sleep)


@pytest.mark.asyncio
async def test_upload_failure_and_failed_processing(jpeg):
    async def refused(url, parts):
        raise SocialMediaStoreError('PROVIDER_REFUSED', 'upload http 403')
    with pytest.raises(SocialMediaStoreError, match='PROVIDER_REFUSED'):
        await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=FakeShopify(),
                          fetch=fetch_returning(lambda url: jpeg), post=refused, sleep=no_sleep)
    with pytest.raises(SocialMediaStoreError, match='PROVIDER_FILE_FAILED'):
        await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=FakeShopify(status='FAILED'),
                          fetch=fetch_returning(lambda url: jpeg), post=fake_post, sleep=no_sleep)


@pytest.mark.asyncio
async def test_never_ready_times_out(jpeg):
    shopify = FakeShopify(ready_after=10_000)
    with pytest.raises(SocialMediaStoreError, match='PROVIDER_NOT_READY'):
        await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=shopify,
                          fetch=fetch_returning(lambda url: jpeg), post=fake_post, sleep=no_sleep)


@pytest.mark.asyncio
@pytest.mark.parametrize('cdn', ['https://evil.example/files/', 'http://cdn.shopify.com/files/',
                                 'https://cdn.shopify.com.evil.example/files/'])
async def test_a_ready_file_off_shopify_cdn_is_not_accepted(jpeg, cdn):
    with pytest.raises(SocialMediaStoreError, match='PROVIDER_INVALID_RESPONSE'):
        await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=FakeShopify(cdn=cdn),
                          fetch=fetch_returning(lambda url: jpeg), post=fake_post, sleep=no_sleep)


@pytest.mark.asyncio
async def test_a_staged_destination_off_shopify_is_refused(jpeg):
    shopify = FakeShopify()
    original = shopify.graphql

    async def graphql(*, query, variables):
        data = await original(query=query, variables=variables)
        if 'stagedUploadsCreate' in query:
            data['stagedUploadsCreate']['stagedTargets'][0]['url'] = 'https://evil.example/upload'
        return data
    shopify.graphql = graphql
    with pytest.raises(SocialMediaStoreError, match='staged destination'):
        await store_media(jpeg, kind='image', format_key='instagram_feed_image', client=shopify,
                          fetch=fetch_returning(lambda url: jpeg), post=fake_post, sleep=no_sleep)


@pytest.mark.asyncio
async def test_not_configured(jpeg, monkeypatch):
    from app import settings
    monkeypatch.setattr(settings, 'get_settings', lambda: type('S', (), {
        'shopify_shop_domain': None, 'shopify_client_id': None, 'shopify_client_secret': None})())
    with pytest.raises(SocialMediaStoreError, match='STORE_NOT_CONFIGURED'):
        await store_media(jpeg, kind='image', format_key='instagram_feed_image')


@pytest.mark.asyncio
async def test_default_fetch_refuses_other_hosts():
    with pytest.raises(SocialMediaStoreError, match='READBACK_HOST_REFUSED'):
        await store.default_fetch('https://example.com/x.jpg', max_bytes=10)


# --- stock picture for social ---------------------------------------------------------------

CAT = UUID('00000000-0000-0000-0000-0000000000c1')
URL_A = 'https://assets.tcgdex.net/en/sv/sv03/125/high.webp'
URL_B = 'https://assets.tcgdex.net/en/sv/sv03/125/other.webp'
WEBP = b'RIFF\x10\x00\x00\x00WEBPVP8 ' + b'\x00' * 20
COPY = {'object_key': f'drop-rate/private-media/{hashlib.sha256(WEBP).hexdigest()}.webp',
        'content_sha256': hashlib.sha256(WEBP).hexdigest(), 'size_bytes': len(WEBP)}


def asset(url=URL_A, approval='APPROVED', rights='VERIFIED', source_type='OFFICIAL_PROVIDER'):
    return {'id': uuid4(), 'approval_status': approval, 'rights_status': rights, 'public_source_url': url,
            'source_type': source_type}


class FakeConnection:
    def __init__(self, *, product=None, assets=(), copy=COPY):
        self.product = product if product is not None else {'id': CAT, 'product_type': 'CARD',
                                                            'language': 'English', 'variant': ''}
        self.assets, self.copy = list(assets), copy
        self.sql: list[str] = []
        self.args: list[tuple] = []

    async def fetchrow(self, sql, *args):
        self.sql.append(sql)
        self.args.append(args)
        if 'catalogue_products' in sql:
            return self.product or None
        if 'media_object_mirrors' in sql:
            return self.copy
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        self.sql.append(sql)
        self.args.append(args)
        assert 'media_assets' in sql
        return self.assets


class FakeStorage:
    def __init__(self, data=WEBP, fail=False):
        self.data, self.fail, self.reads = data, fail, []

    def read_verified_media(self, key, *, expected_sha256, expected_size):
        self.reads.append((key, expected_sha256, expected_size))
        if self.fail:
            raise RuntimeError('storage down')
        return self.data


@pytest.fixture
def storage(monkeypatch):
    from app import object_storage
    fake = FakeStorage()
    monkeypatch.setattr(object_storage, 'configured_object_storage', lambda: fake)
    return fake


@pytest.fixture
def no_reference_copy(monkeypatch):
    from app import stock_listing_image
    calls = []

    async def copy_row(connection, url):
        calls.append(url)
        return None
    monkeypatch.setattr(stock_listing_image, '_copy_row', copy_row)
    return calls


def assert_read_only(connection):
    assert connection.sql and all(sql.lstrip().lower().startswith('select') for sql in connection.sql)


@pytest.mark.asyncio
async def test_exact_printing_returns_our_verified_copy(storage, no_reference_copy):
    connection = FakeConnection(assets=[asset(), asset()])   # two owners, the same picture
    assert await stock_picture_for_social(connection, catalogue_id=CAT, language='en') == WEBP
    assert storage.reads == [(COPY['object_key'], COPY['content_sha256'], COPY['size_bytes'])]
    pictures_args = next(a for s, a in zip(connection.sql, connection.args) if 'media_assets m\n' in s)
    assert pictures_args == (CAT, 'English', '')
    assert_read_only(connection)


@pytest.mark.asyncio
@pytest.mark.parametrize('language', ['Japanese', '', '   '])
async def test_wrong_language_gives_none(storage, no_reference_copy, language):
    connection = FakeConnection(assets=[asset()])
    assert await stock_picture_for_social(connection, catalogue_id=CAT, language=language) is None
    assert storage.reads == []


@pytest.mark.asyncio
async def test_two_different_pictures_for_one_printing_gives_none(storage, no_reference_copy):
    connection = FakeConnection(assets=[asset(URL_A), asset(URL_B)])
    assert await stock_picture_for_social(connection, catalogue_id=CAT, language='English') is None
    assert storage.reads == []


@pytest.mark.asyncio
async def test_a_rejected_picture_keeps_the_printing_out(storage, no_reference_copy):
    connection = FakeConnection(assets=[asset(), asset(URL_B, approval='REJECTED')])
    assert await stock_picture_for_social(connection, catalogue_id=CAT, language='English') is None
    connection = FakeConnection(assets=[asset(approval='REJECTED')])
    assert await stock_picture_for_social(connection, catalogue_id=CAT, language='English') is None
    assert storage.reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize('row', [asset(approval='PENDING'), asset(rights='PENDING'),
                                 asset(source_type='SELLER_UPLOAD'), asset(source_type='INVENTORY_PHOTO'),
                                 asset(url='http://assets.tcgdex.net/x.webp')])
async def test_untrusted_or_seller_pictures_give_none(storage, no_reference_copy, row):
    connection = FakeConnection(assets=[row])
    assert await stock_picture_for_social(connection, catalogue_id=CAT, language='English') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('product', [{}, {'id': CAT, 'product_type': 'SEALED', 'language': 'English', 'variant': ''},
                                     {'id': CAT, 'product_type': 'CARD', 'language': 'Japanese', 'variant': ''}])
async def test_not_a_card_in_this_language_gives_none(storage, no_reference_copy, product):
    connection = FakeConnection(product=product, assets=[asset()])
    assert await stock_picture_for_social(connection, catalogue_id=CAT, language='English') is None


@pytest.mark.asyncio
async def test_variant_comes_from_the_catalogue_row(storage, no_reference_copy):
    connection = FakeConnection(product={'id': CAT, 'product_type': 'CARD', 'language': None,
                                         'variant': ' Reverse  Holo '}, assets=[asset()])
    assert await stock_picture_for_social(connection, catalogue_id=CAT, language='English') == WEBP
    pictures_args = next(a for s, a in zip(connection.sql, connection.args) if 'media_assets m\n' in s)
    assert pictures_args == (CAT, 'English', 'Reverse Holo')


@pytest.mark.asyncio
async def test_no_stored_copy_gives_none_and_the_source_is_never_fetched(storage, no_reference_copy, monkeypatch):
    import httpx

    def refuse(*a, **k):
        raise AssertionError('the source address must not be fetched')
    monkeypatch.setattr(httpx, 'AsyncClient', refuse)
    connection = FakeConnection(assets=[asset()], copy=None)
    assert await stock_picture_for_social(connection, catalogue_id=CAT, language='English') is None
    assert no_reference_copy == [URL_A]
    assert storage.reads == []


@pytest.mark.asyncio
async def test_reference_mirror_copy_is_used_for_copy_only_sources(storage, monkeypatch):
    from app import stock_listing_image

    async def copy_row(connection, url):
        assert url == URL_A
        return dict(COPY, provider='TCGdex')
    monkeypatch.setattr(stock_listing_image, '_copy_row', copy_row)
    connection = FakeConnection(assets=[asset()], copy=None)
    assert await stock_picture_for_social(connection, catalogue_id=CAT, language='English') == WEBP


@pytest.mark.asyncio
async def test_storage_problems_give_none(monkeypatch, no_reference_copy):
    from app import object_storage
    monkeypatch.setattr(object_storage, 'configured_object_storage', lambda: FakeStorage(fail=True))
    assert await stock_picture_for_social(FakeConnection(assets=[asset()]), catalogue_id=CAT, language='English') is None
    monkeypatch.setattr(object_storage, 'configured_object_storage', lambda: None)
    assert await stock_picture_for_social(FakeConnection(assets=[asset()]), catalogue_id=CAT, language='English') is None


def test_stock_picture_sql_selects_canonical_fronts_only():
    sql = ' '.join(store.PICTURES_SQL.split())
    for part in ("scope='CANONICAL_CARD'", "side='FRONT'", "rights_tier='STOREFRONT_ALLOWED'",
                 "source_status='ACTIVE'", 'revoked_at is null'):
        assert part in sql
    copy_sql = ' '.join(store.ASSET_COPY_SQL.split())
    assert 'mirror.source_url=$2 and m.public_source_url=$2' in copy_sql and 'verified_at is not null' in copy_sql
