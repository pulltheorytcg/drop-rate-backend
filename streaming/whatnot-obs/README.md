# Drop Rate live-stream overlays (draft design)

Status: **final design approved by the owner (19 December 2026).** Setup steps are in [SETUP.md](SETUP.md). A copy of the download, guide and previews is in the owner's Google Drive folder "Drop Rate Stream Setup".

Branded overlays for Drop Rate live selling on Whatnot (and later TikTok Live and eBay Live). They are
plain HTML pages sized for a vertical 1080 x 1920 picture, which OBS shows as Browser Sources.
Nothing here touches the Drop Rate backend, database or Shopify.

| File | What it is |
|---|---|
| `live-overlay.html` | Main overlay (`?layout=noface` for the no-face-cam version): face cam strip at the top (428px), brand bar with the animated logo in the centre (LIVE left, label right), scrolling plug banner card cam in the bottom two thirds; colour-chasing border and animated throughout. `?guides=1` shows roughly where Whatnot's own buttons and chat sit. |
| `alert.html` | Pop-up that plays once: `?type=hit`, `grail`, `winner` (`&who=`), `sold`, `follow`; optional `&card=`. |
| `screen.html` | Full-screen cards: `?mode=starting&mins=5`, `?mode=brb`, `?mode=ending`. |
| `theme.js` | `?stream=pokemon` or `?stream=onepiece` shows "Pokémon Stream" / "One Piece Stream". Colours stay Drop Rate. |
| `SETUP.md` | Step-by-step OBS setup and go-live checklist. |
| `brand.css` | Drop Rate colours (same as the app) and the display font. |
| `previews/` | Every screen as a phone shows it on Whatnot (camera pictures are stand-ins). |
| `design-board.png`, `preview-phone.png`, `preview-phone-onepiece.png`, `preview-phone-noface.png`, `preview-live.mp4` | Preview of every screen, the main view as a phone shows it (Whatnot cuts about 98px off each side), and a short video of the animation. The camera pictures are stand-ins. |
| `assets/` | Drop Rate logo and icon (copied from `backend/app/static/brand-assets/`), Bangers font as `.woff2` for the pages and `.ttf` to install for OBS text (SIL Open Font License, see `assets/OFL-Bangers.txt`). |

To look at one in a browser, open the file directly (for example `screen.html?mode=starting`).
