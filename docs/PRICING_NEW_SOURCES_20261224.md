# Prices for categories with no route: Japanese One Piece / Fusion World, Naruto, football at scale, figures (24 December 2026)

Owner goal (24 Dec 2026): "Let's get pricing on everything then". This covers the categories that had
no working price route. Read-only research against production and live sources; code behind switches
that are off. No production write, no migration, no deploy.

## 1. Japanese One Piece and Japanese Dragon Ball Fusion World

**Source found and verified by live calls: CardTrader's official API** (token already held; the proxy adds
it). CardTrader lists a printing once (a "blueprint") and each offer states its own language
(`onepiece_language` / `dragonball_language`). `GET /marketplace/products?expansion_id=..&language=jp`
returns the cheapest Japanese offers of every blueprint in a release in one call. Checked 24 Dec on all
150 One Piece and Fusion World releases: every returned offer carried `jp`; prices arrive in GBP.

Before this, the Japanese rows that show a price carry a Cardmarket guide that mixes every language
(`CARDMARKET_BULK_SINGLES`, 2,636 Punk Records + 392 Bandai One Piece + 751 Fusion World rows). That is
outside this change and worth a separate owner decision under the "never another language's price" rule.

**Built:** `backend/app/cardtrader_japanese_guides.py`, run from the catalogue maintenance pass.

| Switch | Default | Effect |
|---|---|---|
| `TCG_CARDTRADER_JAPANESE_GUIDES_ENABLED` | off | Off: nothing runs, no call, no read, no receipt. On: a pass at most hourly |
| `TCG_CARDTRADER_JAPANESE_GUIDES_APPLY_ENABLED` | off | Off: dry run with a receipt. On: writes |
| `TCG_CARDTRADER_JAPANESE_GUIDES_EXPANSION_LIMIT` | 10 (1-30) | Releases per pass; 3 + 2 per release CardTrader calls |

`DROP_RATE_CATALOGUE_BULK_HOLD` stops it before any call. Receipts: `tcg.reference_sync_runs`,
source `CARDTRADER_JAPANESE_GUIDES` (no migration needed; `catalogue_job_runs` only accepts a fixed list).

Identity (only the **base printing of a card in its own release**):
- Japanese row is a base row (no `_p`/`_r`), printed with its own release's code (OP12-056 in 【OP-12】,
  FB09-001 in [FB09]). Reprints, promos, parallels and alternate arts are not priced.
- The English checklist has exactly one name for that number in the same release and (One Piece) the
  same rarity.
- CardTrader has exactly one release whose code and title both name it (CardTrader's `st04` is titled
  "ST-05", so it is refused), and in it exactly one single-card blueprint with exactly that number
  (no letter suffix, not Alternate Art/DON!!), the English name and (where stated) the rarity.
- Only offers whose own language field says Japanese count. A blueprint is never shared by two numbers.

Price: the existing CardTrader guide rule, unchanged (`cardtrader_bulk_guides.asking_guide`): raw, Near
Mint, one confirmed unit, in stock, not signed/altered, seller not on holiday, one finish, 3+ different
sellers, each seller's lowest, lowest seven, at most 3x spread, median. GBP as served; anything else
through the existing ECB provider. Seven-day life. The only change to the shared code is a language
parameter; English behaviour is unchanged (tested).

Written through the existing guarded catalogue write (`pokewallet_one_piece_market.WRITE_SQL`) to
`tcg.reference_catalogue_prices`, source `CARDTRADER_JAPANESE_ASKING`: refuses a changed identity, never
replaces another feed's positive price, a rerun only replaces its own older row. Rows already holding a
fresh price are skipped. Stock (inventory) values never read this source (they use a source whitelist).

**Display effect when the apply switch is on:** the browse row shows the figure as its price (bare
figure; the founder basis reads "Raw · Japanese · CardTrader Japanese-language asking"). This source is
an asking price from an EU marketplace (CardTrader), the same kind of evidence as the eBay UK asking
prices already shown. Note the earlier owner decision (4 Dec) that CardTrader identifies cards only
(`TCG_CARDTRADER_PRICES_ENABLED`); this switch is separate and needs the owner's go.

**Replay (read only, 24 Dec):** production checklist rows x live CardTrader data, through the module's
own functions.

| | Fusion World JP | One Piece JP |
|---|---|---|
| Unpriced Japanese rows | 2,741 | 1,822 |
| of which base rows in their own release with a CardTrader release | 1,290 | 117 |
| matched to exactly one blueprint | 1,223 | 96 |
| **would be priced (3+ Japanese sellers, spread passed)** | **201** | **7** |
| matched, 0 / 1 / 2 Japanese sellers | 312 / 313 / 229 | 14 / 35 / 12 |
| matched, refused by the spread rule | 168 | 28 |

The limit is how few Japanese copies are offered on CardTrader, not matching. The rest of the One
Piece gap is parallels, promos and PRB reprints (not priced: telling parallels apart needs artwork
matching, CLAUDE.md section 9). 39 releases have work; a full cycle at 10 a pass takes 4 hourly passes.

### 40 pairs checked by eye (all 7 One Piece, 33 random Fusion World; seed 24)

| # | Game | Our Japanese row | Japanese name | Release | CardTrader blueprint | CardTrader (English) name | CT rarity | Price | Sellers |
|---|---|---|---|---|---|---|---|---|---|
| 1 | One Piece | `ST06-006` (Punk Records) | たしぎ | ST06 | 250477 `ST06-006` | Tashigi | Common | £0.92 | 3 |
| 2 | One Piece | `ST06-010` (Punk Records) | ヘルメッポ | ST06 | 250458 `ST06-010` | Helmeppo | Common | £0.10 | 7 |
| 3 | One Piece | `ST06-014` (Punk Records) | 衝撃波 | ST06 | 250472 `ST06-014` | Shockwave | Common | £0.10 | 7 |
| 4 | One Piece | `ST07-007` (Punk Records) | シャーロット・ブリュレ | ST07 | 250493 `ST07-007` | Charlotte Brulee | Common | £0.10 | 7 |
| 5 | One Piece | `ST21-001` (Punk Records) | モンキー・D・ルフィ | ST21 | 323533 `ST21-001` | Monkey.D.Luffy | Leader | £13.32 | 5 |
| 6 | One Piece | `OP12-056` (Bandai Official) | モンキー・Ｄ・ガープ | OP12 | 343873 `OP12-056` | Monkey.D.Garp | Super Rare | £0.31 | 7 |
| 7 | One Piece | `ST10-010` (Bandai Official) | トラファルガー・ロー | ST10 | 266793 `ST10-010` | Trafalgar Law | Super Rare | £0.25 | 7 |
| 8 | Fusion World | `584202:SB02-057` (Bandai Official) | ドラム | SB02 | 357484 `SB02-057` | Drum | Uncommon | £0.42 | 4 |
| 9 | Fusion World | `584011:FB11-071` (Bandai Official) | 美しき災厄 | FB11 | 412922 `FB11-071` | Beautiful Calamity | Common | £0.22 | 3 |
| 10 | Fusion World | `584201:SB01-024` (Bandai Official) | ナッパ | SB01 | 338592 `SB01-024` | Nappa | Rare | £0.45 | 4 |
| 11 | Fusion World | `584011:FB11-107` (Bandai Official) | トーマ(大猿) | FB11 | 412966 `FB11-107` | Tora (Great Ape) | Uncommon | £0.18 | 3 |
| 12 | Fusion World | `584011:FB11-066` (Bandai Official) | 孫悟空 | FB11 | 412917 `FB11-066` | Son Goku | Common | £0.18 | 3 |
| 13 | Fusion World | `584011:FB11-109` (Bandai Official) | トテッポ(大猿) | FB11 | 412968 `FB11-109` | Borgos (Great Ape) | Common | £0.18 | 3 |
| 14 | Fusion World | `584011:FB11-100` (Bandai Official) | セリパ(大猿) | FB11 | 412958 `FB11-100` | Fasha (Great Ape) | Common | £0.18 | 3 |
| 15 | Fusion World | `584011:FB11-077` (Bandai Official) | ゴクウブラック | FB11 | 412929 `FB11-077` | Goku Black | Common | £0.18 | 3 |
| 16 | Fusion World | `584201:SB01-040` (Bandai Official) | 魔人ブウ：純粋悪 | SB01 | 338595 `SB01-040` | Majin Buu : Pure Evil | Common | £0.27 | 5 |
| 17 | Fusion World | `584201:SB01-012` (Bandai Official) | セル | SB01 | 338525 `SB01-012` | Cell | Super Rare | £2.49 | 3 |
| 18 | Fusion World | `584009:FB09-123` (Bandai Official) | ゴジータ：GT | FB09 | 377863 `FB09-123` | Gogeta : GT | Secret Rare | £16.33 | 7 |
| 19 | Fusion World | `584201:SB01-056` (Bandai Official) | プーアル | SB01 | 338596 `SB01-056` | Puar | Uncommon | £0.46 | 3 |
| 20 | Fusion World | `584011:FB11-075` (Bandai Official) | キャベ | FB11 | 412927 `FB11-075` | Cabba | Common | £0.26 | 3 |
| 21 | Fusion World | `584202:SB02-034` (Bandai Official) | クリリン | SB02 | 357454 `SB02-034` | Krillin | Uncommon | £0.26 | 3 |
| 22 | Fusion World | `584011:FB11-104` (Bandai Official) | 孫悟空 | FB11 | 412962 `FB11-104` | Son Goku | Common | £0.18 | 3 |
| 23 | Fusion World | `584202:SB02-006` (Bandai Official) | 孫悟飯：少年期 | SB02 | 357418 `SB02-006` | Son Gohan : Childhood | Rare | £3.78 | 3 |
| 24 | Fusion World | `584009:FB09-069` (Bandai Official) | ブロリー | FB09 | 376317 `FB09-069` | Broly | Rare | £0.18 | 7 |
| 25 | Fusion World | `584007:FB07-100` (Bandai Official) | 神様 | FB07 | 347485 `FB07-100` | Kami | Rare | £0.46 | 3 |
| 26 | Fusion World | `584007:FB07-077` (Bandai Official) | クウラ | FB07 | 347458 `FB07-077` | Cooler | Rare | £0.51 | 3 |
| 27 | Fusion World | `584201:SB01-014` (Bandai Official) | 王立防衛軍の抵抗 | SB01 | 338570 `SB01-014` | The Royal Defence Force's Last Stand | Common | £0.27 | 5 |
| 28 | Fusion World | `584009:FB09-068` (Bandai Official) | ピッコロ：SH | FB09 | 376316 `FB09-068` | Piccolo : SH | Rare | £0.27 | 4 |
| 29 | Fusion World | `584009:FB09-088` (Bandai Official) | パイクーハン | FB09 | 377856 `FB09-088` | Paikuhan | Uncommon | £0.26 | 3 |
| 30 | Fusion World | `584301:ST01-070` (Bandai Official) | ベジット | ST01 | 405058 `ST01-070` | Vegito | Secret Rare | £8.88 | 7 |
| 31 | Fusion World | `584202:SB02-009` (Bandai Official) | 天津飯 | SB02 | 357422 `SB02-009` | Tien Shinhan | Common | £0.26 | 3 |
| 32 | Fusion World | `584008:FB08-122` (Bandai Official) | ブロリー | FB08 | 362071 `FB08-122` | Broly | Secret Rare | £26.14 | 5 |
| 33 | Fusion World | `584007:FB07-103` (Bandai Official) | クリリン | FB07 | 347494 `FB07-103` | Krillin | Rare | £0.45 | 4 |
| 34 | Fusion World | `584202:SB02-018` (Bandai Official) | ゴテンクス | SB02 | 357433 `SB02-018` | Gotenks | Common | £0.29 | 4 |
| 35 | Fusion World | `584011:FB11-096` (Bandai Official) | 全能の結晶 | FB11 | 412953 `FB11-096` | Omnipotence Crystallized | Common | £0.22 | 3 |
| 36 | Fusion World | `584006:FB06-120` (Bandai Official) | ブロリー：BR | FB06 | 331382 `FB06-120` | Broly : BR | Secret Rare | £28.22 | 6 |
| 37 | Fusion World | `584009:FB09-114` (Bandai Official) | ブラ：GT | FB09 | 376356 `FB09-114` | Bulla : GT | Rare | £0.18 | 5 |
| 38 | Fusion World | `584011:FB11-027` (Bandai Official) | 人造人間18号 | FB11 | 412865 `FB11-027` | Android 18 | Uncommon | £0.18 | 3 |
| 39 | Fusion World | `584201:SB01-013` (Bandai Official) | セルジュニア | SB01 | 338524 `SB01-013` | Cell Jr. | Uncommon | £0.42 | 4 |
| 40 | Fusion World | `584011:FB11-022` (Bandai Official) | ベジータ | FB11 | 412859 `FB11-022` | Vegeta | Uncommon | £0.18 | 3 |

All 40 agree: the Japanese name is the Japanese printing of CardTrader's English name for the same
number (e.g. ドラム = Drum, トテッポ(大猿) = Borgos (Great Ape), 閻魔宮 = Enma's Palace).

## 2. Naruto (Bandai legacy 4,487, Kayou 2,679 rows)

- **CardTrader:** no Naruto card game. "Naruto: Shippuden" and "Boruto" there are Funko figure lines.
- **Cardmarket:** our bulk/guide code covers games 1, 3, 6, 13, 18, 19; Cardmarket has no Naruto game
  (not re-checked by call today).
- **TCGCSV / TCGplayer:** `tcgcsv.com` is blocked from this container; TCGplayer figures are US prices
  (never shown as a UK value).
- **eBay UK** is the only marketplace route: Kayou titles carry the printed code (`SR-055`, `NRB09-R-034`),
  so a set-level sweep like football's (one search per Kayou set and rarity, 200 listings a call) is the
  cheap design; Bandai legacy cards (2006-2010 English, `n1420`) are thinly listed in the UK and will price
  only where 3 sellers exist. Both need calls from the shared eBay allowance (other session's area).
- **Paid:** none found that covers Naruto with UK display rights. PriceCharting (USD 49/month,
  "internal use only") and hobbyDB/Pop Price Guide (from USD 1,200 set-up) were already ruled out for
  display in docs/FIGURE_MARKET_20261219.md; Naruto coverage there not verified.
- **Owner would need to provide:** a share of the eBay allowance for a Naruto set sweep (or approve
  building one), nothing else.

## 3. Football at scale

Measured from production receipts (19-23 Dec): 782 eBay calls read 153,213 listings, 11,934 matched
one exact card, 2,967 distinct cards seen, 389 cards ever priced, 314 base cards priced now (347
printings live). No observation since 23 Dec 05:29 UTC.

The sweep already uses "one search returns many cards" (one search per product line, 200 listings a
call). Time to cover 71,912 cards:

| Route | Calls | At 300 a day (football share) | At all 500 a day |
|---|---|---|---|
| One card at a time, up to 7 calls (`catalogue_asking`) | 503,384 | 4.6 years | 2.8 years |
| One card at a time, 1 call | 71,912 | 240 days | 144 days |
| Line sweep, first read of all 209 visible lines | about 4,600 (23 swept lines: about 500 calls for the 100,000 reachable listings; 186 unswept older lines assumed alike) | about 15 days | about 9 days |

The line sweep reaches every line in about two weeks, but under the 3-seller rule it does not price
most cards: on the 23 lines read, 314 of about 13,600 published rows have a price (2.3%), and only 776
cards (about 5.7%) were ever seen with 3+ sellers. Keeping prices inside the 3-day life costs about
500 calls per 3 days for those 23 lines alone, most of the share. **No call budget prices 71,912
football cards under the three-UK-seller rule; the UK market does not list most of them three-deep.**

Cheapest honest improvement (proposed, not built):
1. **Lines over eBay's 10,000-result ceiling** (6 lines; Topps Premier League 2025-26 has 96,139 listings,
   10,000 reachable): split into "<line> <player>" searches for the players already matched most often.
   On the top 12 lines about 680 printings sit at exactly 2 sellers (114 on Topps PL 2025-26 alone),
   the cards most likely to reach 3 with full reach. About 1-2 calls per player page; same matching rules.
2. **Line aliases** (`TCG_FOOTBALL_SWEEP_LINE_ALIASES_ENABLED`, built 20 Dec): "line not written" is the
   largest rejection (1,255 of 2,000 listings on one page).
Not built because the change lives in `football_listing_sweep.py` paging and state, which the session
fixing eBay call sharing is changing now; its yield cannot be measured from this container (no eBay
access here); and the measured limit is UK market depth and the 3-day refresh cost, not query shape.

## 4. Figures (6 products: 4 reviewed Funko, 2 Nendoroid)

- **Realistic route: eBay UK listings**, already built (`figure_market.py`, docs/FIGURE_MARKET_20261219.md):
  needs the owner to switch on `TCG_FIGURE_MARKET_ENABLED` (+ `TCG_ASKING_NO_CARDMARKET_FEED_ENABLED`),
  migration `20261219130000_figure_market.sql` applied, and an eBay allowance share (first pass about
  4-6 weeks at 500-768 calls a day). Nendoroid needs its own identity rule (maker number / JAN) first.
- **CardTrader:** 339 Funko expansions with box numbers (useful identity), but **0 live offers** on a
  popular line checked (Stranger Things, 62 blueprints). Not a price route today.
- PriceCharting / hobbyDB: paid, display restricted (see the figure doc).

## Blocked hosts

`tcgcsv.com` (403 from the proxy). eBay was not tried from here.

## Tests

`tests/test_cardtrader_japanese_guides.py`: identity (own release, base only, parallel never, reprint
never, two blueprints, name/rarity/English disagreement, CardTrader code/title disagreement, two
checklists of one printing), offers (Japanese only, missing language, graded, played, two sellers,
spread, signed, bundle, mixed finish; English guide unchanged), pass (switch off = no call or read,
dry run writes nothing, apply writes one guarded row, retry within the hour, bulk hold, no token,
429/401 keep cursor and write nothing, invalid provider data, database failure recorded, rerun
idempotent, dry-run to apply replays its window), wiring and stock-value isolation.
