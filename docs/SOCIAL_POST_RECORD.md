# Social post record and approval screen (25 December 2026)

Part of daily social posting (`docs/DAILY_SOCIAL_POSTING.md`, steps 3 and 4): the immutable post
record, the founder's one decision on it, and the approval screen in the owner app.

**Nothing here is live.** The migration is committed, not applied. Nothing is deployed. The switch
`TCG_SOCIAL_POSTS_ENABLED` defaults off. Nothing here publishes anything.

## What it is

A social post is an immutable snapshot of exactly what would be published: per target the hosted
picture or video (address, hash, size, dimensions), the caption, title and alt text, and the
evidence behind the claims, plus the things a person should check. The founder approves or
rejects that exact snapshot by its hash. A changed draft is a new revision with a new hash; an old
hash can never approve it. The publisher gets content only through `approved_post(post_id, hash)`.

## Database

Migration `database/migrations/20261225120000_social_posts_v1.sql` (not applied):

- `tcg.social_posts`: `id`, `created_by` (the founder's user id), `post_date`, `revision` (1, 2, 3…
  per founder and date), `post_type` (the seven `POST_TYPES`), `content` (a validated `PostContent`
  dump, at most 256 KiB), `content_sha256`, `created_at`. Unique (`created_by`, `post_date`,
  `revision`) and (`created_by`, `content_sha256`); `content->>'post_type'` must equal `post_type`.
- `tcg.social_post_decisions`: `id`, `post_id` (unique: one decision per post), `content_sha256`,
  `decision` (`APPROVED` or `REJECTED`), `decided_by`, `note` (at most 1000 characters),
  `decided_at`. A foreign key on (`post_id`, `content_sha256`, `decided_by`) to the post's
  (`id`, `content_sha256`, `created_by`) means the hash must be the post's own and only that
  post's founder can decide it.
- Forced RLS on both. Policies: rows visible to, and insertable by, only `tcg.current_user_id()`
  when `tcg.is_platform_admin()`; the decision insert also checks the post and hash.
- Grants to `tcg_api` only: SELECT; INSERT on the named columns only (posts: `created_by,
  post_date, revision, post_type, content, content_sha256`; decisions: `post_id, content_sha256,
  decision, decided_by, note`). Ids and times come from defaults. No UPDATE, DELETE or TRUNCATE.
  Nothing for `anon`, `authenticated` or `public`.
- Trigger `tcg.social_post_history_guard()` (SECURITY INVOKER) refuses UPDATE and DELETE on every
  row and TRUNCATE on both tables, even for the table owner.
- Rollback while both tables are still empty: drop the two tables and the function (written at the
  top of the migration). Once a decision exists it is approval history: keep it.

Grant snapshot: `tests/fixtures/tcg_api_production_grants.json` now lists both tables as `s icol`,
**added from the migration before it is applied**, as earlier unapplied migrations were (its
`_comment` says so). `tests/test_app_writes_match_grants.py` keeps the app's insert column lists
equal to this migration's grants and refuses any app UPDATE on these tables. After the migration
is applied, confirm with the refresh query in that test.

## Storage (`backend/app/social_posts.py`)

The five functions keep the contract's names and signatures. Each runs on an actor-scoped
connection (`db.user_connection`) and first requires an active platform admin
(`access_control.require_platform_admin`). Refusals raise `SocialPostError`, an `HTTPException`
whose `detail` is `{code, message}`.

- `create_draft`: re-validates through `PostContent` (a model built with `model_construct` is not
  trusted), then: no duplicate targets; each `media.format_key` equals `TARGET_FORMAT[target]`
  and width and height equal that format in `social_media_specs.FORMATS`; the media kind and type
  match the format (`image/jpeg` for the feed picture, `video/mp4` for the three videos; a picture
  has no duration); the media address is https; no NUL character (PostgreSQL cannot store it); the
  stored form must hash the same when read back. Then a per-founder advisory lock, the
  idempotency check and the next revision for that date. Identical content for the same date
  returns the first row; identical content for another date is refused (409
  `CONTENT_SAVED_FOR_ANOTHER_DATE`) because the hash is unique per founder.
  `actor_user_id` must be the connection's user (403 `ACTOR_MISMATCH`).
- `read_post`: the row with `decision` (or `None`) and `state` (`WAITING`, `APPROVED`,
  `REJECTED`). Another founder's post reads as `None`.
- `list_posts`: newest date and revision first, `limit` kept between 1 and 100, **summaries
  without the full content**: the other columns plus `topic`, `targets`, `state`, `decided_at`.
- `decide`: the hash must equal the stored snapshot's (409 `STALE_HASH`, nothing recorded);
  `decided_by` must be the connection's user; a per-post advisory lock and the unique `post_id`
  make concurrent callers produce one decision. Repeating the same decision returns the first
  (the first note is kept); a different decision is refused (409 `ALREADY_DECIDED`). Unknown post:
  404 `POST_NOT_FOUND`.
- `approved_post`: content only when an `APPROVED` decision exists for exactly this hash and the
  stored content still validates and still hashes to it; otherwise `None`.

## Founder API (`backend/app/social_posts_api.py`)

Signed-in owner-app founder (Supabase bearer token, like the other founder pages), not the HMAC
automation commands. With the switch off every route answers 404 before sign-in is checked.

- `GET /api/v1/social/posts`: `{posts: [...]}` (60 newest summaries).
- `GET /api/v1/social/posts/{id}`: `{post: {...}}` with content and decision; 404 if not theirs.
- `POST /api/v1/social/posts/{id}/decision`: body `{content_sha256, decision, note}` (strict:
  any other field is 422). Records as the signed-in user.

A seller (non-admin) gets 403; another founder gets 404 and an empty list.

## Approval screen

`backend/app/static/founder-social-posts.js` and `.css`, added to `/owner` by
`stamp_social_posts` only while the switch is on (`main.py`). It sits first among the founder tools,
loads on "Show posts", and lists posts by date with "Waiting for you", "Approved" or "Rejected".
Opening one shows, in this order: the things to check (highlighted), then for each target the
picture or video from `media.url` exactly as hosted (with "Open the file"), the size and length,
the title (YouTube), caption and alt text; then the sources with links, where each came from, when
it was seen and its rights; then Approve and Reject with an optional note. The decision sends the
hash of the snapshot on screen. If the post changed, the screen says nothing was recorded and
offers a reload. Text only, never HTML; only https media and http(s) links; classes only (the
page's Content-Security-Policy allows no inline style). Phone width first.

## Tests

- `tests/test_social_posts.py`: content rules (wrong dimensions, wrong format, duplicate targets,
  extra fields, wrong kind or type, http media, NUL), refusals before any database call,
  `approved_post` fail-closed cases, unchanged contract names and signatures, migration shape.
- `tests/test_social_posts_api.py`: switch off (404 on every route, signed out too), sign-in
  needed, strict body, stale hash 409, decision recorded as the signed-in user, page stamping.
- `tests/social_posts_postgres.py` (real PostgreSQL, workflow `.github/workflows/social-posts.yml`):
  the migration on an empty disposable database; forced RLS, no public grants, exact column
  grants, SECURITY INVOKER; happy path and revisions; idempotent create; eight-way create races
  (identical and distinct content); another founder and a seller; stale hash; eight competing
  decisions (four approve, four reject) giving one decision; `approved_post`; UPDATE, DELETE and
  TRUNCATE refused (as `tcg_api` and as owner); forged inserts refused; the three routes over the
  real store as three different users.
- `tests/ui/founder-social-posts.cjs`: the screen in jsdom (list, detail, order, exact media
  addresses, unsafe links, approve, reject, stale hash, already decided, other failures, sign-out).

## Not done, or for the owner

- Apply the migration (through the canonical migration gate) and refresh the grant snapshot.
  Merging puts the migration in the queue of the next manual apply run.
- The page's Content-Security-Policy has no `media-src`, so videos fall back to `default-src
  'self'`, and `img-src` lists only known picture hosts. Once the media storage part fixes where
  social files are hosted, that host must be added to `img-src` and a `media-src`, or the screen
  shows "The file could not be shown here. Open it to check it." (the link still works).
- No real database, Supabase, Railway or browser on the owner's phone was used; the screen was
  checked in jsdom and at iPhone 13 size in headless Chromium with stand-in pictures.
