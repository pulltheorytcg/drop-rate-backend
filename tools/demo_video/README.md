# Demo video rig (made-up data, nothing live)

Runs the real app pages from `backend/app/static` in a phone-sized browser and answers every
`/api/...` request from made-up data, so app footage can be recorded without a database, a
provider or a real account. It never calls Supabase, Shopify, eBay, Stripe or Railway.

- `server.py` serves the pages (new light look switched on) and `/assets`. Port 8765.
- `rig.mjs` opens the page with a made-up signed-in seller and answers `/api`:
  first from `handlers/*.mjs` (each exports `create()` returning `[async (request, url) => answer | undefined]`,
  with its own in-memory state; files load in name order and the first answer wins),
  then from `fixtures/<METHOD> <path with / as __>.json`, else 404.
- `cast.json` is the one made-up cast every screen must agree with.
- `pictures/` (not committed) holds the card pictures; `probe.mjs` screenshots a page and lists calls.
- `flows/*.mjs` export `async run(page, shot)` walkthroughs.

Run: `python tools/demo_video/server.py &` then
`NODE_PATH=$(npm root -g) node tools/demo_video/probe.mjs /owner out/x.png 4000`
