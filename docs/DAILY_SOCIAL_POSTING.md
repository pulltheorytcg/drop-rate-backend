# Daily social posting — design and build plan (25 December 2026)

Owner request (25 Dec): Claude prepares a post every day for Drop Rate's social accounts.
Nothing here is live. Every part is behind a switch that defaults off.

## Owner decisions

- Claude writes; no OpenAI in marketing. Done in step 1 (`docs/MARKETING_SPECIALISTS_V1.md`).
- Posts carry no note about how they were written. Platform rules for realistic generated
  pictures or video still apply, which is why posts use real card pictures.
- All seven post types: new in stock, weekly movers, chase card spotlight, release radar,
  collector know-how, community question, behind the scenes.
- A research agent finds the day's talking points. Prices and stock facts come from the database.
- Formats: 4:5 image for the Instagram feed; 9:16 video for Reels, TikTok and Shorts.
- Catalogue stock pictures may be used in social posts (exact printing only, CLAUDE.md §9).
- No narration rule; no background music. Voiceovers are added by a person in the app if wanted.
- Publishing goes through Buffer (owner decision, 25 December 2026, replacing the earlier plan of
  Drop Rate's own Meta, Google and TikTok developer apps). Buffer holds the three account
  connections; the backend holds one Buffer key. Targets: Instagram feed, Instagram Reel,
  YouTube Short, TikTok video.
- A person approves each post before anything is published (assumed until the owner says otherwise).

## Flow

1. **Plan** (daily): pick the post type from the weekly rota, gather evidence (own data, or the
   research agent for news), create a marketing job.
2. **Draft**: the existing specialists run research, brief, copywriting and design (Claude).
3. **Assemble**: render the 4:5 image and the 9:16 video from real card pictures and the
   written text, store them, and save an immutable draft post (`tcg.social_posts`).
4. **Approve**: the founder sees the exact post in the owner app and approves or rejects it.
   The decision is bound to the snapshot's hash.
5. **Publish**: for each target, a claim is journalled before any provider write; an unknown
   outcome is never resubmitted; failures raise an Action Required item.
6. **Check**: delivery is read back from each platform and recorded.

PostgreSQL holds the truth; FastAPI holds the rules; n8n only triggers the steps with signed
commands (CLAUDE.md §3, §12). No step is longer than n8n's 120-second HTTP limit.

## Shared contract

`backend/app/social_posts.py` fixes the names: `PostContent`, `ChannelPost`, `MediaRef`,
`EvidenceRef`, the four targets, and the storage functions (`create_draft`, `read_post`,
`list_posts`, `decide`, `approved_post`). The publisher obtains content only through
`approved_post(post_id, content_sha256)`.

## Parts

| Part | Module(s) | Switch (default off) |
| --- | --- | --- |
| Post record and approval screen | `social_posts.py`, `social_posts_api.py`, owner app | `TCG_SOCIAL_POSTS_ENABLED` |
| Picture and video maker, media storage | `social_media_render.py`, `social_media_store.py` | none (pure functions) |
| Daily plan and research agent | `social_daily_plan.py`, `social_research_agent.py` | `TCG_SOCIAL_DAILY_PLAN_ENABLED`, `TCG_SOCIAL_RESEARCH_ENABLED` |
| Publisher (through Buffer) | `social_publishers.py`, `social_publish.py` | `TCG_SOCIAL_PUBLISH_ENABLED` |
| Assemble step, daily schedule, delivery checks | `social_daily_assemble.py`, n8n `DRSocialDailyV1` | `TCG_SOCIAL_DAILY_ENABLED`, n8n workflow inactive |

Weekly rota (default): Monday new in stock, Tuesday collector know-how, Wednesday weekly
movers, Thursday chase card spotlight, Friday release radar, Saturday community question,
Sunday behind the scenes (only when the owner has supplied pictures; otherwise community question).

## Rules every part keeps

- No production change without the owner: migrations are committed, not applied; nothing is
  deployed; no switch is turned on.
- Founder-only (active platform admin), actor-scoped rows, forced RLS, narrow column grants,
  append-only history. No inventory, ownership, price, settlement or ledger change.
- Secrets only from settings; never logged, returned or stored in plain text.
- External calls: fixed addresses, no redirects, no automatic retries of writes, bounded
  timeouts, provider error text never stored.
- Tests for: happy path, duplicate/retry, stale hash, wrong owner, races, provider failure,
  invalid provider data, partial failure, idempotency, fail-closed.
