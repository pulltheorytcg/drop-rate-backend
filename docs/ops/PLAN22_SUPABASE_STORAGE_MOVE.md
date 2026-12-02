# Plan 22: Cloudflare R2 removed; the private bucket is Supabase Storage only

On 1 Dec 2026 the owner decided that Cloudflare leaves the stack completely: no default, no fallback. Everything that was in R2
moves to Supabase Storage. This replaces the earlier "Cloudflare migration cancelled" stance of keeping R2 assets.
The safety rules from that entry still apply:
- trace every dependency;
- verify the copies with counts and checksums;
- keep the R2 originals untouched until the switch is verified live.

## Application code (after this PR)

- The app reads only the Supabase settings:
  - `TCG_SUPABASE_STORAGE_ENDPOINT`, `TCG_SUPABASE_STORAGE_REGION`, `TCG_SUPABASE_STORAGE_ACCESS_KEY_ID` and
    `TCG_SUPABASE_STORAGE_SECRET_ACCESS_KEY`;
  - plus `TCG_OBJECT_STORE_ENABLED`, `TCG_OBJECT_STORE_BUCKET` and `TCG_OBJECT_STORE_PREFIX`.
- The endpoint must be exactly `https://<project>.storage.supabase.co/storage/v1/s3`. Any other endpoint, including
  R2, is refused.
- Bucket `drop-rate-private`, prefix `drop-rate` and every object key are unchanged. No database pointer changes.
- The CSP `img-src` uses the endpoint **origin**. A CSP source with a path only matches that exact path.
- Signed media links must be on that host *and* under `/storage/v1/s3/`.
- `s3_client_config()` is used by every boto3 client. It sets path-style addressing and
  `request_checksum_calculation=when_required`. Supabase does not implement the optional CRC headers; every object
  is checked by SHA-256 read-back.
- Reference-history archive receipts record the endpoint origin, because the DB receipt constraint rejects paths.
- Drive archive transfer:
  - It accepts the 168 pre-move manifests when their recorded origin is listed in `TCG_OBJECT_STORE_LEGACY_ORIGINS`.
    This is a string match only; nothing connects to that origin.
  - Supabase ignores `If-None-Match` on PutObject. The probe on 1 Dec proved it. Control records are therefore
    created read-first, with writers serialised in the process, so an existing record is never rewritten.
- Labels such as `TCG_R2_*` flags and `r2_*` module names are now only names. Nothing in the app talks to
  Cloudflare. Renaming them is part of the clean-up.

## One-off copy tool (removed in the clean-up, 2 Dec 2026)

`backend/scripts/copy_object_store_to_supabase.py --mode probe,inventory|copy,verify`

- This is the only code that reads R2. It uses the old `TCG_OBJECT_STORE_ENDPOINT/REGION/ACCESS_KEY_ID/SECRET_ACCESS_KEY`
  variables, which the app ignores.
- R2 is only listed and read.
- Each copy is read back from Supabase and must match SHA-256 and size.
- An existing target object of a different size is never overwritten.
- `verify` re-reads both sides in full and checks content-addressed names.
- `probe` uses throwaway keys and covers:
  - not-found codes;
  - put with app headers;
  - read-back;
  - list with prefix and `StartAfter`;
  - signed-link download.
- `If-None-Match` enforcement is reported, not required.
- It runs as the temporary Railway service `plan22-storage-copy-once-20261201`:
  - no domain, restart NEVER, pinned commit;
  - reference variables only (R2 from `drop-rate-api-live`, Supabase from the project shared variables).
- It is deleted with the clean-up.

1 Dec probe: all checks PASS. `If-None-Match` is NOT_ENFORCED.

1 Dec inventory: 97,303 objects, 6.60 GB.

| Folder | Objects | Size |
|---|---|---|
| `private-media` | 66,845 | 5.81 GB |
| `catalogue-reference-inputs` | 30,074 | 668 MB |
| `reference-history` | 338 | 50 MB |
| `exports` | 46 | 70 MB |

The largest object is 26.6 MB. The database names 66,788 distinct picture keys; each one equals its content SHA-256.

## Order of operations

1. Create the private bucket: migration `20261201141304_plan22_private_storage_bucket`. No storage policies; RLS on;
   200 MB object limit, and the 200 MB project upload limit is set.
2. The owner creates the Supabase S3 key as Railway shared variables `SUPABASE_S3_ACCESS_KEY_ID` and
   `SUPABASE_S3_SECRET_ACCESS_KEY`.
3. Copy service `probe,inventory`, then `copy,verify`. Then cross-check in SQL that every database picture key
   exists in `storage.objects`.
4. On `drop-rate-api-live`, set these with no redeploy:
   - the four `TCG_SUPABASE_STORAGE_*` variables (keys as `${{shared.…}}` references);
   - `TCG_OBJECT_STORE_LEGACY_ORIGINS`, the old R2 origin.
5. Check that no price job is running, then merge. The deploy switches the app to Supabase only.
6. Straight away, run `copy,verify` again for the delta: objects R2 received before the deploy finished. Then live
   checks:
   - health;
   - pictures and signed links;
   - catalogue browse speed;
   - mirror and catalogue writes landing in Supabase;
   - no storage errors.
7. After a few clean days, the owner cancels Cloudflare. Then a clean-up PR:
   - deletes the copy tool and the temporary service;
   - deletes the old `TCG_OBJECT_STORE_ENDPOINT/REGION/ACCESS_KEY_ID/SECRET_ACCESS_KEY` variables;
   - deletes the Cloudflare D1/Worker code and the seven scheduled `d1-*` workflows;
   - renames the leftover `r2` labels.

**If something is wrong before Cloudflare is cancelled:** revert the merge. Old code plus the untouched R2 variables put the
app back on R2. Run the copy tool in reverse (a small change) for anything written only to Supabase in between.

## Outcome (1–2 Dec 2026)

- **Switch:** 1 Dec, 16:28–16:30 UTC (PR #1194).
- **Copy and verification:** all 97,820 R2 objects (6.62 GB) were copied and verified byte for byte, and every name fingerprint matched. Nothing was written to R2 after the switch.
- **Real-world check:** the owner's phone loaded card pictures through Supabase signed links.
- **Live Check:** a read-only login reads `private-media/` only (migration `20261201182902_plan22_live_check_read_card_pictures`).
- **Clean-up (2 Dec):** removed:
  - the copy tool and its temporary Railway service;
  - the Cloudflare D1 schemas, Workers and wrangler tools;
  - the `/api/v1/internal/d1-shadow/*` export routes;
  - the inactive D1 finance, authorisation and OIDC shadows;
  - the 18 `d1-*` and Worker workflows (already disabled on GitHub);
  - the Cloudflare exit scripts and the Cloudflare/D1 docs.
- **Still on the owner's side:**
  - cancel the Cloudflare account;
  - delete the old `TCG_OBJECT_STORE_ENDPOINT/REGION/ACCESS_KEY_ID/SECRET_ACCESS_KEY` Railway variables;
  - delete the GitHub secrets `CLOUDFARE_D1_PILOT_TOKEN`, `CLOUDFLARE_ARTWORK_WORKER_TOKEN` and `ARTWORK_COMMAND_SECRET`, and the `production-artwork-shadow` environment.
- **Receipt:** owner documents folder, `Plans/22-receipt-cloudflare-to-supabase-20261201.md`.
