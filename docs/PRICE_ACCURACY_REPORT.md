# Price accuracy report

A repeatable, read-only measurement of the stored reference prices, so every later pricing change is measured the same way. It changes no price, Market Value, Store Price, rule or setting, and it writes nothing to the database.

Added 2 Dec 2026. The repository had no `price-check` skill or tool to extend, so this is a new command beside the daily coverage receipt, built on that receipt's own counting code.

## Run it

```bash
PYTHONPATH=backend python backend/scripts/price_accuracy_report.py --out-dir /path/outside/the/repository
```

It writes two files into the folder given by `--out-dir` (or the `PRICE_ACCURACY_OUT_DIR` setting). There is no default: choose a folder outside this repository, such as a private documents folder.

- `PRICE_ACCURACY_<yyyymmdd>.md`: the report, with the worst examples and the hand-check sample.
- `PRICE_ACCURACY_<yyyymmdd>.json`: the headline numbers only, no card.

**Do not commit a report built from the live database.** The repository is public. Before it reads anything, the command refuses a folder inside a git work tree unless git ignores the report files there (and stops if git cannot answer). As a second line of defence `.gitignore` excludes `PRICE_ACCURACY_2*` in any folder and `price-accuracy-reports/`; the report also says so at its top. The committed format example, [PRICE_ACCURACY_EXAMPLE.md](PRICE_ACCURACY_EXAMPLE.md) and [PRICE_ACCURACY_EXAMPLE.json](PRICE_ACCURACY_EXAMPLE.json), is built from made-up fixture cards.

### What it needs

| Setting | Needed | Meaning |
|---|---|---|
| `TCG_DATABASE_URL` | yes | PostgreSQL connection string, the same variable the app and the other scripts use. |
| `PRICE_ACCURACY_ACTOR_USER_ID` | only for a row-security role | A platform admin's user id. The price tables are behind row security: a connection as `postgres` reads them directly; a connection as `tcg_api` (or a member of it) needs this so the policies let it read. It is set for the length of each read-only transaction and stores nothing. |

Python 3.12 or later with `requirements.txt` installed. No other secret, no provider, no network call apart from the database.

Options: `--out-dir DIR` (required unless `PRICE_ACCURACY_OUT_DIR` is set), `--seed N` (hand-check sample seed, default 20261202), `--batch-size N` (rows per read, default 2,000 cards and 5,000 storage guides, at most 5,000).

If the role cannot see the cards or the price tables, the command stops with `NothingVisible` and writes no file. It never reports hidden prices as "no prices".

## How it stays safe on the small production database

- Every statement runs in its own short `READ ONLY` transaction. The command first asks PostgreSQL whether the transaction is read-only and stops if it is not. The session is also opened with `default_transaction_read_only=on`.
- Every transaction sets a 20-second statement timeout.
- Three statements only, all `SELECT`, all bounded by `LIMIT`: reference cards with their stored prices in primary-key batches, storage-file guides in primary-key batches, and the newest coverage receipt. No temporary table, no whole-table sort, no write. A 50 ms pause separates batches.
- The daily coverage query (about 19 s, close to its 45 s limit) is **not** run again. Coverage is read from the newest stored `CATALOGUE_COVERAGE` receipt and recounted by `coverage_summary`, so the tiers are exactly `coverage_by_line`. The report shows the receipt's time. With no receipt visible, coverage is "not measured", never zero.
- About 70,000 cards make about 35 short reads; 160,000 storage guides about 33. Not yet timed against production: the first live run should be watched.

## What each section counts

Everything is counted per game (`system_code`) and language. Magic, Yu-Gi-Oh! and Lorcana cards live in catalogue files, not SQL; their Cardmarket guides are read from `tcg.r2_first_cardmarket_guides`, cover all languages and are named by Cardmarket product id.

1. **Coverage.** Cards, priced (exact + guide), priced at £1 or more, and the three tiers exact / guide / none of [PRICING_RULES.md](PRICING_RULES.md) "Coverage tiers", from the coverage receipt.
2. **Freshness.** Oldest and newest check, and expired prices under the app's rules: a guide is current for 7 days and until it expires (rule 4); a UK asking average for 3 days. "Identity changed" counts stored prices saved for a name, set, number or rarity the card no longer has; the app does not show them and nor does this report. Note: the coverage receipt counts a Pokémon quote as exact for 14 days, so a card can be "exact" in section 1 and "expired" in section 2.
3. **Shared Cardmarket products.** A Cardmarket product id whose price is stored on more than one card, in three kinds, each listed apart with what the cards differ by:
   - **Different printings** (the problem, the only kind in the headline and in "cards affected"): two cards take the very same price field and are not one printing in two languages. A parallel, promo, 1st Edition or alt art priced as its base card, or two rows of one language that nothing tells apart.
   - **Languages only** (expected): the same figure on one printing (same number, finish and rarity) in several languages. The Cardmarket guide covers all languages by owner decision, so one figure fits every language row. A translated name or set name does not make it another printing.
   - **Finish fields** (expected): each card reads its own field of the product (Magic non-foil `trend` and foil `trend-foil`). That is how Cardmarket prices finishes.
4. **Set mismatch.** Cards whose number starts with one set code (`OP02-013`) while their set prints another (`[OP-01]`, or a set id such as `BT1`). Reprints are genuine, so this is a list to check. Cards whose number or set prints no code are "not checkable" (all Pokémon), never "no mismatch".
5. **eBay against Cardmarket.** Cards with a current UK asking average and a current Cardmarket guide: share within ±25% and ±50%, the 20 largest disagreements, and how many the app's own check holds (more than double and more than £3 apart). The asking average is current under the app's full rule (three or more sellers, identity, matching evidence, number-group count, 3 days). Only English cards are like for like: a non-English card's eBay average is set against Cardmarket's all-language guide, so its line and rows are marked "no: all-language guide", counted apart in the headline, and left out of the headline ±25% and ±50% shares.
6. **Highest prices to check.** The 20 highest current values per game. A card's current value is the asking average unless the app's check holds it, otherwise a current guide. The internal model and US prices are never a value.

## Hand-check sample

The report ends with up to 20 cards per game, 5 from each value band (under £3, £3 to under £20, £20 to under £100, £100 or more). A band with too few cards gives its places to the others. The cards are chosen by a hash of the seed and each card's key: the same seed picks the same cards whatever the read order, and a new card never reshuffles the rest, so a later report can be checked against the same cards while they still have a value.

Each row shows the stored value, its source and date. Fill in "Real Cardmarket price" and "Real eBay UK price" in pounds for the exact version in Near Mint (leave a cell empty, or write "none", when there is no such price). Then:

```bash
PYTHONPATH=backend python backend/scripts/price_accuracy_report.py --score /path/outside/the/repository/PRICE_ACCURACY_<yyyymmdd>.md
```

This needs no database. It prints the share of checked rows whose stored value is within ±25% of the real price, overall, per game and per band. A row is judged against the real eBay UK price when that was filled in, otherwise against Cardmarket (the owner's order of evidence); both comparisons are also reported separately. Rows left empty are "not checked" and never count as right.

## Known limits

- The set-code check reads codes from square brackets in the set name and from code-shaped set ids. A line whose sets store their code elsewhere shows as "not checkable"; the count makes that visible.
- Storage-file cards have no name in SQL, so their rows show the Cardmarket product id and the start of the reference key.
- Coverage is as old as the newest daily receipt.
- Slabs and sealed products are not in this report: it measures raw-card reference prices.

## Where it lives

- `backend/app/price_accuracy.py`: the checks, the sample and its scoring (pure, no database).
- `backend/app/price_accuracy_markdown.py`: the Markdown, and reading a filled-in sample back.
- `backend/app/price_accuracy_reader.py`: the three read-only statements.
- `backend/scripts/price_accuracy_report.py`: the command.
- Tests: `tests/test_price_accuracy.py` (every check on fixture rows), `tests/price_accuracy_postgres.py` (real PostgreSQL through the real migrations and the real command; workflow `price-accuracy.yml`), fixture `tests/price_accuracy_fixture.py`.

To rebuild the format example after a deliberate change to the report: `PYTHONPATH=backend:tests python tests/price_accuracy_fixture.py --write-example`. A test fails while the committed example differs from what the fixture produces.
