# Small listing pictures: 500x500 minimum for Google (2 Dec 2026)

## Why

Google Merchant Center rejects product images under 500x500 px from 31 Jan 2027.
On 2 Dec 2026, 25 live Dragon Ball Super listings had a main picture under that
(Shopify readback, read-only). Owner decision, 2 Dec 2026: fix them all. The
"SAMPLE" watermark on One Piece pictures is **out of scope** (owner, 2 Dec 2026:
"leave that, we'll deal with it later"); see "One Piece SAMPLE findings" below.

| Cards | Live | Main picture now | After fix |
|---|---|---|---|
| BT13 Supreme Rivalry | 9 | 251x350 (CardTrader original) | 500x698 (2.0x) |
| BT18 Dawn of the Z-Legends | 7 | 313x437 (CardTrader original) | 500x699 (1.6x) |
| BT20 / BT23 / BT24 | 3 | ~470x656 (CardTrader original) | 500x698 (1.06x) |
| BT13-131, BT18-004/018/025/043/044 pre-release | 6 | 260x364 (Bandai card list) | held for a person's check |

## Image sources measured (2 Dec 2026)

| Source | Resolution | Watermark | Exact printing |
|---|---|---|---|
| CardTrader blueprint original, DBS Masters BT13 / BT18 | 251x350 / 313x437 | none | yes (existing exact blueprint match) |
| CardTrader blueprint original, DBS BT20–BT24 | 470x656 | none | yes |
| CardTrader blueprint original, DBS BT28+ and Fusion World | 715x1000 and larger | none | yes |
| Bandai dbs-cardgame.com card list | 260x364 | none | card number only; pre-release stamp not proven |
| Bandai onepiece-cardgame.com card list (EN and JP) | 600x838 | **"SAMPLE"** | yes |
| CardTrader blueprint original, One Piece | 600x838 (some 470x656, 868x1212) | **"SAMPLE"** on every one of 137 live English printings checked | yes for a single base or single parallel |
| TCGdex (Pokémon) | 600x825 | none | yes |

No free source we already use has a Dragon Ball BT13–BT24 picture at 500px.
The fix therefore enlarges the **same** exact-printing picture (no crop,
border, text or other change; at most 2x; shorter side exactly 500 px). The
original source URL stays recorded on the row, and the note records the
original and new size and the new content hash.

## What changed

- `backend/app/listing_image_size.py`: measure, enlarge (at most 2x), upload bytes to Shopify Files.
- `backend/app/stock_listing_image.py` (Sell time): a stock picture under 500px is enlarged before upload,
  so new listings can be offered to Google. If it cannot be read or would need more than 2x, the original is
  used as before and the #1162 rule keeps that product off Google. A sale never waits on this.
- `backend/app/listing_image_backfill.py` + `backend/scripts/fix_small_listing_images.py`: dry-run-first
  backfill for live listings (below).
- `backend/app/shopify_client.py`: read a product's pictures with sizes, make a picture the main one,
  remove one picture from one product; `get_file` now returns width and height.

Never touched: price, stock, title, description, Online Store publication, graded slabs (PSA/ACE keep their
own photos), real photos, products with more than one picture. The old stock-picture row is kept, marked
REJECTED/REVOKED with the reason; nothing is deleted.

## How to run it (after the PR is merged and deployed)

Run inside the live API service, the same way as other one-off scripts (Railway SSH from an authenticated
workstation; never copy production credentials elsewhere). `<founder uuid>` is the founder's own user id.

1. Dry run, which changes nothing:

   ```sh
   railway ssh -p 9329767b-b092-495c-bf18-75cf69c28536 \
     -e 6f00816c-b630-4d0b-bcc1-26ac71fa712d \
     -s 6aa92310-153f-4fc9-9e22-dc338282605b -- \
     env PYTHONPATH=backend python backend/scripts/fix_small_listing_images.py --actor-user-id <founder uuid>
   ```

   Expected: `WOULD_FIX` 19, `HELD_FOR_CHECK` 6, everything else `ALREADY_OK` or `SKIPPED_GRADED`.
   `needs_attention` lists anything that will not be fixed, with a plain reason.

2. Apply, only if the dry run looks right: the same command with `--apply` added at the end.
   Expected: `FIXED` 19, each with `google_channel: OFFERED_TO_GOOGLE`.

3. Pre-release cards: someone checks the six pictures against the real cards. If each one shows the exact
   pre-release printing, run step 2 again with `--include-held`. If not, leave them; they stay on the
   shop and off Google.

4. Running it again is safe: fixed products report `ALREADY_OK`. If a run stops half way (`FAILED`
   entries), just run it again; it reuses any picture it already made.

Exit code 1 means at least one product reported `FAILED`.

## One Piece SAMPLE findings (not fixed, for later)

- Bandai's English and Japanese card lists stamp "SAMPLE" across every card (600x838).
- CardTrader's One Piece pictures are the same stamped images: 135 of 137 live English printings were
  pixel copies of Bandai's (mean difference ≤1.6/255); the other 2 were different crops, still stamped.
- 22 further English printings (promos, reprints, cards with two or more parallels) have no exact single
  CardTrader match. Japanese has no clean source at all (CardTrader art is English; §9).
- Not tested: PokéWallet's free image endpoint (needs its key).

## Tests

`tests/test_listing_image_size.py`, `tests/test_listing_image_backfill.py`, `tests/test_stock_listing_image.py`.
