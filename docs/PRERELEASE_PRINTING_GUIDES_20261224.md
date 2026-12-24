# Pricing coverage, 24 Dec 2026: what is unpriced, why, and the pre-release stamp rule

Owner (24 Dec 2026): "Let's get pricing on everything then". This part covers cards for which
a price source already exists but no match was made. Everything here was measured read-only on
production (Supabase project `ozrxenrdladkooixutmm`) and replayed against the live
Cardmarket files and CardTrader exports of 24 Dec. Nothing was written to production.

## 1. Measured coverage (24 Dec, CATALOGUE_COVERAGE receipt of 16:14 UTC)

Cards, by line and language. "Exact" = a verified exact-print GBP quote; "guide" = a current
Cardmarket guide (the figure the catalogue shows); "none" = no price, with the receipt's reason.

| Line | Language | Cards | Exact | Guide | None | Reasons for none |
|---|---|---|---|---|---|---|
| Pokémon (SQL) | English | 21,440 (+2,480 digital) | 12,645 | 8,071 | 724 | STALE_EVIDENCE 556, EXACT_QUOTE_UNAVAILABLE 151, US_CONTEXT_ONLY 17 |
| Pokémon (SQL) | Japanese | 13,361 | 9,829 | 398 | 3,134 | STALE_EVIDENCE 3,134 |
| One Piece | English | 4,785 | 0 | 3,599 | 1,186 | PROVIDER_MAPPING_REQUIRED 1,165, STALE 20, model value 1 |
| One Piece | Japanese | 5,032 | 0 | 3,028 | 2,004 | SOURCE_ACCESS_REQUIRED 1,824, STALE 117, model value 63 |
| One Piece | Unknown / Chinese | 284 / 14 | 0 | 0 | 298 | PROVIDER_MAPPING_REQUIRED |
| Dragon Ball Masters | English | 9,255 | 0 | 5,758 | 3,497 | PROVIDER_MAPPING_REQUIRED 2,679, STALE 606, model value 212 |
| Dragon Ball Fusion World | English | 4,636 | 0 | 2,296 | 2,340 | PROVIDER_MAPPING_REQUIRED 2,331, STALE 4, model value 5 |
| Dragon Ball Fusion World | Japanese | 3,499 | 0 | 751 | 2,748 | SOURCE_ACCESS_REQUIRED 2,741, model value 7 |
| Naruto (Bandai / Kayou) | Unknown | 4,487 / 2,679 | 0 | 0 | 7,166 | SOURCE_ACCESS_REQUIRED (no source) |
| Magic (file) | English | 154,015 (153,913 released) | 0 | 146,706 (95.3%) | 7,207 | NO_CARDMARKET_LINK 4,821, FINISH_NOT_PRICED 2,386 |
| Yu-Gi-Oh! (file) | English | 45,622 | 0 | 40,197 (88.1%) | 5,425 | NO_CARDMARKET_LINK 5,425 |
| Lorcana (file) | English | 3,519 | 0 | 3,412 (97.0%) | 107 | NO_CARDMARKET_LINK 107 |
| Sports cards (file) | English | 71,912 | 314 | 0 | 71,598 | NO_SOURCE |
| Figures (file) | n/a | 4 | 0 | 0 | 4 | NO_SOURCE |

Browse figures (`tcg.catalogue_shown_prices`, products / with a shown figure; includes digital
and sealed rows): Pokémon cards EN 24,083 / 21,029, JP 13,362 / 10,227, sealed 2,988 / 2,182;
One Piece cards EN 4,815 / 3,600, JP 5,039 / 3,029, sealed 559 / 284; Masters cards 9,261 / 6,440,
sealed 325 / 262; Fusion World cards EN 4,641 / 2,299, JP 3,499 / 751, sealed 161 / 89.

## 2. Why the English "provider mapping required" cards are unmatched

The rows have a price row with no quote: every adapter looked and refused. Replaying
`exact_printing_guides.exact_links` on 24 Dec reproduces the production receipt exactly (One
Piece English 3,387 linked, Fusion World within the export's age).

**Fusion World English (2,331).**
- 1,002 in Bandai's four "Release Event Pack" checklists: refused as `set_not_tied` (the set
  name is a range of releases, not one release). These are stamped event printings. Fixed below
  where it can be proven: 103.
- 726 in "Promotion Card" (E-/FP- numbers, promo parallels): no release code; the FP promo
  adapter takes only unique numbers.
- 144 in starter decks FS11 to FS14: CardTrader does not yet offer English (FS11, FS12) or has no
  numbered blueprints (FS13, FS14).
- 153 in Manga Boosters SB01/SB02: E- numbers (no release code), no Cardmarket ID at CardTrader,
  several parallels of one number.
- 64 in FB12: 45 of them link with today's CardTrader export under the existing rule; production
  uses a stored export up to a week old, so they come in at its next weekly refresh. No change.

**One Piece English (1,165).**
- 416 in "Promotion card" / "Other Product Card": no release code.
- About 490 in Premium Boosters PRB-01/PRB-02 and about 170 in boosters: two or more parallels
  or reprints of one number. Our library's `_p1`/`_p2` carry no variant label; CardTrader
  distinguishes "Alternate Art" from "Manga Panel Alternate Art", but matching ours to theirs
  would be by order, which the reviewed rule refuses. Needs a source that names each Bandai
  printing id's variant.
- 54 in starter decks ST-11, ST-15, ST-19, ST-20: no CardTrader printing.

**Masters English (2,679).**
- About 1,800 numbered `<card>_PR`, `_PR02`, `_SPR`, `_BD`: stamped or promotional versions of
  booster cards. The CardTrader bridge keys on rarity, which a stamp does not change. Fixed
  below where proven: 158.
- 714 in "Promotion Cards"; 807 unsuffixed rows across themed boosters, draft boxes and
  expansions (not diagnosed row by row).

## 3. Why "stale evidence" appears

**Masters (606).** About 570 are guides from the PokeWallet Dragon Ball feed, last written 25
to 30 Oct. Its job (`POKEWALLET_DBS_PRICES`) has no run since 4 Dec, and its last runs matched
0 cards. The feed is not running in production (switch or key), so this is not a scheduling
fault in code. Whether to bring it back is the owner's call. Another 11 are CardTrader asking
guides for cards that now have no offers; 25 are old model values.

**Pokémon (EN 556, JP 3,134).** Not a scheduling fault. When TCGdex answers with no price,
`reference_market.FAILED_REFRESH_SQL` moves only `retry_after` (6 hours) and leaves
`checked_at` alone. These cards are asked every day: on 24 Dec all 10,775 rows last checked
before 5 Nov carry `retry_after` of 24 Dec. The receipt calls them STALE_EVIDENCE only because
`checked_at` is old. The real reason is that TCGdex names no Cardmarket price for them. Japanese:
mostly vintage and promo sets (PMCG, neo, E-series, VS, web, PCG, SM-P, SV-P) and the newest
Mega sets (M1L, M2, M3). The Japanese CardTrader exact rule (on) refuses 3,211 as `set_not_tied`
and 9,057 because Cardmarket's sealed products for the expansion are not marked Japanese. A safe
fix needs a source that proves a Cardmarket product is the Japanese printing. Not changed here.
Suggested follow-up: label these EXACT_QUOTE_UNAVAILABLE in the receipt.

## 4. The rule built here: pre-release stamped printings (switch `TCG_PRERELEASE_PRINTING_GUIDES_ENABLED`, default off)

`backend/app/prerelease_printing_guides.py`, called from the existing daily `REFERENCE_PRICES`
job (`dragon_ball_market.refresh_dragon_ball_prices`). The full rule is in the module text.
In short: a reviewed set and release, one library printing per number, exactly one CardTrader
blueprint whose version says "Pre-Release Stamp(ed)", offered in English, with one Cardmarket
ID. That product must be a Dragon Ball single in the dedicated pre-release Cardmarket expansion
(at least 80% of that expansion's singles are CardTrader's pre-release products), sold as
English, with names (and the number, for Fusion World) agreeing. No product may be claimed
twice, and an older adapter naming another product means no price. Quotes are current trend
only, `physical_valuation_eligible=false`, `match_basis` `CARDTRADER_PRERELEASE_STAMPED_CARDMARKET_ID`,
marked with the existing exact-printing basis. They are shown by the rules that already show
exact-printing quotes (`TCG_EXACT_PRINTING_PRICE_ENABLED`); no display rule changed. The bulk
hold pauses the rule and keeps stored prices as they are. CardTrader is asked for the 4 reviewed expansions
plus the list, at most weekly (stored copy, 30 days usable).

Off: no CardTrader call, no new quote, the refresh writes what it wrote before (tested).

### How the scope was reviewed (by eye)

Every link the first version of the rule made on 24 Dec (437 printings in ten candidate
releases) was set beside Bandai's own picture of the printing and CardTrader's picture of the
blueprint. Pictures were compared by art similarity, by the stamp area, and then looked at.
- FB03, FB05 (Release Event Pack [FB01 - FB05]): all 103 pairs show the same "Release Event"
  stamp on the same art. **Kept.**
- Masters Series 6, Series 7 `_PR`: all 150 front faces show the same "Series 6/7 Pre-Release"
  stamp (art similarity ≥ 0.94, stamp area ≥ 0.98, crops looked at). **Kept.**
- FB01: Bandai's FB01-031 has the block "PRERELEASE" stamp, the other FB01 cards the script
  "Pre Release" stamp, under one CardTrader blueprint per number. **Left out.**
- FB02: Bandai "Release Event" against CardTrader "PRERELEASE" (FB02-010 Cabba, FB02-025
  Bergamo). **Left out.**
- Masters Series 8: Bandai's `_PR` is an Ultra-Bout Series promo (BT8-015, BT8-074), a Judge
  promo (BT8-022), a Zenkai EX reprint (BT8-065) or another alternate art (BT8-104), not the
  pre-release stamp CardTrader lists. **Left out.**
- Draft Box 04: DB1-040 is a different card picture; DB1-023 stamp not provable. **Left out.**
- FB04, FB06 to FB11, SB01/SB02, Series 9, Draft Box 05: no Cardmarket ID at CardTrader, or no
  link. Not listed.

### Replay on 24 Dec (production rows read only, live exports, nothing written)

| | Stamped rows considered | Linked (newly priced) | Not linked, reason |
|---|---|---|---|
| Fusion World English | 428 | 103 | other releases of the set 261; no Cardmarket ID 59; no CardTrader printing 5 |
| Masters English | 182 | 158 (150 cards + 8 Leader back faces) | another stamp of the same card (`_PR02`) 16; no CardTrader printing 5; name not unique in the Cardmarket expansion 3 |

All 261 were unpriced before, none of their products is held by another stored row, and every
one has a positive Cardmarket trend (Fusion World: foil trend only, quoted "Holofoil").

### 40 pairs checked by eye (20 Fusion World, 20 Masters, random from the final scope)

| # | Our printing (set) | Name | CardTrader blueprint (expansion, number, version) | Cardmarket product (expansion) | Trend € (normal / foil) | Pictures |
|---|---|---|---|---|---|---|
| 1 | `583902:FB03-006_p1` (Release Event Pack [FB01 - FB05]) | Kettol | fb03p, FB03-006, "Pre-Release Stamped" | 783343 "Kettol (FB03-006) [Fusion World]" (5860) | 0 / 0.43 | same art, same stamp |
| 2 | `583902:FB03-007_p1` (Release Event Pack [FB01 - FB05]) | Kefla | fb03p, FB03-007, "Pre-Release Stamped" | 783344 "Kefla (FB03-007) [Fusion World]" (5860) | 0 / 0.12 | same art, same stamp |
| 3 | `583902:FB03-026_p1` (Release Event Pack [FB01 - FB05]) | Sphere of Destruction | fb03p, FB03-026, "Pre-Release Stamped" | 783357 "Sphere of Destruction (FB03-026) [Fusion World]" (5860) | 0 / 1.44 | same art, same stamp |
| 4 | `583902:FB03-035_p1` (Release Event Pack [FB01 - FB05]) | Android 18 | fb03p, FB03-035, "Pre-Release Stamped" | 783365 "Android 18 (FB03-035) [Fusion World]" (5860) | 0 / 0.38 | same art, same stamp |
| 5 | `583902:FB03-046_p1` (Release Event Pack [FB01 - FB05]) | Bulma | fb03p, FB03-046, "Pre-Release Stamped" | 783371 "Bulma (FB03-046) [Fusion World]" (5860) | 0 / 0.11 | same art, same stamp |
| 6 | `583902:FB05-018_p3` (Release Event Pack [FB01 - FB05]) | Vegeta (Mini) : DA | fb05p, FB05-018, "Pre-Release Stamped" | 811053 "Vegeta (Mini) : DA (FB05-018) [Fusion World]" (6038) | 0.02 / 0 | same art, same stamp |
| 7 | `583902:FB05-022_p1` (Release Event Pack [FB01 - FB05]) | New Adventure | fb05p, FB05-022, "Pre-Release Stamped" | 811055 "New Adventure (FB05-022) [Fusion World]" (6038) | 0.66 / 0 | same art, same stamp |
| 8 | `583902:FB05-032_p1` (Release Event Pack [FB01 - FB05]) | Son Goten : Adolescence | fb05p, FB05-032, "Pre-Release Stamped" | 811019 "Son Goten : Adolescence (FB05-032) [Fusion World]" (6038) | 0.45 / 0 | same art, same stamp |
| 9 | `583902:FB05-042_p1` (Release Event Pack [FB01 - FB05]) | Majin Buu : Good | fb05p, FB05-042, "Pre-Release Stamped" | 811022 "Majin Buu : Good (FB05-042) [Fusion World]" (6038) | 0.02 / 0.35 | same art, same stamp |
| 10 | `583902:FB05-047_p1` (Release Event Pack [FB01 - FB05]) | Unrivaled Fusion Father | fb05p, FB05-047, "Pre-Release Stamped" | 811025 "Unrivaled Fusion Father (FB05-047) [Fusion World]" (6038) | 0.23 / 0 | same art, same stamp |
| 11 | `583902:FB05-050_p1` (Release Event Pack [FB01 - FB05]) | North Kai | fb05p, FB05-050, "Pre-Release Stamped" | 811026 "North Kai (FB05-050) [Fusion World]" (6038) | 0.51 / 0.48 | same art, same stamp |
| 12 | `583902:FB05-065_p1` (Release Event Pack [FB01 - FB05]) | Yamcha | fb05p, FB05-065, "Pre-Release Stamped" | 811031 "Yamcha (FB05-065) [Fusion World]" (6038) | 0.24 / 0 | same art, same stamp |
| 13 | `583902:FB05-066_p1` (Release Event Pack [FB01 - FB05]) | Yardratian | fb05p, FB05-066, "Pre-Release Stamped" | 811066 "Yardratian (FB05-066) [Fusion World]" (6038) | 0.25 / 0.89 | same art, same stamp |
| 14 | `583902:FB05-088_p1` (Release Event Pack [FB01 - FB05]) | Men-Men | fb05p, FB05-088, "Pre-Release Stamped" | 811038 "Men-Men (FB05-088) [Fusion World]" (6038) | 0.02 / 0 | same art, same stamp |
| 15 | `583902:FB05-091_p1` (Release Event Pack [FB01 - FB05]) | Hell Rakshasa | fb05p, FB05-091, "Pre-Release Stamped" | 811072 "Hell Rakshasa (FB05-091) [Fusion World]" (6038) | 1.07 / 0 | same art, same stamp |
| 16 | `583902:FB05-104_p1` (Release Event Pack [FB01 - FB05]) | Trunks : Youth | fb05p, FB05-104, "Pre-Release Stamped" | 811045 "Trunks : Youth (FB05-104) [Fusion World]" (6038) | 0.18 / 0.48 | same art, same stamp |
| 17 | `583902:FB05-110_p1` (Release Event Pack [FB01 - FB05]) | Bulma : GT | fb05p, FB05-110, "Pre-Release Stamped" | 811077 "Bulma : GT (FB05-110) [Fusion World]" (6038) | 1.02 / 0.98 | same art, same stamp |
| 18 | `583902:FB05-111_p1` (Release Event Pack [FB01 - FB05]) | Veku | fb05p, FB05-111, "Pre-Release Stamped" | 811048 "Veku (FB05-111) [Fusion World]" (6038) | 0.08 / 0.38 | same art, same stamp |
| 19 | `583902:FB05-112_p1` (Release Event Pack [FB01 - FB05]) | Vegeta | fb05p, FB05-112, "Pre-Release Stamped" | 811078 "Vegeta (FB05-112) [Fusion World]" (6038) | 0.51 / 0 | same art, same stamp |
| 20 | `583902:FB05-118_p1` (Release Event Pack [FB01 - FB05]) | Trash Talk | fb05p, FB05-118, "Pre-Release Stamped" | 811080 "Trash Talk (FB05-118) [Fusion World]" (6038) | 0.02 / 0.67 | same art, same stamp |
| 21 | `428006:BT6-024_PR.png` (Series 6 Booster -DESTROYER KINGS-) | New Model Scouter | bt6p, 024, "Pre-Release Stamped" | 370437 "New Model Scouter" (2539) | 0 / 11.81 | same art, same stamp |
| 22 | `428006:BT6-032_PR.png` (Series 6 Booster -DESTROYER KINGS-) | Son Gohan, Ability Attained | bt6p, 032, "Pre-Release Stamped" | 370442 "Son Gohan, Ability Attained" (2539) | 0 / 7.1 | same art, same stamp |
| 23 | `428006:BT6-038_PR.png` (Series 6 Booster -DESTROYER KINGS-) | Gokule, the Ultimate Option | bt6p, 038, "Pre-Release Stamped" | 370445 "Gokule, the Ultimate Option" (2539) | 0 / 10.69 | same art, same stamp |
| 24 | `428006:BT6-058_PR.png` (Series 6 Booster -DESTROYER KINGS-) | Godgrace Whis | bt6p, 058, "Pre-Release Stamped" | 370457 "Godgrace Whis" (2539) | 0 / 16.32 | same art, same stamp |
| 25 | `428006:BT6-087_PR.png` (Series 6 Booster -DESTROYER KINGS-) | Hercule, the Champion | bt6p, 087, "Pre-Release Stamped" | 370468 "Hercule, the Champion" (2539) | 0 / 32.38 | same art, same stamp |
| 26 | `428006:BT6-102_PR.png` (Series 6 Booster -DESTROYER KINGS-) | Merciless Farewell | bt6p, BT6-102, "Pre-Release Stamped" | 370477 "Merciless Farewell" (2539) | 0 / 2.56 | same art, same stamp |
| 27 | `428006:BT6-114_PR.png` (Series 6 Booster -DESTROYER KINGS-) | Bonds of Friendship Android 8 | bt6p, 114, "Pre-Release Stamped" | 370483 "Bonds of Friendship Android 8" (2539) | 0 / 2.51 | same art, same stamp |
| 28 | `428007:BT7-007_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Helping Hand Son Gohan | bt7p, 007, "Pre-Release Stamped" | 384027 "Helping Hand Son Gohan" (2547) | 0 / 8.26 | same art, same stamp |
| 29 | `428007:BT7-015_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Coco, Village Princess | bt7p, 015, "Pre-Release Stamped" | 384067 "Coco, Village Princess" (2547) | 0 / 23.56 | same art, same stamp |
| 30 | `428007:BT7-018_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Natade Village Monster | bt7p, BT7-018, "Pre-Release Stamped" | 384082 "Natade Village Monster" (2547) | 2 / 18.47 | same art, same stamp |
| 31 | `428007:BT7-026_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Goku Black & Zamasu | bt7p, BT7-026, "Pre-Release Stamped" | 384117 "Goku Black & Zamasu // Fused Zamasu, Supreme Strike" (2547) | 0.1 / 108.87 | same art, same stamp |
| 32 | `428007:BT7-029_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Undying Spirit Son Gohan | bt7p, BT7-029, "Pre-Release Stamped" | 384132 "Undying Spirit Son Gohan" (2547) | 19.99 / 8.08 | same art, same stamp |
| 33 | `428007:BT7-048_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | All Too Easy... | bt7p, BT7-048, "Pre-Release Stamped" | 384217 "All Too Easy..." (2547) | 0 / 45.48 | same art, same stamp |
| 34 | `428007:BT7-062_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Kamehameha Blast Yamcha | bt7p, BT7-062, "Pre-Release Stamped" | 384277 "Kamehameha Blast Yamcha" (2547) | 0 / 5.48 | same art, same stamp |
| 35 | `428007:BT7-066_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Urgent Aid Kami | bt7p, BT7-066, "Pre-Release Stamped" | 384297 "Urgent Aid Kami" (2547) | 0.02 / 17.52 | same art, same stamp |
| 36 | `428007:BT7-075_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Caulifla & Kale | bt7p, BT7-075, "Pre-Release Stamped" | 384342 "Caulifla & Kale // Kefla, Soul Overflowing" (2547) | 0 / 99.05 | same art, same stamp |
| 37 | `428007:BT7-088_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Botamo, Defender of Universe 6 | bt7p, BT7-088, "Pre-Release Stamped" | 384397 "Botamo, Defender of Universe 6" (2547) | 10 / 1.73 | same art, same stamp |
| 38 | `428007:BT7-091_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Namekian Partner Pirina | bt7p, BT7-091, "Pre-Release Stamped" | 384412 "Namekian Partner Pirina" (2547) | 3 / 5.45 | same art, same stamp |
| 39 | `428007:BT7-096_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Zero Mortals Plan | bt7p, BT7-096, "Pre-Release Stamped" | 384437 "Zero Mortals Plan" (2547) | 0 / 30.77 | same art, same stamp |
| 40 | `428007:BT7-099_PR.png` (Series 7 Booster -ASSAULT OF THE SAIYANS-) | Son Goku, Dimensional Defender | bt7p, BT7-099, "Pre-Release Stamped" | 384452 "Son Goku, Dimensional Defender" (2547) | 0 / 12.29 | same art, same stamp |

## 5. Release order and what stays open

1. Merge and deploy: nothing changes while the switch is off.
2. Set `TCG_PRERELEASE_PRINTING_GUIDES_ENABLED=true`. The next `REFERENCE_PRICES` run fetches the
   four reviewed CardTrader expansions, stores them, and reports `dragon_ball.prerelease_printings`
   (`linked`, `not_linked` reasons, `outcomes`, `priced`).
3. Check the receipt: expect about 103 Fusion World and 158 Masters printings priced.

Not done: no migration was needed. Production was not written; no Railway setting was changed.
The remaining gaps above need either a source that names each printing (One Piece parallels,
Japanese Pokémon, Japanese One Piece and Fusion World, Naruto, sports), CardTrader adding
Cardmarket IDs (later pre-release expansions), or an owner decision (PokeWallet feed).
