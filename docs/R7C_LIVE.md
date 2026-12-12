# R7c live: the free scanner's own recipe in the app

R7c is the recipe that passed the pre-registered test scoring 2 on 12 Dec 2026. Its registration (v2):

- point (k 200, floor 0.3, margin 0.05);
- rules 1, 2, 4 and 6;
- list `vector_k200_u_t`;
- today's free reader answers first.

Before this work, R7c lived only in the scan bench (`tools/picture_benchmark_readonly`). It reaches the live app in separate parts. Each part has its own switch, off by default.

| Part | What | Switch |
|---|---|---|
| 1 | Reader indexes that survive a restart | `TCG_R7C_READER_INDEXES` |
| 2 | The recipe in the backend, shared with the bench (`backend/app/r7c.py`) | none (pure code, nothing calls it live) |
| 3 | Silent shadow after the answer is sent | `TCG_R7C_SHADOW` |
| 4 | Founders' health card for the shadow | none (read only) |

Parts 5 (late read) and 6 (rendered and camera checks) come after the shadow has run for a while.

## Part 1: reader indexes that survive a restart

The recipe's first stage is the reader's nearest library pictures over one game's whole gallery (`tools/ocr_reader/nearest.py`). The reader held those indexes in memory only, and only the bench built them, so a restart lost them.

- **Reader** (`nearest.py`, `ocr_reader_service.py`):
  - `POST /v1/features/indexes` takes `{"indexes": [{"name", "urls"}], "persist": true}`. The games are queued and built one after another in one background thread.
  - A game already READY for exactly the same pictures (same sorted list) is kept, not rebuilt.
  - The request is accepted or refused whole. A bad name or list, too many indexes or rows, or a build already running refuses it and changes nothing.
  - With `persist`, each game's list is saved under `OCR_FEATURE_DIR/nearest-indexes/<GAME>.urls.json` (written to a temporary file, then renamed) before its build starts. When the reader starts, it rebuilds every saved game in the background.
  - Nothing is saved unless a caller asks, so a reader nobody asked starts exactly as before. The bench's single-game `POST /v1/features/index` never saves.
  - Each index's status also gives:
    - `digest` (of its picture list);
    - `paused_s` (time it stood aside for live reads);
    - `persisted`;
    - `restored`.
- **Backend** (`backend/app/reader_indexes.py`, founder only):
  - `GET /api/v1/founder/recognition/reader-indexes` (read only) gives each game's library picture count beside the reader's state:
    - READY;
    - STALE (READY for a different count);
    - QUEUED;
    - BUILDING;
    - FAILED;
    - MISSING.

    It also gives `all_ready`.
  - `POST …/reader-indexes` (needs `TCG_R7C_READER_INDEXES`) reads every game's list with the bench's own SQL (`GALLERY_URLS_SQL`, games from `VOTE_GAMES_SQL`) in a read-only snapshot. It closes the transaction, then sends the lists to the reader with `persist`.

**Risks**

- **Memory:** six games and about 68,300 pictures today (Pokémon 33,752). The final matrices are about 50 MB at float16. A build briefly holds its vectors twice, about 26 MB more for Pokémon. The reader's limits (6 indexes, 160,000 rows) refuse a request that would pass them.
- **Per search:** each search turns its game's matrix to float32 for the product, about 52 MB for Pokémon. This is unchanged from the bench, and is kept so that similarities match the bench exactly.
- **Builds stand aside while live reads run:** under steady scanning a build can stall. `paused_s` shows it. Searches on a game are refused (`INDEX_NOT_READY`) until its build is READY.
- **Rebuilds:** rebuilding a game with a changed list replaces its READY index at once, so that game has no search until the rebuild ends.
- **Saved lists can go stale:** they are the library as it was when sent. Send them again after library changes; the GET shows STALE.

**Tests:** `tests/test_reader_indexes_persist.py`.

**To switch on (the lead):**
1. Set `TCG_R7C_READER_INDEXES=true` on the API.
2. `POST` the route once.
3. Watch the GET until `all_ready`.
4. Restart the reader once and check that it reports `restored: true` and READY again.
