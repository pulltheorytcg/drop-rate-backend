# Japanese One Piece and Fusion World: accurate Japanese prices instead of mixed guides (24 December 2026)

Owner (24 Dec 2026), told that 3,779 Japanese rows show a Cardmarket guide that is not Japanese-only,
and offered hiding them: **"Change this to find a better solution that's accurate"**. Standing rule: a
price from another language is never shown as the card's own.

Read-only work: production rows read from Supabase (`ozrxenrdladkooixutmm`), Cardmarket's public
files and CardTrader's API read live on 24 Dec. Nothing was written to production, no Railway
setting changed, no migration. Code sits behind switches that are all off.

## 1. What the mixed figure is (measured)

All 3,779 rows (2,636 Punk Records + 392 Bandai One Piece, 751 Fusion World) show
`CARDMARKET_BULK_SINGLES` from `tcg.reference_market_prices`, `valuation_role`
`MIXED_NON_ENGLISH_REFERENCE`. **None is linked to the English Cardmarket product.** Every one
names a product in Cardmarket's separate Non-English / Asia-region expansion (checked against the
24 Dec product file: 3,779 of 3,779 in an expansion whose sealed products say "(Non-English)" or
"(Asia Region Legal)").

| Game | Region label on the quote | How the link was made | Rows |
|---|---|---|---|
| One Piece | Non-English | official JP + EN checklists, unique Non-English product | 1,298 |
| One Piece | Japanese | CardTrader exact printing → Cardmarket id | 887 |
| One Piece | Non-English | CardTrader base blueprint → Non-English id | 302 |
| One Piece | Asia Region Legal | official checklists (Punk Records) | 230 |
| One Piece | Asia Region Legal | official Bandai JP + EN, unique number in the expansion | 224 |
| One Piece | Asia Region Legal | CardTrader base blueprint → Non-English id | 87 |
| Fusion World | Japanese | CardTrader exact printing → Cardmarket id | 338 |
| Fusion World | Non-English | official FB02-FB11 checklists | 326 |
| Fusion World | Non-English | official FB01 checklist | 87 |

So the rows are not linked to the wrong product. The trouble is that Cardmarket's public price
file gives **one trend per product**, and a Non-English product holds Japanese, Simplified and
Traditional Chinese and Korean copies together (CardTrader lists `jp`, `zh-CN`, `zh-TW`, `kr` as
separate offer languages for the same cards). Cardmarket's public files cannot give a
Japanese-only figure. Cardmarket's per-language offer data is only on its website or its
seller API (see section 3).

## 2. Size and direction of the error

Compared with Japanese-only evidence: CardTrader offers whose own language field says `jp`, on the
one CardTrader printing that names the row's own Cardmarket product, under the existing CardTrader
guide rule (Near Mint, raw, 3+ sellers, at most 3x spread, median of each seller's lowest).
2,196 rows have such a figure (section 5).

| | Rows | Mixed ÷ Japanese, median | 25th-75th percentile | Mixed lower / higher |
|---|---|---|---|---|
| All | 2,196 | 0.30 | 0.21-0.50 | 2,136 / 50 (10 equal) |
| One Piece | 1,926 | 0.31 | 0.25-0.53 | 1,877 / 39 |
| Fusion World | 270 | 0.20 | 0.17-0.27 | 259 / 11 |
| Japanese figure £5 or more | 303 | 0.55 | 0.40-0.70 | 292 / 11 |
| Japanese figure £20 or more | 116 | 0.59 | 0.44-0.70 | 112 / 4 |

Part of the gap is the venue, not the language: CardTrader asking prices run above Cardmarket
trends in general, and 889 of the 2,196 Japanese figures sit at CardTrader's £0.10 lowest listing
price. Measured on the same cards' English twins (Cardmarket English trend vs CardTrader English
offers, same rule, 3,370 cards), Cardmarket's trend is 0.61x CardTrader's. Taking that out
(per-card ratio of the two ratios, 2,389 cards), the mixed guide is **about 0.6x the Japanese level**
(median 0.61; 25th-75th 0.37-1.00; 0.59 under £1, 0.69-0.70 above £5).

**Direction: the mixed guide understates Japanese cards, almost always, by roughly 30-40% once
the venue gap is removed (by 40-45% raw on cards over £5).** The mixed guide is higher than the
Japanese evidence on only 50 of 2,196 rows (2.3%). The customer-facing risk is underpricing Japanese
stock and showing buyers a figure that is not the card's, not overcharging. That is a reason to
replace it, not to hide it in a rush.

## 3. Sources checked

| Source | Result |
|---|---|
| **CardTrader API** (connected, token via proxy) | **Works.** Each blueprint lists the Cardmarket product ids it is (English and Non-English), and every offer states its language. 3,534 of 3,779 rows' products name exactly one CardTrader printing, including parallels and alternate arts. One expansion read with `language=jp` returns the Japanese offers. |
| Earlier CardTrader route (`cardtrader_japanese_guides`, 208 in its replay) | Skips any row that already shows a price, and every parallel. The mixed rows are the more traded cards, so they do much better (2,196 vs 208). |
| Cardmarket public files (`productList`, `priceGuide`, games 18 and 13) | One trend per product; no language split. Our rows are correctly on the Non-English products. Not a Japanese source. |
| Cardmarket seller API (MKM API 2.0, `articles` per product with a language filter) | Not called, not signed up. Would give Japanese-only offers on the same products. Needs an approved Cardmarket app and account; terms and cost to be read before any use. |
| eBay UK Browse | Not called from this container (no access here). Design only, below. |
| Japanese shops (e.g. Yuyu-tei, Cardrush), TCGplayer | Not verified. JPY shop prices or US prices: not UK market evidence, display rights unknown. |

eBay UK design (not built): the existing UK asking rule (3+ UK sellers) on searches by printed
number plus a Japanese marker (title "Japanese"/"JP" and the Language item aspect = Japanese),
exact number in the title, same identity rules; one search per release with paging, as football's
line sweep does. Its calls come from the shared eBay allowance, which another session manages.

## 4. What was built (all switches default off)

`backend/app/japanese_language_prices.py` (route) and `backend/app/japanese_language_display.py`
(display rule), run from the catalogue maintenance pass, hourly at most.

| Switch | Off | On |
|---|---|---|
| `TCG_JAPANESE_LANGUAGE_PRICES_ENABLED` | nothing runs, no call, no read, no receipt | a bounded dry-run pass with a receipt (`tcg.reference_sync_runs`, source `JAPANESE_LANGUAGE_PRICES`) |
| `TCG_JAPANESE_LANGUAGE_PRICES_APPLY_ENABLED` | dry run; catalogue unchanged | writes Japanese figures, **and** the catalogue shows a fresh Japanese figure in place of the mixed guide on that row |
| `TCG_JAPANESE_MIXED_GUIDES_WITHDRAWN` | mixed guides shown as today | the catalogue stops showing a mixed guide on any Japanese One Piece / Fusion World row; with no Japanese figure the row shows no price. **Takes effect only while the apply switch is on.** |
| `TCG_JAPANESE_LANGUAGE_PRICES_EXPANSION_LIMIT` | 10 | releases per pass (1-30); 2 + 2 per release CardTrader calls |

`DROP_RATE_CATALOGUE_BULK_HOLD` stops the pass before any call.

**Identity (CLAUDE.md section 9).** For a Japanese row whose shown figure is a mixed guide on
Cardmarket product P:
- exactly one CardTrader printing in the whole game names P (from the weekly CardTrader export
  `exact_printing_guides` already stores; read only, never fetched by this pass; no export, no price);
- its collector number without a treatment suffix (a, b, SP, TR) is the row's card number;
- a base row needs a base printing (no suffix, version only restating finish or rarity, not an SP,
  TR or alternate-art rarity); a `_p`/`_r` row needs a treatment printing; otherwise refused
  (a "Fixed Reprint" base or a plain "Feature Rare" parallel is refused);
- the live export of that release has exactly one single-card blueprint with that number naming P;
  P belongs to one of our rows only; a blueprint is never claimed by two rows;
- only offers whose own language field says `jp`; the existing CardTrader guide rule unchanged.

**Write.** The existing guarded catalogue write (`pokewallet_one_piece_market.WRITE_SQL`) into
`tcg.reference_catalogue_prices`, source `CARDTRADER_JAPANESE_ASKING` (label "Raw · Japanese ·
CardTrader Japanese-language asking"), seven-day life. It refuses a changed identity, never
replaces another feed's positive figure (even expired), and a rerun replaces only its own older
row. The mixed guide row is never written, changed or deleted. No inventory, owner, store price,
Shopify, listing or settlement row is read or written; stock values never read this source.

**Display.** Every catalogue price read joins the detail price row as `m` beside one identity
line. The rule is added next to that line and only narrows which `m` row is used; the read then
falls back to the catalogue price row as it already does. Applied where the catalogue sends its
queries: `catalogue_r2_live.fetch` (current SQL, bounded search, both R2 shortcuts, snapshot),
the snapshot path in `catalogue_browser`, and the shown-price fill (`catalogue_shown_prices`).
Both display switches off: every query is sent with exactly the same text (tested).

**Release order** (accurate prices land before mixed ones go):
1. Merge and deploy. Nothing changes.
2. `TCG_JAPANESE_LANGUAGE_PRICES_ENABLED=true`. Dry runs; check receipts (`linked`,
   `eligible_quotes`, `link_rejections`, `by_release`); expect about 2,196 quotes over 25 releases.
3. With the owner's go: `..._APPLY_ENABLED=true`. Figures are written and shown on their rows; mixed
   guides stay on rows without one.
4. Wait for a receipt with `cycle_complete: true` (every release read since apply began; 3 hourly
   passes at the default 10), then, with the owner's go: `TCG_JAPANESE_MIXED_GUIDES_WITHDRAWN=true`.

## 5. Replay (read only, 24 Dec): production rows × live CardTrader, through the module's functions

| Of the 3,779 | Rows |
|---|---|
| Another feed's figure in the catalogue table (expired PokeWallet 520, model value 37): the guarded write refuses | 557 |
| No CardTrader printing names the product | 94 |
| Base/parallel disagreement (refused) | 9 |
| Matched to exactly one printing | 3,119 |
| **Get an accurate Japanese figure (3+ Japanese sellers, spread passed)** | **2,196** (One Piece 1,926, Fusion World 270; 399 parallels) |
| Matched, fewer than 3 Japanese sellers | 295 |
| Matched, refused by the 3x spread rule | 628 |
| **Would lose their price under the withdraw switch** | **1,583** |

(Without the catalogue-table refusal, 2,455 would be priced; 259 of the 557 have Japanese
evidence. Replacing an expired PokeWallet figure would change another feed's row and is not done.)

### 40 pairs checked by eye (24 One Piece incl. 8 parallels, 16 Fusion World incl. 6 parallels; random, seed 24)

| # | Game | Our Japanese row | Japanese name | Release | CardTrader printing | Cardmarket Non-English product | Mixed shown | Japanese figure | Sellers |
|---|---|---|---|---|---|---|---|---|---|
| 1 | One Piece | `OP01-043` (Punk Records) | しのぶ | ブースターパック ROMANCE DAWN【OP-01】 | 244552 `OP01-043` Shinobu | 768289 "Shinobu (OP01-043)" | £0.04 | £0.10 | 7 |
| 2 | One Piece | `OP10-086` (Punk Records) | シリュウ | ブースターパック 王族の血統【OP-10】 | 323920 `OP10-086` Shiryu | 802292 "Shiryu (OP10-086)" | £0.06 | £0.10 | 7 |
| 3 | One Piece | `OP02-084` (Punk Records) | ブルゴリ | ブースターパック 頂上決戦【OP-02】 | 245142 `OP02-084` Blugori | 768500 "Blugori (OP02-084)" | £0.06 | £0.10 | 7 |
| 4 | One Piece | `OP17-048` (Bandai Official) | シキ | ブースターパック 世界最強の戦士【OP-17】 | 406178 `OP17-048` Shiki | 904865 "Shiki (OP17-048)" | £0.12 | £0.22 | 7 |
| 5 | One Piece | `OP06-065` (Punk Records) | ヴィンスモーク・ニジ | ブースターパック 双璧の覇者【OP-06】 | 280915 `OP06-065` Vinsmoke Niji | 746329 "Vinsmoke Niji (OP06-065)" | £0.07 | £0.10 | 7 |
| 6 | One Piece | `OP17-008` (Bandai Official) | ジョズ | ブースターパック 世界最強の戦士【OP-17】 | 406138 `OP17-008` Jozu | 904814 "Jozu (OP17-008)" | £0.02 | £0.13 | 7 |
| 7 | One Piece | `OP17-069` (Bandai Official) | ジャック | ブースターパック 世界最強の戦士【OP-17】 | 406199 `OP17-069` Jack | 904895 "Jack (OP17-069)" | £0.02 | £0.13 | 7 |
| 8 | One Piece | `OP17-012` (Bandai Official) | ブレンハイム | ブースターパック 世界最強の戦士【OP-17】 | 406142 `OP17-012` Blenheim | 904818 "Blenheim (OP17-012)" | £0.03 | £0.10 | 7 |
| 9 | One Piece | `OP09-102` (Punk Records) | クローバー博士 | ブースターパック 新たなる皇帝【OP-09】 | 313114 `OP09-102` Professor Clover | 786520 "Professor Clover (OP09-102)" | £0.03 | £0.10 | 7 |
| 10 | One Piece | `OP09-070` (Punk Records) | ナミ | ブースターパック 新たなる皇帝【OP-09】 | 313122 `OP09-070` Nami | 786452 "Nami (OP09-070)" | £0.03 | £0.10 | 7 |
| 11 | One Piece | `OP14-002` (Punk Records) | ウルージ | ブースターパック 蒼海の七傑【OP-14】 | 363150 `OP14-002` Urouge | 861766 "Urouge (OP14-002)" | £0.03 | £0.14 | 7 |
| 12 | One Piece | `OP01-080` (Punk Records) | ミス・ダブルフィンガー(ザラ) | ブースターパック ROMANCE DAWN【OP-01】 | 244616 `OP01-080` Miss Doublefinger(Zala) | 768339 "Miss Doublefinger(Zala) (OP01-080)" | £0.03 | £0.10 | 7 |
| 13 | One Piece | `EB03-029` (Punk Records) | 不届き者‼控えよ‼ | エクストラブースター ONE PIECE Heroines Edition【EB-03】 | 358369 `EB03-029` Insolent Fool!! Stand Down!! | 858310 "Insolent Fool!! Stand Down!! (EB03-029)" | £0.03 | £0.10 | 7 |
| 14 | One Piece | `OP16-082` (Bandai Official) | 錦えもん | ブースターパック 決戦の刻【OP-16】 | 393083 `OP16-082` Kin'emon | 890474 "Kin'emon (OP16-082)" | £0.13 | £0.63 | 7 |
| 15 | One Piece | `OP01-110` (Punk Records) | 福ロクジュ | ブースターパック ROMANCE DAWN【OP-01】 | 244657 `OP01-110` Fukurokuju | 768376 "Fukurokuju (OP01-110)" | £0.02 | £0.10 | 7 |
| 16 | One Piece | `OP08-092` (Punk Records) | ページワン | ブースターパック 二つの伝説【OP-08】 | 299387 `OP08-092` Page One | 771732 "Page One (OP08-092)" | £0.07 | £0.12 | 7 |
| 17 | One Piece | `EB04-052_p1` (Punk Records) | サンジ | エクストラブースター EGGHEAD CRISIS【EB-04】 | 376070 `EB04-052a` Sanji (Alternate Art) | 871490 "Sanji (EB04-052)" | £3.56 | £5.01 | 7 |
| 18 | One Piece | `OP13-001_p2` (Punk Records) | モンキー・Ｄ・ルフィ | ブースターパック 受け継がれる意志【OP-13】 | 354300 `OP13-001a` Monkey.D.Luffy (Alternate Art) | 845244 "Monkey.D.Luffy (OP13-001)" | £10.27 | £18.44 | 7 |
| 19 | One Piece | `OP13-042_p1` (Punk Records) | エドワード・ニューゲート | ブースターパック 受け継がれる意志【OP-13】 | 354282 `OP13-042a` Edward.Newgate (Alternate Art) | 845311 "Edward.Newgate (OP13-042)" | £3.25 | £8.43 | 7 |
| 20 | One Piece | `OP07-107_r1` (Punk Records) | フランキー | プレミアムブースター ONE PIECE CARD THE BEST vol.2【PRB-02】 | 351728 `OP07-107` Franky (Reprint) | 838948 "Franky (OP07-107)" | £0.02 | £0.13 | 7 |
| 21 | One Piece | `OP16-014_p1` (Bandai Official) | マルコ | ブースターパック 決戦の刻【OP-16】 | 392996 `OP16-014a` Marco (Alternate Art) | 890384 "Marco (OP16-014)" | £2.41 | £6.57 | 7 |
| 22 | One Piece | `OP15-032_p1` (Punk Records) | ブルック | ブースターパック 神の島の冒険【OP-15】 | 375928 `OP15-032a` Brook (Alternate Art) | 875023 "Brook (OP15-032)" | £12.13 | £16.82 | 7 |
| 23 | One Piece | `OP05-002_p1` (Punk Records) | ベロ・ベティ | ブースターパック 新時代の主役【OP-05】 | 268444 `OP05-002a` Belo Betty (002 | Alternate Art) | 733276 "Belo Betty (OP05-002)" | £5.46 | £10.27 | 7 |
| 24 | One Piece | `OP17-046_p1` (Bandai Official) | グロリオーサ | ブースターパック 世界最強の戦士【OP-17】 | 406279 `OP17-046a` Gloriosa (Alternate Art) | 904863 "Gloriosa (OP17-046)" | £2.21 | £9.27 | 7 |
| 25 | Fusion World | `584002:FB02-025` (Bandai Official) | ベルガモ | ブースターパック 烈火の闘気[FB02] | 286583 `FB02-025` Bergamo | 809898 "Bergamo (FB02-025) [Fusion World]" | £0.02 | £0.11 | 7 |
| 26 | Fusion World | `584002:FB02-002` (Bandai Official) | アニラーザ | ブースターパック 烈火の闘気[FB02] | 286588 `FB02-002` Anilaza | 809870 "Anilaza (FB02-002) [Fusion World]" | £0.08 | £0.12 | 7 |
| 27 | Fusion World | `584003:FB03-121` (Bandai Official) | バーダック | ブースターパック 怒りの咆哮[FB03] | 295630 `FB03-121` Bardock | 790346 "Bardock (FB03-121) [Fusion World]" | £0.63 | £1.67 | 4 |
| 28 | Fusion World | `584002:FB02-130` (Bandai Official) | ブルマ | ブースターパック 烈火の闘気[FB02] | 286164 `FB02-130` Bulma | 810066 "Bulma (FB02-130) [Fusion World]" | £0.07 | £1.10 | 3 |
| 29 | Fusion World | `584002:FB02-083` (Bandai Official) | セル | ブースターパック 烈火の闘気[FB02] | 286580 `FB02-083` Cell | 809979 "Cell (FB02-083) [Fusion World]" | £0.02 | £0.12 | 7 |
| 30 | Fusion World | `584001:FB01-131` (Bandai Official) | メタルクウラ | ブースターパック 覚醒の鼓動[FB01] | 276964 `FB01-131` Meta-Cooler | 768701 "Meta-Cooler (FB01-131) [Fusion World]" | £0.02 | £0.10 | 7 |
| 31 | Fusion World | `584002:FB02-019` (Bandai Official) | 天津飯 | ブースターパック 烈火の闘気[FB02] | 286171 `FB02-019` Tien Shinhan | 809892 "Tien Shinhan (FB02-019) [Fusion World]" | £0.02 | £0.12 | 7 |
| 32 | Fusion World | `584001:FB01-030` (Bandai Official) | 集結！第7宇宙代表 | ブースターパック 覚醒の鼓動[FB01] | 276877 `FB01-030` Assemble, Representatives of Universe 7! | 768585 "Assemble, Representatives of Universe 7! (FB01-030) [Fusion World]" | £0.02 | £0.10 | 7 |
| 33 | Fusion World | `584002:FB02-028` (Bandai Official) | ラベンダ | ブースターパック 烈火の闘気[FB02] | 286551 `FB02-028` Lavender | 809901 "Lavender (FB02-028) [Fusion World]" | £0.02 | £0.11 | 7 |
| 34 | Fusion World | `584002:FB02-020` (Bandai Official) | バジル | ブースターパック 烈火の闘気[FB02] | 286594 `FB02-020` Basil | 809893 "Basil (FB02-020) [Fusion World]" | £0.02 | £0.11 | 7 |
| 35 | Fusion World | `584001:FB01-001_p1` (Bandai Official) | 孫悟空 | ブースターパック 覚醒の鼓動[FB01] | 278342 `FB01-001a` Son Goku (Alternate Art) | 768551 "Son Goku // Son Goku (FB01-001) [Fusion World]" | £1.64 | £27.33 | 6 |
| 36 | Fusion World | `584001:FB01-002_p1` (Bandai Official) | ビルス | ブースターパック 覚醒の鼓動[FB01] | 278330 `FB01-002a` Beerus (Alternate Art) | 768553 "Beerus // Beerus (FB01-002) [Fusion World]" | £8.71 | £18.17 | 5 |
| 37 | Fusion World | `584002:FB02-089_p1` (Bandai Official) | 孫悟飯：未来 | ブースターパック 烈火の闘気[FB02] | 286181 `FB02-089a` Son Gohan : Future (Alternate Art) | 810000 "Son Gohan : Future (FB02-089) [Fusion World]" | £1.99 | £3.81 | 4 |
| 38 | Fusion World | `584004:FB04-114_p1` (Bandai Official) | トランクス：GT | ブースターパック 限界を超えし者[FB04] | 310127 `FB04-114a` Trunks : GT (Alternate Art) | 835131 "Trunks : GT (FB04-114) [Fusion World]" | £13.65 | £8.43 | 3 |
| 39 | Fusion World | `584001:FB01-050_p1` (Bandai Official) | トランクス：未来 | ブースターパック 覚醒の鼓動[FB01] | 278338 `FB01-050a` Trunks : Future (Alternate Art) | 768609 "Trunks : Future (FB01-050) [Fusion World]" | £2.92 | £10.61 | 6 |
| 40 | Fusion World | `584001:FB01-109_p1` (Bandai Official) | ギニュー | ブースターパック 覚醒の鼓動[FB01] | 278328 `FB01-109a` Ginyu (Alternate Art) | 768677 "Ginyu (FB01-109) [Fusion World]" | £2.30 | £5.48 | 7 |

All 40 agree: the Japanese name is the Japanese printing of CardTrader's English name for the same
number and the same treatment (base, alternate art, SP, reprint), and the Cardmarket product the
row already used is the one CardTrader lists for that printing.

## 6. Not done, not verified, limits

- **Owner approval needed** before `..._APPLY_ENABLED` or `TCG_JAPANESE_MIXED_GUIDES_WITHDRAWN`:
  the 4 Dec decision was that CardTrader identifies cards only. `..._ENABLED` (dry run) shows nothing.
- 889 of the 2,196 Japanese figures are CardTrader's £0.10 lowest listing price: an asking floor,
  not a measured value. Accurate as "what Japanese copies are offered at", not as a sale price.
- Other readers still use the mixed guide, unchanged: the coverage receipt (still counts the rows as
  `MIXED_LANGUAGE_GUIDE`), stock reference values (`inventory_catalogue_reference`), Drop Rate
  estimates (`drop_rate_estimates` pools `MIXED_NON_ENGLISH_REFERENCE`), the owner portal and
  recognition reference prices, and the R2 market file used to order value pages.
- After a switch change the stored browse order (`catalogue_shown_prices`) catches up at its next
  sweep (at most 3 hours); the R2 snapshot's catalogue-price copy catches up at its next publish,
  and until then a preferred row on that route can show no price.
- Japanese Pokémon rows with mixed guides (398) are out of scope and untouched.
- eBay UK and Cardmarket's seller API were not called.

## 7. Tests

- `tests/test_japanese_language_prices.py` (42): display off = identical query text for every
  browse shape; withdraw alone does nothing; apply/withdraw rules, idempotent, Pokémon and English
  untouched; every reader still has the anchor; wiring; identity (row and printing kinds, SP/TR/
  reprint/fixed reprint, two printings, number disagreement, shared product, another feed's figure,
  live blueprint ambiguity, wrong game); pass (dry run writes nothing, apply writes guarded rows
  from Japanese offers only, rerun identical, 429 keeps cursor and keeps the finished release,
  401 on first release, invalid provider data, cursor rotation and cycle completion, no export);
  maintenance (off = no call or read, bulk hold, no token, not due, dry run → apply replays the
  window, database failure recorded, never raised).
- `tests/japanese_language_prices_postgres.py` (PGlite in CI): the real guarded write (dry run,
  apply, rerun, an older run arriving late, changed identity, another feed's expired figure, mixed
  rows byte-identical) and 24 catalogue reads over 4 switch states × current SQL / R2 snapshot /
  R2 index as the restricted API role with row security on. Fails if the rule is removed (checked).

Blocked hosts: none met. `downloads.s3.cardmarket.com` and `api.cardtrader.com` answered.
