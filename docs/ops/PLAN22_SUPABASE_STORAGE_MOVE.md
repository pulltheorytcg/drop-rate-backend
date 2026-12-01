# Plan 22: private bucket moves from Cloudflare R2 to Supabase Storage

Owner decision (1 Dec 2026): stop paying Cloudflare and keep everything in Supabase. This continues the
"Cloudflare migration cancelled" decision in `BUILD_STATUS.md`: preserve the R2 assets, trace dependencies,
verify the copies with counts and checksums, then switch reads with a rollback.

## What changes

- `TCG_OBJECT_STORE_PROVIDER` = `r2` (default, unchanged behaviour) or `supabase`.
- With `supabase`, endpoint, region and keys come from `TCG_SUPABASE_STORAGE_ENDPOINT`,
  `TCG_SUPABASE_STORAGE_REGION`, `TCG_SUPABASE_STORAGE_ACCESS_KEY_ID` and
  `TCG_SUPABASE_STORAGE_SECRET_ACCESS_KEY`. Bucket (`TCG_OBJECT_STORE_BUCKET`) and key prefix
  (`TCG_OBJECT_STORE_PREFIX`) are shared, so every stored key and database pointer stays valid.
- The Supabase endpoint must be exactly `https://<project>.storage.supabase.co/storage/v1/s3`. R2 still
  rejects any path.
- The CSP `img-src` uses the endpoint **origin**. A CSP source with a path only matches that exact path.
- Signed media links must sit on the same host *and* under the endpoint path.
- Every boto3 client uses `s3_client_config()`, which means path-style addressing and
  `request_checksum_calculation=when_required`. Supabase does not implement the optional CRC headers;
  every object is already checked by SHA-256 read-back.
- Reference-history archive receipts record `config.receipt_endpoint`. That is unchanged for R2, and the
  bare origin otherwise, because the DB receipt constraint rejects paths.
- The Drive archive transfer accepts manifests from the current store, plus origins listed in
  `TCG_OBJECT_STORE_LEGACY_ORIGINS`. The 168 pre-move archives name the R2 origin.

## Copy tool

`backend/scripts/copy_object_store_to_supabase.py --mode probe,inventory|copy,verify`

- R2 is only listed and read.
- Each copy is read back from Supabase and must match SHA-256 and size.
- An existing target object of a different size is never overwritten.
- `verify` re-reads both sides in full and checks content-addressed names.
- `probe` exercises, with throwaway keys under `<prefix>/plan22-probe/`, every behaviour the app relies on:
  - not-found codes;
  - put with app headers;
  - read-back;
  - list with prefix and `StartAfter`;
  - signed-link download.
- If the probe fails, no copy is attempted.
- The probe also reports, for information only, whether `IfNoneMatch` is enforced.
  - The real run on 1 Dec found that Supabase does **not** enforce it.
  - Its only user, the Drive archive control records (`drive_archive_transfer._create_once`), now reads
    first and serialises writers in the process, so it never overwrites an existing record.

It runs as a temporary Railway service with no domain, restart NEVER and reference variables only.
Receipts are printed as one `PLAN22_RECEIPT` JSON line, with no endpoints or secrets.

## Order of operations

1. The owner pays the Cloudflare balance. R2 stays paid until step 7.
2. Create the private Supabase bucket `drop-rate-private` with no storage policies. Raise the project upload
   limit to 200 MB, because history archives can reach about 130 MB.
3. The owner creates a Supabase S3 access key and stores it as Railway shared variables.
4. Run the temporary service with `probe,inventory`, then `copy,verify`.
5. Check that no price job is running, then merge. This makes no behaviour change while the provider is
   `r2`.
6. On `drop-rate-api-live`, set the four `TCG_SUPABASE_STORAGE_*` variables,
   `TCG_OBJECT_STORE_LEGACY_ORIGINS` (the R2 origin) and `TCG_OBJECT_STORE_PROVIDER=supabase` in one
   deploy. Straight away, rerun `copy,verify` for the delta. Then verify live: health, pictures, catalogue
   browse speed, mirror writes and logs.
7. After a few clean days, the owner cancels Cloudflare. Then:
   - disable the seven scheduled `d1-*` GitHub workflows (they feed Cloudflare D1 shadow copies of
     Supabase data);
   - remove the old R2 variables.

**Rollback:** set `TCG_OBJECT_STORE_PROVIDER=r2`. The R2 variables stay untouched until step 7.

Objects written to Supabase after the switch are not in R2. If we roll back after new writes, run the copy
tool in reverse first. That needs a code change: today the tool refuses that direction.
