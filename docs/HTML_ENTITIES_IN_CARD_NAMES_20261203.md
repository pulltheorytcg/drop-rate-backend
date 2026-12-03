# HTML entities in card names (fix 5, 3 Dec 2026)

## Problem

Card names were stored with web-code leftovers: "Kid &amp;amp; Killer" instead of
"Kid & Killer", "Babidi&amp;#039;s Spaceship" instead of "Babidi's Spaceship".

- Matching: our engine and the CardSight mapping scored "Kid & Killer" against
  "Kid &amp;amp; Killer" at 0.833, below the 0.85 agreement threshold, so a correct
  CardSight answer was refused every time.
- Sellers saw "&amp;amp;" in catalogue search and scan suggestions.
- Any Shopify listing built from such a name would carry it too.

## Affected rows (read-only check of production, 3 Dec 2026)

| Table / column | Rows | Source | Entity |
|---|---|---|---|
| `tcg.reference_cards.name` | 53 (42 English, 11 Japanese) | Punk Records (One Piece) | `&amp;` |
| `tcg.reference_cards.name` | 58 (English) | Bandai Official, Fusion World | `&#039;` |
| `tcg.catalogue_products.name` | 2 | copied from Punk Records rows | `&amp;` |

Catalogue rows: `4267a33f-…` "Kid &amp;amp; Killer" (EB01-003_p2, 4 stock items, none
on Shopify) and `fd2b006e-…` "Chaka &amp;amp; Pell" (EB04-023, 1 draft item).
18 of the Fusion World cards carry a rarity receipt whose
`reference_identity.name` repeats the encoded name.

Zero rows in: `reference_cards.rarity`/`set_id`, `reference_sets.name`,
`reference_sealed_products.name`, `catalogue_products.set_name`/`variant`/`rarity`,
`card_gameplay_identities`, `comic_printing_details`, `reference_figure_products`,
`taxonomy_values`, `inventory_items`.

Left as recorded (observations/history): price quotes whose
`reference_identity.name` holds the old name (`reference_market_prices` 59 rows,
`reference_catalogue_prices` 7, `graded_asking_checks` 2), recognition history
(`recognition_candidates` 38 rows), and `reference_cards.evidence` of the Punk rows.

## Where it came from

- **Punk Records** (`Kuroro1990/OPTCG` on GitHub, `reference_feeds.punk`): the
  JSON stores names HTML-escaped (`"Kid &amp; Killer"`, Japanese
  `"ヨサク&amp;ジョニー"`). The importer stored them as-is. Catalogue products made
  from a scan's reference pick (`tcg.select_recognition_reference`) copy that name.
- **Bandai Fusion World checklist** (`reference_public.bandai_cards`): the image
  `alt` text is double encoded (`Babidi&amp;#039;s`); the HTML parser decodes one
  layer and left `&#039;`.

## Change

- `backend/app/html_text.py`: `decode_entities` (`html.unescape`, up to three
  passes for double encoding; non-strings unchanged).
- **Ingest:** Punk card and pack names (`reference_feeds.punk`), Punk pack art
  names (`reference_artwork.punk_pack_artwork`, so the art still matches the
  decoded index name), Bandai Fusion/Masters card and set names
  (`reference_public`; the Fusion rarity pages use the same parser, so rarity
  receipts bind the decoded name), and a backstop in
  `reference_library.save_reference_set` for every feed.
- **Matching:** `recognition_engine._norm` and `_name_aliases` (used by
  `_name_similarity`, `_ratio` and the CardSight mapping), `punk_records_client`
  name keys and returned names, and `cardtrader_recognition._norm`.
- **Not changed on purpose:** the Cardmarket price matchers. The Fusion World
  numbered matcher already decodes one layer and deliberately refuses
  double-encoded names (`tests/test_fusion_numbered_market.py`); One Piece
  artwork matching already unescapes. With names decoded at ingest and repaired
  by the migration, they see plain names.

## Data repair: `database/migrations/20261203153500_decode_html_entities_in_card_names.sql`

Not applied. It:

- decodes `catalogue_products.name`/`set_name` and `reference_cards.name`, only on
  rows whose text changes when decoded (exact `WHERE`, idempotent);
- on those reference rows only, updates the Fusion rarity receipt's
  `reference_identity.name` when it equals the old name (otherwise
  `fusion_official_rarity.verified_base_reference` would stop accepting 18
  verified C/UC rarities, and the writer never rewrites an existing receipt);
- audit: catalogue rows by the existing `catalogue_audit` trigger;
  `reference_cards` has no trigger, so the migration writes one
  `tcg.audit_events` row per changed card (`entity_type 'reference_cards'`,
  `entity_id` = md5 of the primary key as a uuid, old/new name and receipt
  name, request id `migration:20261203153500_…`);
- unique constraints: none includes the name (catalogue: `id`, `identity_key`;
  reference cards: provider, system, language, provider id), so nothing can
  collide. Extra guard: a catalogue product is skipped and reported (NOTICE) if
  another product with the same type, game, language, number, set and variant
  already has the decoded name. Production: none;
- leaves `refreshed_at` alone; no grant, RLS, schema or `tcg_api` change (runs
  as the owner); its decoder is a session-only `pg_temp` function, dropped at
  the end;
- includes a dry-run SELECT in its header. Dry run on production (3 Dec, in a
  rolled-back transaction): 2 catalogue rows, 111 reference rows, 18 receipts,
  nothing left encoded afterwards.

**Side effect to expect:** the Cardmarket guide quotes of the affected cards
(59 rows) record the old name in `reference_identity`; until the next daily
guide run rewrites them from the decoded name, those cards show no Cardmarket
guide price where the identity check applies. Apply the migration after the
code is deployed and before the daily price run (03:00 UK), or accept a gap of
up to a day for these ~110 cards.

**Order:** deploy the code first. A reference-library refresh with the new code
decodes `reference_cards` names by itself (the upsert replaces the name); the
migration also repairs the 2 catalogue products and the rarity receipts, which
a refresh does not.

## Shopify

No affected product is on Shopify: the 5 stock items of the two products have
no `shopify_inventory_links` row. If one is published later, it is built from
the (by then decoded) catalogue name. For a listing published before the fix,
the founder SEO re-sync (#1218) would pick it up: `GET
/api/v1/shopify/seo-resync/report` reads `catalogue_products.name` through
`shopify_seo_resync.CANDIDATES_SQL` for every PUBLISHED, non-test link,
rebuilds the SEO title and description and lists the product under
`would_change`; `POST /api/v1/shopify/seo-resync/apply` with
`{"confirm":"RESYNC_SEO_TEXT","product_ids":[...]}` writes and reads back only
those. That route changes the SEO title and description only, never the
product title itself, so a product title with "&amp;amp;" would need a separate fix.

## Tests

- `tests/test_html_entity_names.py`: decoding (incl. double encoding,
  idempotence), engine/CardSight equality (`Kid & Killer` == `Kid &amp; Killer`,
  ≥ 0.85), Punk client keys, CardTrader matcher (Cardmarket matchers unchanged), Punk feed and
  pack art at ingest (art still attached), Fusion double-encoded alt text,
  Masters and set names, Fusion rarity receipt still verified,
  `save_reference_set` backstop, migration rules (exact WHERE, only two tables,
  audit insert, no grants/RLS/deletes, dry run present, numbering).
- `tests/html_entity_names_pglite.mjs` (CI step in `ci.yml`): runs the migration
  in PGlite: decoded rows, receipts updated, clean and unknown-entity rows
  untouched, collision guard, audit rows (trigger and explicit), second run
  changes nothing and writes no audit rows, helper function gone.
