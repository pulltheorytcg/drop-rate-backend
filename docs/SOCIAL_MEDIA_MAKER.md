# Social media maker: the finished picture and video for a daily post (25 December 2026)

Part of [daily social posting](DAILY_SOCIAL_POSTING.md), step 3 ("Assemble"). Nothing here is live:
no switch, no schedule, no production write. The assemble step (another part) will call these
functions.

## What was built

| Module | What it does | Network / database |
| --- | --- | --- |
| `backend/app/social_media_render.py` | `RenderSpec` → `render_feed_image` (1080x1350 JPEG) and `render_vertical_video` (1080x1920 MP4); `probe_mp4` | none (pure) |
| `backend/app/social_media_store.py` | `store_media` → hosted `MediaRef` with read-back; `stock_picture_for_social` | Shopify Files (write, only when called); database and object store (read-only) |
| `backend/app/fonts/NotoSansJP-{Bold,Black}.ttf` | the one typeface (SIL OFL 1.1) | — |
| `backend/scripts/social_media_examples.py` | renders `docs/social-examples/` | none |
| `requirements.txt` | `imageio-ffmpeg==0.8.2` (static ffmpeg) | — |

No settings were added. `store_media` uses the Shopify credentials already in settings.

## The spec

`RenderSpec` (pydantic, strict, frozen, no extra fields): `post_type` (the seven types), `headline`
(1–90 characters), `lines` (0–6, each 1–110), `closing` (1–90), `cards` (0–4 `CardPicture`).
`CardPicture`: `image` (bytes, at most 8 MB), `name`, `number`, `set_name`, `language`, optional
`price_text` (already formatted, e.g. "£42.00"). Control characters and blank text are refused.

The limits are upper bounds. A busy post can still be too much for a canvas (six 110-character
lines never fit the video's points scene): then `RenderError('TEXT_DOES_NOT_FIT', '<field>')`.
The writer should aim for lines under about 60 characters.

## Look

Drop Rate's palette from `static/styles.css` (navy `#071b3f`, cream `#f8f4e8`, gold, orange, cyan
accents by post type), the storefront logo (`static/brand-assets/storefront-logo.png`), Noto Sans JP
Black for headlines and Bold for everything else. Examples: [docs/social-examples/](social-examples/).

- **Feed (4:5):** navy header with the logo and a post-type pill, the headline, the body, navy footer
  with the closing line. One card: card on the left, name / set · number · language / price / points on
  the right. Two to four cards: one row with captions, points underneath, block centred. No card
  (collector know-how, community question): numbered paper panels; headline only: large headline
  with an accent rule.
- **Video (9:16), 6–12 s, 30 fps:** intro (logo, pill, headline lines appear in turn) → one scene per
  card (slow linear push-in from 93% to 100%, caption fades up) → the points appearing one by one →
  closing line and logo. Six-frame cross-fades between scenes. Durations shrink card scenes first
  (never under 1.3 s each); a short post is padded with longer holds up to 6 s.

Card pictures (CLAUDE.md §9, §10): only scaled (aspect kept, at most 3x their own size, never
cropped, recoloured, retouched or put in a slab frame). An embedded colour profile is converted to
sRGB; transparent corners are shown on white. A navy keyline and a soft shadow sit *outside* the
picture. Pictures that are unreadable, over 8 MB or 25 MP, animated, under 200 px on the short side,
or not card-shaped (ratio outside 0.4–2.5) are refused with a code naming the card.

No generated imagery and no music: every pixel is the supplied card picture, the logo, flat colour
or text.

### Safe areas (checked 25 Dec 2026)

| Platform | Top | Bottom | Left | Right | Source |
| --- | --- | --- | --- | --- | --- |
| TikTok | 240 | 660 | 120 | 120 (+ button column x 780–960) | TikTok in-feed template |
| Instagram Reels | 269 | 672 | 65 | 65 | Meta: 14% / 35% / 6% |
| YouTube Shorts | 288 | 672 | 48 | 192 | Google vertical template |
| **Used** | **288** | **672** | **120** | **192** | the union of all three |

Every word and every card picture in the video is inside x 120–888, y 288–1248 (tested per layer).
Only flat colour and accent bands are outside. The feed picture has no overlays and uses a 64 px margin.

## Platform upload requirements (checked 25 Dec 2026)

Instagram Graph API, Reels ([IG User Media](https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media)):
MP4/MOV, **no edit lists, moov atom at the front**, H.264 or HEVC, progressive, **closed GOP, 4:2:0**,
23–60 fps, video ≤ 25 Mbps VBR, AAC ≤ 48 kHz mono/stereo at 128 kbps. Audio is described, not stated as
required; silent Reels uploads without an audio track are reported to fail intermittently, so a silent
AAC track is included (48 kHz stereo, 128 kbps). Feed image: JPEG, ≤ 8 MB, 4:5 allowed.
YouTube Shorts and TikTok accept this MP4 as well (H.264/AAC MP4, 9:16).

What the encoder is told: libx264 High 4.0, CRF 19, preset veryfast, yuv420p, BT.709 limited range
(RGB converted with the BT.709 matrix and tagged so), GOP 30, no scene-cut keyframes, `open-gop=0`,
AAC 128 kbps 48 kHz stereo, `+faststart`, `-use_editlist 0`, metadata stripped, bitexact flags,
`-max_interleave_delta 0`. Typical file: 0.6–1.4 MB for 6–12 s.

`probe_mp4` reads the MP4's own boxes and refuses anything else: `ftyp` first, `moov` before `mdat`,
no `edts`, one `avc1` High-profile track whose SPS says 4:2:0 8-bit, constant 30 fps, `mp4a` ≤ 48 kHz,
1–2 channels, audio within 150 ms of the video, 6–12 s. Width and height must equal every 9:16 format in
`social_media_specs`; the feed JPEG must equal `instagram_feed_image`. Note `MediaRef.duration_ms` is the
video track's length; the file's overall length is up to ~70 ms longer (AAC priming), also checked.

## The encoder

The API is built by Railpack (Python 3.12, `.python-version`) on Railway's x86_64 hosts. Whether its
image has an ffmpeg could **not** be checked (Railway read access was refused to this session), and
nothing in the repo installs one. So the renderer uses the pinned pip package `imageio-ffmpeg==0.8.2`,
which ships one static ffmpeg 9.0.2 for manylinux_2_28 x86_64 (glibc 2.28+; Railpack's Debian base
has a newer glibc). The code locates exactly that binary inside the package; it never searches `PATH`
and ignores `IMAGEIO_FFMPEG_EXE`.

**Licence (owner decision):** the wrapper is BSD-2-Clause; the bundled ffmpeg binary is a GPLv3 build
(`--enable-gpl --enable-version3`, libx264). Running it on our own server is not distribution; see
`THIRD_PARTY_NOTICES.md`. It also adds about 68 MB to the image download (173 MB unpacked).

Running it: fixed argument list, no shell, own process group (killed as a group), `PATH` and locale
fixed, frames piped as raw RGB, 45 s deadline enforced by a watchdog, output read only up to 60 MB.
Failure codes: `ENCODER_MISSING`, `ENCODER_TIMEOUT`, `ENCODER_FAILED` (exit code or stopped reading),
`FRAME_COUNT_MISMATCH`, `OUTPUT_TOO_LARGE`, `VIDEO_PROBE_FAILED`. Every text and picture problem is
raised while laying out the scenes, before ffmpeg starts.

### Measured (this container: 4 vCPU, Python 3.12, pinned requirements)

Heaviest post (4 cards from 1466x2048 pictures, 6 points, 11.9 s, 357 frames):

| | 4 cores | 1 core | 1 core shared with a busy loop |
| --- | --- | --- | --- |
| feed picture | 0.3 s | 0.4 s | 0.6 s |
| video | 10–11 s | 16–18 s | 26–31 s |
| peak memory | Python 173 MB, ffmpeg 290–360 MB | ffmpeg 374 MB | — |

Drawing frames is about 60% of the video time. The headline-only video takes about 1.6 s. Railway's
CPU differs from this container; the 45 s deadline leaves room on one free core but not under heavy
contention, and the assemble step should run the render off the event loop (a thread or worker).

### Reproducibility

- **Feed JPEG:** byte-identical for the same spec with the pinned Pillow 11.3.0 wheel (its bundled
  FreeType and libjpeg-turbo), Pillow's BASIC text layout (raqm is never used) and the bundled fonts.
  The embedded sRGB profile has a fixed date so it does not change the bytes. Another Pillow version may
  produce different bytes (same layout).
- **MP4:** byte-identical for the same spec with the pinned ffmpeg binary: x264 runs with a fixed thread
  count (2) and one lookahead thread, bitexact muxing, no timestamps or encoder strings. Verified: the
  same post rendered 13 times on 1, 2 and 4 cores and under a competing CPU load gave one SHA-256.
  Before `-max_interleave_delta 0` was added, one run in 13 differed by one byte (the muxer had
  interleaved the early silent audio by arrival time); none differed after. A different ffmpeg build
  or CPU instruction set (x264 picks SIMD paths at run time) is not guaranteed to give the same bytes;
  the frames themselves are deterministic.
- Hashes in `MediaRef` are of the exact stored bytes either way, so approval binds what is published.

## Storage: `store_media`

**Choice: Shopify Files**, as the October pilot used. Drop Rate's object store is Supabase Storage
(S3 API, plan 22; R2 is no longer used): private, with signed links that expire within an hour. A post
is approved later than that, and Instagram fetches the address when it publishes, so a signed link would
fail. Making the bucket public needs a separate rights/CDN decision. Shopify Files gives a permanent
`https://cdn.shopify.com/...` address with credentials the backend already has.

- Uploaded with staged upload resource `FILE` and `fileCreate` `contentType: FILE` (a GenericFile), so
  Shopify keeps the bytes as sent; image files are not re-processed as product media.
- Content-addressed name `dr-social-<sha256>.jpg|mp4`; `duplicateResolutionMode: RAISE_ERROR`, so a
  file is never renamed, duplicated or replaced. Before uploading, an existing file with that name is
  looked up and reused; a `FILENAME_ALREADY_EXISTS` race reuses the other run's file. Any other refusal
  fails closed with Shopify's error code (never its text).
- A file must be READY, a `gid://shopify/GenericFile/…`, on `cdn.shopify.com` (https, no port/userinfo),
  with exactly our file name and size.
- Read-back: the hosted URL is downloaded (fixed host, no redirects, `Accept-Encoding: identity`, size
  cap = expected size, 30 s) and must have the same length and SHA-256. A mismatch raises
  `READBACK_HASH_MISMATCH` and is never "repaired" by uploading again; the next call finds the same file
  and checks it again.
- The MediaRef's width, height and duration come from probing the bytes, not from the caller.
- Codes: `MEDIA_*` (input), `STORE_NOT_CONFIGURED`, `PROVIDER_FAILED`, `PROVIDER_REFUSED`,
  `PROVIDER_INVALID_RESPONSE`, `PROVIDER_FILE_FAILED`, `PROVIDER_NOT_READY`, `READBACK_*`.
- Files are never deleted. Nothing was uploaded to production; the GraphQL documents are executed in
  tests against a bounded copy of Shopify's schema (`tests/fixtures/shopify_generic_files_2026_10.graphql`,
  checked field by field against Shopify's schema on 25 Dec 2026).

## The card picture: `stock_picture_for_social`

`stock_picture_for_social(connection, *, catalogue_id, language) -> bytes | None`, read-only.
Owner decision 25 Dec 2026: catalogue stock pictures may be used in social posts, exact printing only.
Same identity rules as `stock_listing_image.py`:

1. The catalogue row must be a `CARD`; its own language (if set) must equal the requested language;
   its own variant is used. Anything else: None.
2. Every live stock-picture row for exactly that catalogue / language / variant (`CANONICAL_CARD`,
   `FRONT`, `STOREFRONT_ALLOWED`, `ACTIVE`, not revoked), whoever made it. **Any REJECTED row: None**
   (a rejected picture stays rejected).
3. Trusted rows: `APPROVED`, rights `VERIFIED`, source `OFFICIAL_PROVIDER` / `LICENSED_PROVIDER`, https.
   Seller scans and inventory photos are other scopes and never selected. **Exactly one distinct source
   picture**, or None (two owners' rows for the same picture count once).
4. The bytes come only from Drop Rate's stored, SHA-256-verified copy of exactly that source address:
   the approved row's `media_object_mirrors` copy, or the `reference_image_mirrors` copy (TCGplayer /
   football, via `stock_listing_image._copy_row`). The source address itself is never fetched.
   Missing copy or unreadable storage: None.

The returned bytes are WebP, passed unchanged to `CardPicture.image`.

## Tests

`tests/test_social_media_render.py` (74 tests) and `tests/test_social_media_store.py` (42 tests), about
22 s together (three real video encodes plus one 6 s encode for the store tests). Full backend suite with
the pinned `requirements-dev.txt` (Python 3.12): 19,805 passed, 43 skipped, 0 failed, 5 min 31 s in this
container. The two new files add about 22 s; Railway's pre-deploy limit is set on the service (BUILD_STATUS
records 300 s; the parity workflow records 600 s since December).

Covered:

- exact dimensions for every post type with 0–4 cards; headline only; long text; Japanese names;
- overflow raises (`TEXT_DOES_NOT_FIT`), wrapping never drops a character, no line starts with "·",
  characters missing from the font are refused, strict spec;
- determinism (feed and video byte-identical; a one-word change changes the feed);
- the card's own colours survive; broken, truncated, oversized, pixel-bomb, too small, wrong shape,
  GIF and animated pictures refused; WebP/JPEG/transparent PNG accepted;
- video contract via the probe; length 6–12 s for every card/point count; every layer inside the safe
  area; overflow refused before ffmpeg starts;
- encoder missing / not installed / timeout (before and after reading) / exit code / no output / output
  cap / frame count; fixed argument list;
- probe refuses moov-after-mdat, truncated files, 4:4:4, 25 fps, no audio, wrong length;
- store: new upload, video, idempotent (one upload for the same bytes), duplicate race, other refusals,
  hash mismatch on read-back (no second upload), provider failure at each call, upload refused, FAILED
  processing, never ready, non-CDN addresses, staged destination off Shopify, not configured;
- stock picture: exact printing, wrong language, catalogue in another language, two candidate pictures,
  rejected picture, pending / unverified / seller sources, not a card, variant from the catalogue, no
  stored copy (source never fetched), reference-mirror copy, storage failure, read-only SQL.

## Not verified

- What the deployed Railway image contains (read access refused); that the 68 MB wheel installs and runs
  there. It installs and runs on Python 3.12 / x86_64 / glibc here, and CI's Railway parity job installs
  `requirements.txt` the same way.
- Real Shopify behaviour: that `contentType: FILE` keeps JPEG and MP4 bytes unchanged at the CDN address,
  that `RAISE_ERROR` is accepted for generic files (Shopify lists an `INVALID_DUPLICATE_MODE_FOR_TYPE`
  error; if it appears, storing fails closed and the code says so), processing time, and any per-shop
  limit on non-image files (`NON_IMAGE_MEDIA_PER_SHOP_LIMIT_EXCEEDED` exists; one video a day adds about
  365 files a year).
- Real platform ingestion of these files (Instagram, YouTube, TikTok) and how the text reads under each
  app's overlays on real phones.
- Render time on Railway's CPU.

## Owner decisions

1. The GPLv3 ffmpeg build inside `imageio-ffmpeg` (or install Debian's ffmpeg in the image instead,
   which is also GPL with libx264; or accept an LGPL build without H.264).
2. Shopify Files as the public host for social media (vs. a public bucket with its own approval).
3. The look (see `docs/social-examples/`), including using the storefront logo on every post.
