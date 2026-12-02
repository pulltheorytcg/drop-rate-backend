# Price accuracy report, 2026-12-02

**Format example built from made-up fixture cards. No figure here is a real price.**

Read-only measurement of the stored reference prices. It changes no price, Market Value, Store Price or rule. How each figure is counted: `docs/PRICE_ACCURACY_REPORT.md`.

Generated 2026-12-02T09:00:00+00:00 · hand-check seed 20261202 · 24 reference cards and 6 storage-file guides read.

## Headline

| Measure | Value |
|---|---|
| Cards with a price / all cards (coverage receipt) | 23 / 32 |
| Cards priced at £1 or more | 18 |
| Current UK eBay asking averages | 6 |
| Expired stored prices | 3 |
| Prices saved for an identity the card no longer has | 2 |
| Cardmarket products priced onto different printings | 4 |
| Cards on a wrongly shared Cardmarket product | 8 |
| Cards whose number prefix is not their set code | 2 (1 priced) |
| Cards with both an eBay average and a Cardmarket guide | 5 |
| of which a non-English card against an all-language guide (not in the shares) | 0 |
| eBay within ±25% of Cardmarket (English cards) | 60.0% |
| eBay within ±50% of Cardmarket (English cards) | 80.0% |

## 1. Coverage

From the daily coverage receipt of 2026-12-02T03:00:00+00:00, counted by `coverage_by_line`. Exact: a dated price for the exact printing and language, or the UK asking-based value. Guide: a Cardmarket guide covering all languages. A card is in one tier.

| Game | Language | Cards | Priced | Priced £1 or more | Exact | Guide | None | Counted |
|---|---|---|---|---|---|---|---|---|
| DRAGON_BALL_SUPER_MASTERS | English | 4 | 2 | 0 | 0 | 2 | 2 | measured |
| ONE_PIECE_CARD_GAME | English | 7 | 6 | 6 | 0 | 6 | 1 | measured |
| ONE_PIECE_CARD_GAME | Japanese | 2 | 2 | 2 | 0 | 2 | 0 | measured |
| POKEMON_TCG | English | 9 | 7 | 5 | 7 | 0 | 2 | measured |
| POKEMON_TCG | Japanese | 1 | 1 | 1 | 1 | 0 | 0 | measured |
| MAGIC_THE_GATHERING | English | 6 | 4 | 4 | 0 | 4 | 2 | measured |
| YUGIOH | English | 3 | 1 | 0 | 0 | 1 | 2 | measured |
| DISNEY_LORCANA | — | 0 | not measured | 0 | 0 | 0 | 0 | not published |

## 2. Freshness

A Cardmarket guide is current for 7 days and until it expires; a UK asking average for 3 days. "Identity changed" counts stored prices saved for a name, set or number the card no longer has; the app does not show them.

| Game | Language | Oldest check | Newest check | Guides | Guides expired | Asking rows | Asking current | Asking expired | Expired in all | Identity changed |
|---|---|---|---|---|---|---|---|---|---|---|
| DRAGON_BALL_SUPER_MASTERS | English | 2026-12-01 | 2026-12-01 | 2 | 0 | 0 | 0 | 0 | 0 | 1 |
| MAGIC_THE_GATHERING | All languages | 2026-11-23 | 2026-12-01 | 5 | 1 | 0 | 0 | 0 | 1 | 0 |
| ONE_PIECE_CARD_GAME | English | 2026-12-01 | 2026-12-02 | 6 | 0 | 2 | 2 | 0 | 0 | 1 |
| ONE_PIECE_CARD_GAME | Japanese | 2026-12-01 | 2026-12-01 | 2 | 0 | 0 | 0 | 0 | 0 | 0 |
| POKEMON_TCG | English | 2026-11-22 | 2026-12-02 | 6 | 1 | 5 | 4 | 1 | 2 | 0 |
| POKEMON_TCG | Japanese | 2026-12-01 | 2026-12-01 | 1 | 0 | 0 | 0 | 0 | 0 | 0 |
| YUGIOH | All languages | 2026-12-01 | 2026-12-01 | 1 | 0 | 0 | 0 | 0 | 0 | 0 |

## 3. Shared Cardmarket products

One Cardmarket product id whose price is stored on more than one card, in three kinds. **Different printings** (the problem): two cards take the very same price figure but are not one printing in two languages, such as a parallel, promo, 1st Edition or alt art on the base card's product, or two rows that tell nothing apart. **Languages only** (expected): one printing in several languages on one figure; Cardmarket's guide covers all languages. **Finish fields** (expected): each card reads its own field of the product (normal and foil). Only different printings are counted as cards affected.

| Game | Shared products | Different printings | of which current on 2+ cards | Languages only | Finish fields | Cards affected | Cards affected by language |
|---|---|---|---|---|---|---|---|
| DRAGON_BALL_SUPER_MASTERS | 1 | 1 | 1 | 0 | 0 | 2 | English 2 |
| MAGIC_THE_GATHERING | 2 | 1 | 1 | 0 | 1 | 2 | All languages 2 |
| ONE_PIECE_CARD_GAME | 2 | 1 | 1 | 1 | 0 | 2 | English 2 |
| POKEMON_TCG | 1 | 1 | 1 | 0 | 0 | 2 | English 2 |

### Different printings on one product (to fix)

| Game | Cardmarket product | Cards | Cards differ by | Cards |
|---|---|---|---|---|
| POKEMON_TCG | 273699 | 2 | rarity | English · Charizard · 4/102 · Holo · Rare Holo · trend-holo · £250.00; English · Charizard · 4/102 · Holo · Rare Holo 1st Edition · trend-holo · £250.00 |
| MAGIC_THE_GATHERING | 500003 | 2 | nothing stored | All languages · Cardmarket product 500003 · Non-foil · trend · £30.00; All languages · Cardmarket product 500003 · Non-foil · trend · £30.00 |
| ONE_PIECE_CARD_GAME | 660001 | 2 | card_number, finish | English · Roronoa Zoro · OP01-001 · Normal · L · trend · £3.00; English · Roronoa Zoro · OP01-001_p1 · Parallel · L · trend · £3.00 |
| DRAGON_BALL_SUPER_MASTERS | 880001 | 2 | finish, name, rarity, set_name | English · Son Goku · BT1-001 · Normal · SR · trend · £0.50; English · Son Goku (Judge Promo) · BT1-001 · Foil · PR · trend · £0.50 |

### One printing in several languages (expected)

| Game | Cardmarket product | Cards | Cards differ by | Cards |
|---|---|---|---|---|
| ONE_PIECE_CARD_GAME | 660120 | 2 | language | English · Shanks · OP01-120 · Normal · SEC · trend · £6,500.00; Japanese · Shanks · OP01-120 · Normal · SEC · trend · £6,500.00 |

### Normal and foil fields of one product (expected)

| Game | Cardmarket product | Cards | Cards differ by | Cards |
|---|---|---|---|---|
| MAGIC_THE_GATHERING | 500001 | 2 | finish | All languages · Cardmarket product 500001 · Foil · trend-foil · £9.00; All languages · Cardmarket product 500001 · Non-foil · trend · £2.00 |

## 4. Set mismatch

Cards whose collector number starts with one set code (OP02-013) while their set prints another ([OP-01]). Reprints in a later set are genuine, so this is a list to check, not a list of errors. "Not checkable": the number or the set prints no code.

| Game | Language | Checked | Mismatched | of which priced | Not checkable |
|---|---|---|---|---|---|
| DRAGON_BALL_SUPER_MASTERS | English | 3 | 1 | 0 | 1 |
| ONE_PIECE_CARD_GAME | English | 7 | 1 | 1 | 0 |
| ONE_PIECE_CARD_GAME | Japanese | 2 | 0 | 0 | 0 |
| POKEMON_TCG | English | 0 | 0 | 0 | 9 |
| POKEMON_TCG | Japanese | 0 | 0 | 0 | 1 |

### Largest groups

| Game | Language | Set | Set codes | Number prefix | Cards | Priced | Highest value | Example |
|---|---|---|---|---|---|---|---|---|
| ONE_PIECE_CARD_GAME | English | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP1 | OP2 | 1 | 1 | £15.00 | Portgas.D.Ace OP02-013 |
| DRAGON_BALL_SUPER_MASTERS | English | Series 1 Booster -Galactic Battle- | BT1 | BT2 | 1 | 0 | none | Vegeta BT2-005 |

## 5. eBay against Cardmarket

Cards with a current UK asking average and a current Cardmarket guide. The asking average includes postage and Cardmarket does not. "Held": the app's own check (more than double and more than £3 apart) keeps the Cardmarket guide as the shown value. "Like for like": no for a non-English card, whose language-specific eBay average is set against Cardmarket's all-language guide; those lines are shown but left out of the headline shares.

| Game | Language | Like for like | Both | Within ±25% | Within ±50% | Held by the app |
|---|---|---|---|---|---|---|
| ONE_PIECE_CARD_GAME | English | yes | 2 | 1 (50.0%) | 2 (100.0%) | 0 |
| POKEMON_TCG | English | yes | 3 | 2 (66.7%) | 2 (66.7%) | 1 |

### Largest disagreements

| Game | Language | Like for like | Card | Set | Number | Finish / rarity | eBay average | Sellers | Cardmarket | Difference | Held |
|---|---|---|---|---|---|---|---|---|---|---|---|
| POKEMON_TCG | English | yes | Pikachu | Base Set | 58/102 | Normal / Common | £8.00 | 3 | £1.50 | +433.3% | yes |
| ONE_PIECE_CARD_GAME | English | yes | Trafalgar Law | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-047 | Normal / SR | £14.00 | 4 | £10.00 | +40.0% | no |
| POKEMON_TCG | English | yes | Charizard | Base Set | 4/102 | Holo / Rare Holo | £300.00 | 4 | £250.00 | +20.0% | no |
| POKEMON_TCG | English | yes | Venusaur | Base Set | 15/102 | Holo / Rare Holo | £120.00 | 5 | £100.00 | +20.0% | no |
| ONE_PIECE_CARD_GAME | English | yes | Monkey.D.Luffy | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-024 | Normal / SR | £22.00 | 4 | £20.00 | +10.0% | no |

## 6. Highest prices to check

The highest current values in each game. Magic, Yu-Gi-Oh! and Lorcana cards are stored in catalogue files, so they are named by their Cardmarket product id.

### DRAGON_BALL_SUPER_MASTERS

| Language | Card | Set | Number | Finish / rarity | Value | Source | Date | Cardmarket product |
|---|---|---|---|---|---|---|---|---|
| English | Son Goku | Series 1 Booster -Galactic Battle- | BT1-001 | Normal / SR | £0.50 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 880001 |
| English | Son Goku (Judge Promo) | Promotion Cards | BT1-001 | Foil / PR | £0.50 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 880001 |

### MAGIC_THE_GATHERING

| Language | Card | Set | Number | Finish / rarity | Value | Source | Date | Cardmarket product |
|---|---|---|---|---|---|---|---|---|
| All languages | Cardmarket product 500003 |  |  | Non-foil | £30.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 500003 |
| All languages | Cardmarket product 500003 |  |  | Non-foil | £30.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 500003 |
| All languages | Cardmarket product 500001 |  |  | Foil | £9.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 500001 |
| All languages | Cardmarket product 500001 |  |  | Non-foil | £2.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 500001 |

### ONE_PIECE_CARD_GAME

| Language | Card | Set | Number | Finish / rarity | Value | Source | Date | Cardmarket product |
|---|---|---|---|---|---|---|---|---|
| English | Shanks | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-120 | Normal / SEC | £6,500.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 660120 |
| Japanese | Shanks | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-120 | Normal / SEC | £6,500.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 660120 |
| English | Monkey.D.Luffy | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-024 | Normal / SR | £22.00 | UK eBay asking (4 sellers) | 2026-12-02 | 660024 |
| English | Portgas.D.Ace | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP02-013 | Normal / SR | £15.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 661013 |
| English | Trafalgar Law | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-047 | Normal / SR | £14.00 | UK eBay asking (4 sellers) | 2026-12-02 | 660047 |
| English | Roronoa Zoro | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-001 | Normal / L | £3.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 660001 |
| English | Roronoa Zoro | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-001_p1 | Parallel / L | £3.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 660001 |
| Japanese | Roronoa Zoro | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-001 | Normal / L | £2.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 670001 |

### POKEMON_TCG

| Language | Card | Set | Number | Finish / rarity | Value | Source | Date | Cardmarket product |
|---|---|---|---|---|---|---|---|---|
| English | Charizard | Base Set | 4/102 | Holo / Rare Holo | £300.00 | UK eBay asking (4 sellers) | 2026-12-02 | 273699 |
| English | Charizard | Base Set | 4/102 | Holo / Rare Holo 1st Edition | £250.00 | TCGDEX_CARDMARKET | 2026-12-01 | 273699 |
| English | Venusaur | Base Set | 15/102 | Holo / Rare Holo | £120.00 | UK eBay asking (5 sellers) | 2026-12-02 | 273710 |
| English | Zapdos | Base Set | 16/102 | Holo / Rare Holo | £45.00 | UK eBay asking (4 sellers) | 2026-12-02 |  |
| Japanese | Lizardon ex | Pokemon Card 151 | 006/165 | Holo / Double Rare | £12.00 | TCGDEX_CARDMARKET | 2026-12-01 | 733006 |
| English | Pikachu | Base Set | 58/102 | Normal / Common | £1.50 | TCGDEX_CARDMARKET | 2026-12-01 | 273753 |
| English | Rattata | Base Set | 61/102 | Normal / Common | £0.40 | TCGDEX_CARDMARKET | 2026-12-01 | 273756 |

### YUGIOH

| Language | Card | Set | Number | Finish / rarity | Value | Source | Date | Cardmarket product |
|---|---|---|---|---|---|---|---|---|
| All languages | Cardmarket product 700001 |  |  | Non-foil | £0.20 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 700001 |

## Hand-check sample

Up to 20 cards per game across four value bands, chosen by seed 20261202 (the same seed picks the same cards). Fill in the last three columns: the real Near Mint price of the exact version in pounds, or leave a cell empty when there is none. Then score it with `--score` (see `docs/PRICE_ACCURACY_REPORT.md`).

| Game | Language | Band | Card | Set | Number | Finish / rarity | Reference | Stored value | Source | Date | Cardmarket product | Real Cardmarket price | Real eBay UK price | Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| DRAGON_BALL_SUPER_MASTERS | English | Under £3 | Son Goku (Judge Promo) | Promotion Cards | BT1-001 | Foil / PR | BT1-001-PR | £0.50 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 880001 |  |  |  |
| DRAGON_BALL_SUPER_MASTERS | English | Under £3 | Son Goku | Series 1 Booster -Galactic Battle- | BT1-001 | Normal / SR | BT1-001 | £0.50 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 880001 |  |  |  |
| MAGIC_THE_GATHERING | All languages | Under £3 | Cardmarket product 500001 |  |  | Non-foil | x:78ea5dfda097 | £2.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 500001 |  |  |  |
| MAGIC_THE_GATHERING | All languages | £3 to £20 | Cardmarket product 500001 |  |  | Foil | x:2aed1a8c25e5 | £9.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 500001 |  |  |  |
| MAGIC_THE_GATHERING | All languages | £20 to £100 | Cardmarket product 500003 |  |  | Non-foil | x:7cdfec29dbca | £30.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 500003 |  |  |  |
| MAGIC_THE_GATHERING | All languages | £20 to £100 | Cardmarket product 500003 |  |  | Non-foil | x:d5d2a03547b6 | £30.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 500003 |  |  |  |
| ONE_PIECE_CARD_GAME | Japanese | Under £3 | Roronoa Zoro | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-001 | Normal / L | OP01-001 | £2.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 670001 |  |  |  |
| ONE_PIECE_CARD_GAME | English | £3 to £20 | Roronoa Zoro | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-001 | Normal / L | OP01-001 | £3.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 660001 |  |  |  |
| ONE_PIECE_CARD_GAME | English | £3 to £20 | Portgas.D.Ace | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP02-013 | Normal / SR | OP02-013 | £15.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 661013 |  |  |  |
| ONE_PIECE_CARD_GAME | English | £3 to £20 | Roronoa Zoro | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-001_p1 | Parallel / L | OP01-001_p1 | £3.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 660001 |  |  |  |
| ONE_PIECE_CARD_GAME | English | £3 to £20 | Trafalgar Law | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-047 | Normal / SR | OP01-047 | £14.00 | UK eBay asking (4 sellers) | 2026-12-02 | 660047 |  |  |  |
| ONE_PIECE_CARD_GAME | English | £20 to £100 | Monkey.D.Luffy | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-024 | Normal / SR | OP01-024 | £22.00 | UK eBay asking (4 sellers) | 2026-12-02 | 660024 |  |  |  |
| ONE_PIECE_CARD_GAME | Japanese | Over £100 | Shanks | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-120 | Normal / SEC | OP01-120 | £6,500.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 660120 |  |  |  |
| ONE_PIECE_CARD_GAME | English | Over £100 | Shanks | BOOSTER PACK -ROMANCE DAWN- [OP-01] | OP01-120 | Normal / SEC | OP01-120 | £6,500.00 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 660120 |  |  |  |
| POKEMON_TCG | English | Under £3 | Pikachu | Base Set | 58/102 | Normal / Common | base1-58 | £1.50 | TCGDEX_CARDMARKET | 2026-12-01 | 273753 |  |  |  |
| POKEMON_TCG | English | Under £3 | Rattata | Base Set | 61/102 | Normal / Common | base1-61 | £0.40 | TCGDEX_CARDMARKET | 2026-12-01 | 273756 |  |  |  |
| POKEMON_TCG | Japanese | £3 to £20 | Lizardon ex | Pokemon Card 151 | 006/165 | Holo / Double Rare | sv2a-006 | £12.00 | TCGDEX_CARDMARKET | 2026-12-01 | 733006 |  |  |  |
| POKEMON_TCG | English | £20 to £100 | Zapdos | Base Set | 16/102 | Holo / Rare Holo | base1-16 | £45.00 | UK eBay asking (4 sellers) | 2026-12-02 |  |  |  |  |
| POKEMON_TCG | English | Over £100 | Venusaur | Base Set | 15/102 | Holo / Rare Holo | base1-15 | £120.00 | UK eBay asking (5 sellers) | 2026-12-02 | 273710 |  |  |  |
| POKEMON_TCG | English | Over £100 | Charizard | Base Set | 4/102 | Holo / Rare Holo 1st Edition | base1-4-1st | £250.00 | TCGDEX_CARDMARKET | 2026-12-01 | 273699 |  |  |  |
| POKEMON_TCG | English | Over £100 | Charizard | Base Set | 4/102 | Holo / Rare Holo | base1-4 | £300.00 | UK eBay asking (4 sellers) | 2026-12-02 | 273699 |  |  |  |
| YUGIOH | All languages | Under £3 | Cardmarket product 700001 |  |  | Non-foil | x:1605175e8043 | £0.20 | CARDMARKET_BULK_SINGLES | 2026-12-01 | 700001 |  |  |  |
