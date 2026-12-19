# Drop Rate live-stream overlays (draft design)

Status: **design draft, waiting for the owner's approval.** The OBS setup guide comes after the design is approved.

Branded overlays for Drop Rate live selling on Whatnot (and later TikTok Live and eBay Live). They are
plain HTML pages sized for a vertical 1080 x 1920 picture, which OBS shows as Browser Sources.
Nothing here touches the Drop Rate backend, database or Shopify.

| File | What it is |
|---|---|
| `live-overlay.html` | Main overlay: face cam in the top third, brand bar with the logo centred (LIVE left, "On the block" right), scrolling website banner, card-name plate, card cam in the bottom two thirds; colour-chasing border and animated throughout. `?guides=1` shows roughly where Whatnot's own buttons and chat sit. |
| `alert.html` | Pop-up that plays once: `?type=hit`, `grail`, `winner` (`&who=`), `sold`, `follow`; optional `&card=`. |
| `screen.html` | Full-screen cards: `?mode=starting&mins=5`, `?mode=brb`, `?mode=ending`. |
| `brand.css` | Drop Rate colours (same as the app) and the display font. |
| `design-board.png`, `preview-phone.png`, `preview-phone-winner.png`, `preview-live.mp4` | Preview of every screen, the main view as a phone shows it (Whatnot cuts about 98px off each side), and a short video of the animation. The camera pictures are stand-ins. |
| `assets/` | Drop Rate logo and icon (copied from `backend/app/static/brand-assets/`), Bangers font (SIL Open Font License, see `assets/OFL-Bangers.txt`). |

To look at one in a browser, open the file directly (for example `screen.html?mode=starting`).
