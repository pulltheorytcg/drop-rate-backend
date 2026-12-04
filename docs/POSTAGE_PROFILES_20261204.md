# Postage for sports cards, comics, manga and Funko Pops (4 Dec 2026)

Owner decision, 4 Dec 2026: sports cards use exactly the trading-card packaging; comics and
figures need a workable postage option so people can list them. Figures means Funko Pops first.

**Read this first: nothing below was read on a primary page.** On 4 Dec 2026 the research
session could not open any source page. `www.royalmail.com` answers automated readers with
"Access Denied" (its content network refuses them, even once the host was allowed), and every
other site (Post Office, eBay, Shopify help, CGC, BCW, Funko, packaging retailers, book
retailers) was outside the session's network. Every figure in this document is therefore
**UNVERIFIED**: it is what a web search result showed for the page named, on 4 Dec 2026, or a
long-standing figure where the row says so. A person must open the two Royal Mail price guides
in "Sources" and weigh one packed parcel of each kind before any kind is switched on.

## 1. What a postage profile is today

One row of `tcg.shopify_shipping_profiles` per seller and profile key
(migrations `20260925162748`, `20260925172500`):

| Field | Meaning |
| --- | --- |
| `profile_key` | Kind of parcel. Chosen from the item by `shopify_completeness.shipping_profile_key` |
| `label` | Name shown to founders, for example "Raw card - Royal Mail Tracked 48 Large Letter" |
| `weight_value`, `weight_unit` | Packed weight. The Shopify publisher writes it to the product and checks it by read-back |
| `package_length_mm`, `package_width_mm`, `package_height_mm` | Packed size |
| `empty_package_weight_grams` | Packaging without the item |
| `carrier`, `service_name` | "Royal Mail", "Tracked 48" |
| `shipping_package_gid` | Optional Shopify saved-package id. The only remote id on a profile. Empty on the card defaults |
| `active`, `version`, `notes` | Switch, optimistic lock, free text |

What a profile does **not** hold:

* **The price to the buyer.** On Shopify the buyer pays the shop's checkout delivery rate, set in
  Shopify admin, not in this code. Last read-only audit recorded in `BUILD_STATUS.md` (10 Oct
  2026): one General delivery profile, UK Standard £4.99, Express £6.99, free Standard from £50.
  On eBay the buyer pays the single account postage policy "Drop Rate - Royal Mail Tracked 48",
  kept at `TCG_EBAY_STANDARD_SHIPPING_MINOR` (owner decision 29 Nov 2026: £2.90).
* **A per-kind channel id.** There is no Shopify delivery-profile id and no per-kind eBay
  fulfilment policy id anywhere in the code. eBay has one policy id for the whole account
  (`TCG_EBAY_FULFILLMENT_POLICY_ID`, or the one saved by "Complete setup").
* **A margin.** None is added for cards, so none is added here.

Trading cards offer two profiles, fixed in code (founder standard of 25 Sep 2026) and copied
to a seller the first time a card of theirs is approved. A seller does not choose between
options; the item's form chooses:

| Key | Item | Packed size (mm) | Packed weight | Empty | Service |
| --- | --- | --- | --- | --- | --- |
| `RAW_CARD` | Raw card (sleeve, toploader, mailer) | 110 x 145 x 21 | 40 g | 27 g | Tracked 48 Large Letter |
| `GRADED_CARD` | Graded slab | 116 x 164 x 25 | 120 g | 33 g | Tracked 48 Large Letter |

The one-tap Sell sheet uses these two through `quick_sell.ensure_default_shipping_profile`.
Since 3 Dec an item with no profile is refused when listed (`listing_shipping.py`).

## 2. Sports cards

A sports card is a catalogue product of type `CARD` (system `SPORTS_CARDS`), so it already
resolved to `RAW_CARD` or `GRADED_CARD` through the same function as a trading card. No code
branch exists for sports cards and none was added. Tests now pin that a sports card and a
trading card of the same form (raw, toploader, graded slab) get the same key, the same seller
wording and the same one-tap checks.

## 3. Royal Mail formats and prices (all UNVERIFIED, see top)

Format limits. Long-standing published limits, **not read on 4 Dec 2026**:

| Format | Max size | Max weight |
| --- | --- | --- |
| Large Letter | 35.3 x 25 x 2.5 cm | 750 g stamped; search result says 1 kg for Tracked Large Letter bought online |
| Small Parcel | 45 x 35 x 16 cm | 2 kg |
| Medium Parcel | 61 x 46 x 46 cm | 20 kg (steps 2 / 10 / 20 kg) |

Prices, as shown in search results for Royal Mail's guides "valid from 5 October 2026":

| Format | Tracked 48 online | Tracked 48 Post Office | Tracked 24 online | 2nd Class Signed For |
| --- | --- | --- | --- | --- |
| Large Letter | £2.90 | £3.45 (label unclear) | £3.90 | £3.55 / £3.90 / £4.40 / £4.70 (100 / 250 / 500 / 750 g) |
| Small Parcel to 2 kg | £3.75 | £4.70 | £4.80 | £6.20 |
| Medium Parcel to 2 kg | £5.70 | £7.60 | £6.75 | not found |

Not found at all: compensation included with Tracked 48 and Tracked 24 (a superseded January
2026 guide said Signed For "up to £20"); eBay's own label prices; Shopify Shipping's Royal Mail
rates; any price change announced for after 4 Dec 2026 (Royal Mail changed prices in April and
October 2026).

## 4. Item sizes (all UNVERIFIED, search results on 4 Dec 2026)

| Item | Size (mm) | Weight | Where the figure was shown |
| --- | --- | --- | --- |
| Modern US comic, single issue | 260 x 168; thickness about 3 (commonly quoted, no source) | 60-90 g (commonly quoted, no source) | printivity.com |
| Comic bag and board, current size | board 267 x 171 x 0.7; bag 267 x 175-178 | not found | bcwsupplies.com, bagsunlimited.com |
| Graded comic slab (CGC, CBCS) | 330 x 210 x about 13. Sources conflict (also 290 x 218). CGC publishes no size | 400-510 g (one blog) | custompictureframes.com, mycomicscollection.com |
| Manga volume, English (One Piece vol. 1) | 190 x 127 x 20 | 180-193 g | easons.com, harryhartog.com.au, bokus.com |
| Manga 3-in-1 omnibus | 188 x 127 x 33 | 406 g | sureshotbooks.com, harryhartog.com.au |
| Deluxe hardcover (Berserk Deluxe vol. 1) | 260 x 190 x 50 | about 1.8 kg | blackwells.co.uk, wordery.com |
| Japanese tankobon | about 173 x 105 to 182 x 128 | not found | no source identified |
| Funko Pop, standard 4 inch box | 160 x 115 x 90 | figure 113-170 g; boxed weight not found | toynk.com |
| Funko Pop 6 inch "Super" box | 229 x 165 x 140 (another guide: 203 x 165 x 140) | not found | Funko box guides |
| Funko Pop 10 inch "Jumbo" box | about 330 x 230 x 215 | not found | popandfigures.com |
| Soft 0.5 mm pop protector, 4 inch | 162 x 121 x 95 | not stated | thecardiacs.com |
| Rigid comic book wrap (Lil Packaging C-COM) | 285 x 195, takes 0-40 thick | not found | lilpackaging.com |
| Book wrap (Lil Packaging C1) | 216 x 154, takes 0-55 thick | not found | lilpackaging.com |
| Flat mailer box (Vistaprint basic) | outside 350 x 250 x 50, inside 345 x 245 x 45 | 130 g | vistaprint.co.uk |
| Single-wall box 8 x 6 x 6 inch | inside 203 x 152 x 152 | about 100 g (from a 6 inch cube at 80 g) | tesco.com, polypostalpackaging.com |
| Single-wall box 12 x 9 x 6 inch | inside 305 x 229 x 152 | not found | polypostalpackaging.com |

How graders pack: CGC describes a box within a box with bubble wrap between; a CBCS forum
thread describes comics between cardboard sheets in a rigid comic mailer.

## 5. Packed parcels and recommendation

Weights below are sums of the unverified figures above, rounded up. One default per kind.
"Buyer price" is the Royal Mail Tracked 48 online price read in section 3, margin zero.

| Kind (profile key) | Default packing | Packed size (mm) | Weight band | Format and service | Buyer price to cover the service |
| --- | --- | --- | --- | --- | --- |
| Comic, single issue (`COMIC_BOOK`) | Bagged and boarded, in a rigid cardboard comic mailer | 285 x 195 x 10 | 200 g (empty 105 g); under 1 kg | Large Letter, Tracked 48 | £2.90 |
| Graded comic slab (`GRADED_COMIC`) | Bubble wrap, card corner protection, flat cardboard box | 350 x 250 x 50 | 700 g (empty 180 g); under 2 kg | Small Parcel, Tracked 48 | £3.75 |
| Manga volume (`MANGA_BOOK`) | Cardboard book wrap, or bubble wrap in a padded bag | 216 x 154 x 30 | 300 g (empty 70 g); under 2 kg | Small Parcel, Tracked 48 | £3.75 |
| Funko Pop, standard box (`FUNKO_POP_BOX`) | Pop protector, then a strong 8 x 6 x 6 inch box with padding on every side | 209 x 158 x 158 | 400 g (empty 200 g); under 2 kg | Small Parcel, Tracked 48 | £3.75 |

Why these, and the alternatives:

* **Comic.** A boarded comic in a rigid mailer is about 8 mm thick, inside the 25 mm Large
  Letter limit. Alternatives: Tracked 24 Large Letter (£3.90); Small Parcel Tracked 48 (£3.75)
  in a box, for thick issues or more than four comics.
* **Graded comic.** The slab is under Large Letter length and width but, wrapped, is thicker
  than 25 mm, so Small Parcel. The box found (inside 345 x 245 x 45) leaves only about 7 mm at
  each end of a 330 mm slab: measure a real slab in a real box first. Alternatives: Tracked 24
  Small Parcel (£4.80); Medium Parcel Tracked 48 (£5.70) if a deeper, better padded box is
  wanted. Royal Mail Tracked compensation was not found; a high-value slab may need Special
  Delivery, as cards over £75 already do for labels (`shipping_labels.parcel_service`).
* **Manga.** A 20 mm volume plus any wrap is on or over the 25 mm Large Letter limit, so the
  default is Small Parcel. Alternative: Large Letter Tracked 48 (£2.90) for a volume no thicker
  than about 18 mm in a thin board envelope, which needs measuring per book and is not built.
  Omnibus and deluxe editions weigh up to 1.8 kg; they still fit Small Parcel (2 kg) but not
  the 300 g weight in this profile. The code cannot tell them apart from a standard volume
  today (see follow-ups).
* **Funko Pop.** A 90 mm deep box with padding needs about 150 mm inside. A single-wall box of
  152 mm inside is about 158 mm outside, just under the 160 mm Small Parcel limit; a
  double-wall box of the same inside size is about 166 mm and becomes a Medium Parcel (£5.70).
  So the default is a strong single-wall box. Alternatives: double-wall box as Medium Parcel
  Tracked 48 (£5.70); Tracked 24 Small Parcel (£4.80). Jumbo, Super, Rides, Deluxe, multi-packs
  and other figures have no profile and stay refused.

Several items in one parcel (not built, see follow-ups):

| Parcel | Fits | Format |
| --- | --- | --- |
| 2 to 4 comics in one rigid mailer | Yes, about 8 mm for the first and 4 mm for each more; 5 is on the limit | Large Letter |
| 2 manga volumes in one book wrap | Yes, about 45 mm | Small Parcel |
| 3 manga volumes | Yes in a larger wrap (Lil Packaging C2), about 65 mm, about 700 g | Small Parcel |
| 2 Funko Pops in a 12 x 9 x 6 inch single-wall box | Yes, about 800 g, 158 mm deep | Small Parcel |

## 6. What was built

* `backend/app/postage_profiles.py` is the one list of Drop Rate's packaging standards. The two
  card standards moved there unchanged; `quick_sell.DEFAULT_SHIPPING_PROFILES` is the same
  object. It adds the four standards in section 5, each with plain packing words for sellers.
* `shipping_profile_key` now returns `GRADED_COMIC` for a slabbed comic or manga (it was
  `COMIC_BOOK` or `MANGA_BOOK`) and `FUNKO_POP_BOX` for a figure whose recorded details say
  Funko and a "Pop" product line with no larger-format word. Any other figure stays
  `UNSUPPORTED_FIGURE`.
* **The switch.** There is no remote id to wait for (section 1), so the new standards wait for
  a founder's confirmation instead: environment variable `TCG_POSTAGE_SHOPIFY_READY_KEYS`, a
  comma-separated list of `COMIC_BOOK`, `GRADED_COMIC`, `MANGA_BOOK`, `FUNKO_POP_BOX`. Empty by
  default. Cards never depend on it.
  * Kind not named: listing is refused with "Drop Rate hasn't set up postage for comics on
    Shopify yet, so this item can't go on sale. It is still saved." (422 to the seller; 409
    naming the key in the founder check queue.) Nothing is written.
  * Kind named: the seller's listing request, or the founder's approval, copies the standard
    into the seller's own profile row in the same transaction, once. A row the seller already
    has is never changed; one that was switched off refuses with "switched off".
* The item page shows the packing words and service for comics, manga and figures.
* Founders can create or edit rows for the two new keys on the existing Shopify settings
  routes (`/api/v1/shopify/shipping-profiles`), for their own stock.
* No migration: `profile_key` already allows any upper-case key, and nothing is seeded.

## 7. What the lead must do before switching a kind on

1. Open both Royal Mail guides in "Sources" and check the section 3 prices and limits.
2. Pack one real item of the kind as section 5 says. Weigh and measure it. If it differs,
   change the numbers in `postage_profiles.py` first.
3. Shopify admin, Settings, Shipping and delivery: confirm the UK rate a buyer pays is at least
   the Tracked 48 price for that parcel (£2.90 Large Letter, £3.75 Small Parcel). The last
   recorded rate was £4.99; it has not been re-read. No new delivery profile or id is needed
   unless you want comics or figures priced differently from cards.
4. Shopify: the collections "Comics" and "Manga" must exist (the publisher refuses otherwise).
5. Before merging, check production for slabbed comics that already have a seller or founder
   `COMIC_BOOK` or `MANGA_BOOK` profile: after this change they need a `GRADED_COMIC` profile.
   `select i.inventory_code from tcg.inventory_items i join tcg.catalogue_products p on
   p.id=i.catalogue_id where p.product_type='COMIC' and i.grading_company is not null;`
6. Railway, backend service: set `TCG_POSTAGE_SHOPIFY_READY_KEYS` to the kinds confirmed, for
   example `COMIC_BOOK,MANGA_BOOK`.
7. eBay: nothing to create yet. eBay listing is cards only (`ebay_sales.py`: "eBay v1 supports
   individual cards only"). When comics or figures are added there, the Small Parcel kinds need
   their own eBay postage policy (business policies, postage) at £3.75, and code to choose a
   policy per kind; today one policy id serves the whole account.

## 8. Not built (follow-ups)

* **Figures cannot publish to Shopify yet.** A Funko Pop can now be listed and approved, but
  the Shopify product plan has no category, collection or product type for figures, and the
  publisher's item query does not read figure details, so publication stays blocked. That is
  a separate build.
* **eBay for comics, manga and figures** (section 7, step 7).
* **Several items in one parcel.** Cards combine only when a Shopify label is bought (up to
  four raw cards, `TCG_SHOPIFY_LABEL_MAX_RAW_CARDS_PER_PARCEL`); nothing combines at checkout.
  Not extended to books or figures.
* **Shopify labels** (built, switched off) read only `RAW_CARD` and `GRADED_CARD` and send
  every parcel as an envelope. Boxes need a package type first.
* **Omnibus and deluxe manga, magazine-size and older comics, larger Funko boxes** need their
  own keys and a recorded format to choose them by.

## Sources

None could be opened; each was seen only as a search result on 4 Dec 2026.

* Royal Mail online price guide, valid from 5 Oct 2026:
  https://www.royalmail.com/sites/royalmail.com/files/2026-10/online-price-guide-october-2026-v1.pdf
* Royal Mail "Our prices" (Post Office), valid from 5 Oct 2026:
  https://www.royalmail.com/sites/royalmail.com/files/2026-10/our-prices-october-2026-v1.pdf
* https://www.royalmail.com/prices2026 , https://www.royalmail.com/prices2027 , https://www.royalmail.com/tracked-48
* Secondary price summaries: https://www.mailcoms.co.uk/news/royal-mail-postage-rates-now-in-effect/ ,
  https://www.mailcoms.co.uk/news/royal-mail-signed-for-prices-2026/ , https://knowthecost.co.uk/royal-mail-calculator
* Comics: https://www.printivity.com/insights/standard-comic-book-size ,
  https://www.bcwsupplies.com/blog/tag/bags/ ,
  https://www.bagsunlimited.com/basic-boards-new-comic-backings-6-34-x-10-12-024-inch-thick-double-white-coated-side-is-acid-free
* Slabs: https://www.cgccomics.com/grading/holder/ (no sizes), https://www.custompictureframes.com/comic-book-frames ,
  https://mycomicscollection.com/en/blog/conserver-slabs-cgc/ ,
  https://www.cgccomics.com/news/article/8324/shipping-collectibles-cgc/ ,
  https://forum.cbcscomics.com/topic/2137/submitting-books-packaging/
* Manga: https://www.easons.com/one-piece-eiichiro-oda-9781569319017 ,
  https://www.harryhartog.com.au/products/one-piece-vol-1-eiichiro-oda-9781569319017 ,
  https://sureshotbooks.com/products/one-piece-omnibus-edition-vol-1-9781421536255 ,
  https://www.wordery.com/book/berserk-deluxe-volume-1/kentaro-miura/9781506711980
* Funko: https://www.toynk.com/blogs/funko-pop/funko-pop-box-dimensions ,
  https://popandfigures.com/collector-tips/funko-pop-box-dimensions-and-how-much-funko-pops-weigh ,
  https://www.thecardiacs.com/products/v2-premium-protectors-for-funko-pop-figures-4-inch-0-50mm
* Packaging: https://lilpackaging.com/products/c-com , https://lilpackaging.com/collections/book-wraps-packaging ,
  https://www.vistaprint.co.uk/stationery/stamps/basic-mailer-boxes , https://www.tesco.com/shop/en-GB/products/325976554 ,
  https://www.polypostalpackaging.com/single-wall-boxes
