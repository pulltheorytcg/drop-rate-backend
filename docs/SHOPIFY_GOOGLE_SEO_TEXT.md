# Google Shopping text (Shopify SEO title and description)

The Shopify **Google & YouTube** channel is believed to send each product's
**SEO title** and **SEO description** to Google Merchant Center. **This is not
verified:** Shopify's developer docs (SEOInput) say nothing about the channel,
so whether Merchant Center gets the SEO title or the product title must be
checked in Merchant Center after the one-product canary below. Either way the
SEO title is Shopify's page `<title>`, which Google search shows. On 2 Dec 2026 Merchant Center's "Update descriptions
for Trading Cards" report flagged 1,104 of about 1,473 entries (491 products × 3
country feeds) as missing **Game** and **Series**.

## What the text says now

Built in `backend/app/shopify_completeness.py` (`seo_title`, `seo_description`)
from the same database item as every other storefront field.

- **Title** (up to **70** characters: Shopify uses it as the page title,
  Google search cuts titles at about 70, and Shopify's admin counts 70).
  Card name and number always come first. Then, each only if the whole title
  still fits, in this order of importance: short game name ("Pokémon TCG",
  "One Piece TCG", "Dragon Ball Super TCG", "DBS Fusion World"), grade for
  slabs ("PSA 10"), language, set, series, rarity, raw condition. A part that
  does not fit is dropped whole; a word is cut only when the card name alone
  is longer than 70 (the number is kept). Example: "Tyranitar ex 211/197 |
  Obsidian Flames | Pokémon TCG | English" (62). "| Drop Rate" is gone
  (Google already shows the shop name). "Normal" finish, placeholders
  ("Unknown", "n/a", "-") and anything already in the card name are left out.
  Finish is no longer in the title; it is in the description.
- **Description** (up to 320 characters, Shopify's meta-description field;
  the same text is the website's meta description, and search results show
  about the first 160 characters, so the facts come first): one sentence with
  name, number, rarity (One Piece codes spelled out, e.g. "Super Rare (SR)"),
  finish, set, **series** and full **game** name, then language and condition
  or grade, then "Individually tracked single card from Drop Rate." (dropped
  first if space runs out).
- **Sealed:** name always; then game, language, "Sealed", set, series as
  space allows. The description says "sealed <game> product", set, series,
  language and seal status. **Comics/manga:** unchanged
  wording, without "| Drop Rate" in the title.

## Series

Cards have no series in the database, so `backend/app/tcg_series.py` maps set
names to series from fixed tables. Unmapped sets get no series. It never
guesses from card numbers or partial names.

| Game | Series shown | Source checked (read-only, 2 Dec 2026) |
|---|---|---|
| Pokémon (English) | Sword & Shield / Scarlet & Violet / Mega Evolution | TCGdex set ids in `tcg.reference_sets` (`swsh*`, `sv*`, `me*`) |
| Pokémon (Japanese) | same | TCGdex Japanese ids (`S*`, `SV*`, `M*`) matched to the catalogue's English names, e.g. Ruler of the Black Flame = SV3, MEGA Dream ex = M2a |
| One Piece | Bandai code, e.g. OP-10, EB-04, PRB-02, ST-12 | Bandai's official set names, which carry the code |
| Dragon Ball Super | Masters | the game is the Masters game |
| Dragon Ball Super Fusion World | Fusion World | the game |

Every set behind today's 491 live products was checked. Not mapped on purpose:
promotion, release-event, pre-release and tournament card sets; "Learn Together
Deck Set"; Japanese "Start Deck 100 Battle Collection" (series not confirmed);
sealed tins/collections. Adding a set is a one-line change to the table, with a test.

## Not added: Google GTIN/MPN metafields

The Google & YouTube app's `mm-google-shopping` metafields (e.g.
`custom_product`, `mpn`) are documented only by third-party apps and forum
posts, which disagree on whether the channel reads them, and they live on
variants, not products. Shopify's own docs could not confirm them, so nothing
was added. A card number is also not a manufacturer part number.

## Updating the ~491 live listings

New and re-published listings get the new text automatically. Live
listings keep the old text until the re-sync below is run.
`backend/scripts/resync_shopify_seo_text.py`
(`backend/app/shopify_seo_resync.py`):

- reads PUBLISHED, non-test Shopify links (database session is read-only)
  and builds each item exactly as publishing does;
- pooled offers (several copies, one product) get one update; if copies
  would disagree on the text, that product is skipped;
- before each change it re-reads the live product and skips it unless it is
  ACTIVE, has one variant and carries the linked SKU;
- changes **only** `seo.title` and `seo.description`. It never changes price,
  stock, status, publication, media, collections, title or body text, and it
  never writes to the database;
- reads every product back. If the SEO text did not land exactly, or
  anything else on the product changed, it stops at once. The comparison
  ignores only leading/trailing and repeated spaces; Shopify's docs describe
  no other change to these fields, so nothing else is loosened;
- pacing: waits `--pause` seconds between products (default 0.5). A Shopify
  call that fails with a retryable error (HTTP 429 throttle, 5xx, timeout, as
  `ShopifyApiError.retryable` reports) is retried up to `--max-retries` times
  (default 3; waits 5, 10, 20 s for 429 and 2, 4, 8 s otherwise, capped at
  30 s). A Shopify GraphQL "THROTTLED" error returned with HTTP 200 is
  retried the same way; the wait is (requested cost − currently available) ÷
  restore rate from Shopify's `throttleStatus`, kept between 1 s and 30 s
  (5, 10, 20 s if Shopify gives no figures). Other GraphQL errors are not retried.
  A product whose calls still fail is one ERROR; three products in a row with
  errors stop the run;
- listings already showing the new text are left alone, so running it twice is safe.

### How to run it (after the PR is merged and deployed)

**Each step below needs the owner's separate yes** (dry run, then one
product, then all). A yes for one step is not a yes for the next.

Run from a workstation already logged in to the Railway CLI. Use the same
`drop-rate-api-live` service as the other one-off tools.

1. **Dry run (owner's yes).** This only reads and changes nothing:

   ```sh
   railway ssh -p 9329767b-b092-495c-bf18-75cf69c28536 \
     -e 6f00816c-b630-4d0b-bcc1-26ac71fa712d \
     -s 6aa92310-153f-4fc9-9e22-dc338282605b -- \
     env PYTHONPATH=backend python backend/scripts/resync_shopify_seo_text.py
   ```

   Expect `"mode": "DRY_RUN"` and `counts` such as `{"WOULD_UPDATE": 491}`,
   plus five before/after examples. Any `SKIPPED` rows list a reason.

2. **One listing first (canary, owner's yes).** Change one product and check
   it read back exactly:

   ```sh
   railway ssh -p 9329767b-b092-495c-bf18-75cf69c28536 \
     -e 6f00816c-b630-4d0b-bcc1-26ac71fa712d \
     -s 6aa92310-153f-4fc9-9e22-dc338282605b -- \
     env PYTHONPATH=backend python backend/scripts/resync_shopify_seo_text.py --apply --limit 1
   ```

   Expect `{"UPDATED": 1, "NOT_REACHED": ...}`. `READ_BACK_MISMATCH` means
   Shopify changed the text it stored. Stop and investigate before step 3.
   Then check the product in Merchant Center (next day): does its title show
   the new SEO title or the product title? Record the answer here.

3. **Everything else (owner's yes).** Run the same command again without `--limit 1`.
   Repeat it until `counts` show only `UNCHANGED` (and any `SKIPPED` rows
   you have looked at).

4. **Check Google.** Merchant Center re-reads the feed within about a day.
   The "Update descriptions for Trading Cards" count should fall.

`--product gid://shopify/Product/<id>` limits a run to one product.

Undo: there is no automatic undo. The old text came from the previous code,
so after reverting the code, running the same script puts the old wording back.
