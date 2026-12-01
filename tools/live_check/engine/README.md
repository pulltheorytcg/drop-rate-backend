# Live Check engine: the plain-logic parts

Plan 21 WP-B, plan 21b section 7. These modules hold the rules only: no model, no picture files, no
database, no network, standard library only. The picture-signature model, the reference library and
the card finder come later (they need packages and downloads the owner has not approved yet).

| File | Rule it holds |
|---|---|
| `decide.py` | 21b 7.2: EXACT / ARTWORK / UNSURE / NO_CARD / NOT_IN_CATALOGUE / WAIT, the two-looks rule, T_accept / T_gap / T_reject / T_sure (no defaults: they must come from the WP-A tuning split) |
| `textmatch.py` | 21b 7.4: card numbers (Pokémon `014/162`, `GG47/GG70`, promos; One Piece `OP05-119`, `P-112`) and names read by the device |
| `slab_label.py` | 21b 7.5: reading a slab label; an unknown grader such as "PG Grading" is "Graded – grade read, no graded price" |
| `lot_tracker.py` | 21b 7.3: background memory, new / steady / changed, warm-up, resting, 90 s clear |
| `verdict.py` + `verdict_cases.json` | 21b 10.4: max bid and under / over / about right; the JSON cases are shared with the web, iPhone and Android code |

It lives outside `backend/` and `tests/`, so it never redeploys the API. Run the tests from the repo root:

```powershell
& "C:\Users\daiya\Documents\Drop Rate\drop-rate-backend\.venv\Scripts\python.exe" -m pytest tools/live_check/engine/tests -q -p no:cacheprovider
```

## The reference library (`tools/live_check/index/`)

`build_index.py` reads each launch-game card picture once from Drop Rate's own Supabase Storage (private bucket
`drop-rate-private`, `drop-rate/private-media/` only, through a dedicated read-only login, at most 8 at a time),
checks it against its recorded SHA-256, and writes a versioned library (signatures, card list, thumbnails, manifest)
to Google Drive. Cloudflare is not used (removed from the stack on 1 Dec 2026). `export_card_list.sql` and
`make_card_list.py` make its card list from a read-only export. Tests use the standard library:

```powershell
& "C:\Users\daiya\Documents\Drop Rate\live-check-venv\Scripts\python.exe" -m unittest discover -s tools\live_check\index -p "test_*.py"
```
