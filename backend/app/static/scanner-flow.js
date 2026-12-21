"use strict";

// Shared mobile presentation. API authorization and exact-printing decisions stay on the server.
window.DropRateScanner = (() => {
  const node = (tag, className, text) => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text != null) element.textContent = text;
    return element;
  };
  /* Plan 17 WP-A: a half-typed card number ("Eb", "Eb01-0") used to send a
     whole-catalogue search for every character. Mirror of the server's
     catalogue_browser.search_hint: an incomplete query is answered here with
     a hint and no request at all. */
  // Plan 25 step (c): live pre-read pacing and vote (3 of the last 5 frames agree, or 2 when
  // every agreeing read was an exact library number: 0 wrong in 80 reads on 6 Dec 2026).
  const PRE_READ_GAP_MS = 400, PRE_READ_WINDOW = 5, PRE_READ_AGREE = 3, PRE_READ_AGREE_EXACT = 2, PRE_READ_MAX_WIDTH = 1200;
  // 6 Dec 2026: a read counts as exact only when the reader is also sure of it (an exact library
  // number can still be the wrong card: 50/102 was read for a 5/12). No confidence: not exact.
  const PRE_READ_EXACT_MIN_CONFIDENCE = 0.90;
  const PRE_READ_BAND = [0.80, 1.03];   // the number band, as shares of the guide's height
  const PRE_READ_PHOTO_FILL = 0.86;     // the card's share of a taken photo's width (the free reader's cut)
  // Plan 25 step (g): wait for the number, then coach, then capture anyway (never trap the seller).
  // 6 Dec 2026: coach after 5 s (a read takes about 1.2 s at min/480), still capture at 6 s.
  // Overnight 6-7 Dec, step 4: coaching shows after about 3 s without a lock (never blocks capture).
  const PRE_READ_COACH_MS = 3000, PRE_READ_HOLD_MS = 6000;
  // Phone test 6 Dec 2026: drop a reply after 2.5 s; the card counts as gone after 3 checks (~1.3 s).
  const PRE_READ_TIMEOUT_MS = 2500, PRE_READ_ABSENT_TICKS = 3, PRE_READ_SMALL_WIDTH = 800;
  // Video review 6 Dec (evening): cards were held 2-3 s and taken with the shutter. Two strips may be
  // read at once, and a photo taken before its lock keeps reading for 2 s.
  const PRE_READ_MAX_IN_FLIGHT = 2, PRE_READ_GRACE_MS = 2000;
  // Phone test 7 Dec 2026: Kakuna was captured twice, 2 s apart. The card left the guide for three
  // checks (~1.3 s) and came back the same. A card that looks like the last capture (same frame
  // fingerprint) within 4 s counts as never removed. Cards were scanned about 7.5 s apart.
  const REPEAT_WINDOW_MS = 4000, REPEAT_SAME_DELTA = 0.05;
  const REPEAT_TEXT = "Same card as the last scan · remove it to scan the next one";
  // Video review 6 Dec 2026: taps between versions within this time are one answer.
  const PICK_SETTLE_MS = 2500;
  const COACHING = Object.freeze({
    NO_STRIP_TEXT: "Move a little closer · keep the card number inside the guide",
    UNREADABLE: "Hold still · the card number is blurred",
    NOT_VALID_NUMBER: "Tilt the card slightly away from the light · glare on the number",
  });
  const coachingText = cause => COACHING[cause] || "Hold still inside the guide";
  const SEARCH_DEBOUNCE_MS = 400, SEARCH_TIMEOUT_MS = 8000, SEARCH_STILL_MS = 1500;
  // Night video 6 Dec: a search answer redrew the list as he tapped, and a different card was saved.
  // A touch that starts this soon after the list was redrawn is not taken as a choice.
  const SEARCH_SETTLE_MS = 350;
  const SEARCH_STILL = "Still searching… a name with many cards takes a few seconds. Typing the card number is faster.";
  const SEARCH_STILL_NUMBER = "Still searching…";
  // Phone test 7 Dec 2026: "Bt23-048" and "046/080" are card numbers; the "type the number" hint is for names.
  const looksLikeNumber = query => /[0-9]{2,}/.test(String(query || "")) && /^[A-Za-z]{0,5}[0-9]{0,3}[-/ ]?[A-Za-z0-9]{0,5}[-/ ]?[0-9]{1,4}[A-Za-z]?$/.test(String(query || "").trim());
  const matchesText = count => count + (count === 1 ? " match" : " matches");
  const SEARCH_FULL_NUMBER = "Type the full card number, for example EB01-003.";
  const SEARCH_MORE_LETTERS = "Type at least 3 letters, or the full card number.";
  const SEARCH_SLOW = "Search is taking too long. Try the full card number, for example EB01-003.";
  const searchHint = query => {
    const text = String(query || "").trim();
    if (!text) return "";
    if (/^(?:(?:OP|ST|EB|PRB|FB|FS|BT|EX|P)[\s-]*\d{0,2}[\s-]+\d{3}|(?:OP|ST|EB|PRB|FB|FS|BT|EX)\d{5})$/i.test(text)) return "";
    const digit = /\d/.test(text);
    if (digit && /^(?:OP|ST|EB|PRB|FB|FS|BT|EX|P)[\s-]*\d{0,2}[\s-]*\d{0,2}$/i.test(text)) return SEARCH_FULL_NUMBER;
    if (digit && /^(?:\d{1,4}|[A-Za-z]{0,3}\d{1,4}\s*\/\s*[A-Za-z]{0,3}\d{1,4})$/.test(text)) return "";
    if (text.replace(/[\W_]/g, "").length < 3) return digit ? SEARCH_FULL_NUMBER : SEARCH_MORE_LETTERS;
    return "";
  };

  /* Plan 17 WP-E: "Add to collection" used to wait on each photo upload (a
     minute or more through Shopify) before saying anything. Saving the item
     and uploading its photo are now separate, each with its own time limit. */
  const SAVE_TIMEOUT_MS = 25000, PHOTO_TIMEOUT_MS = 90000;
  const IMAGE_RETRY_AFTER_MS = 120000;
  const SAVE_SLOW = "Saving took too long. Retry: your details are locked, so nothing is added twice.";
  const PHOTO_SLOW = "The photo upload took too long. Retry the photo; the item is already saved.";
  const timeoutSignal = ms => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), ms);
    return {signal: controller.signal, done: () => clearTimeout(timer)};
  };

  const button = (label, action, className = "dr-scan-text-button") => {
    const element = node("button", className, label);
    element.type = "button";
    element.addEventListener("click", action);
    return element;
  };
  const mobileScannerOnly = () => Boolean(window.matchMedia?.("(max-width: 900px)")?.matches);
  const money = value => value == null ? "—" : new Intl.NumberFormat("en-GB", {
    style: "currency", currency: "GBP",
  }).format(value / 100);
  const snapshot = candidate => candidate?.candidate_snapshot || candidate || {};
  // Plan 27 (12 Dec 2026, run 78d9d0ae): what the Sell check is asked for: a catalogue card, or a library printing.
  const referenceKey = ref => ref ? ["ref", ref.provider, ref.system_code, ref.language || "", ref.provider_id].join("|") : "";
  const sellKey = candidate => candidate?.catalogue_id || referenceKey(candidate?.reference_selection) || "none";
  const sameReference = (picked, chosen) => Boolean(picked && chosen && !picked.catalogue_id && picked.reference_selection
    && referenceKey(picked.reference_selection) === referenceKey(chosen.reference_selection));
  const selected = item => item.selected || item.suggested;
  const book = item => item.mode === "COMIC";
  const shopifyPhotoUrl = value => {
    try {
      const url = new URL(value);
      return url.origin === "https://cdn.shopify.com" && !url.username && !url.password ? url.href : null;
    } catch (_) { return null; }
  };
  const receiptPhoto = asset => asset?.id && asset.shopify_file_status === "READY" ? shopifyPhotoUrl(asset.photo_url) : null;
  const scanPreview = item => /^data:image\/(?:jpeg|png|webp);base64,/i.test(item.photo || "") ? item.photo
    : receiptPhoto(item.photoDraft?.asset) || shopifyPhotoUrl(item.savedPhotoPreview);
  const researching = result => ["PENDING", "RUNNING"].includes(result?.research?.status);
  async function researchBook(request, result, photos, signal) {
    if (!researching(result) || !/^[0-9a-f-]{36}$/i.test(result.run_id || "")) return result;
    const runId = result.run_id;
    try {
      result = await request(`/api/v1/owner/books/research/${runId}`, {
        method: "POST", signal, body: JSON.stringify({images: photos}),
      });
    } catch (error) {
      if (signal.aborted || [401, 403, 404, 422].includes(error.status)) throw error;
      // A disconnected response may have completed. Read its receipt; never
      // launch another paid lookup just because the transport was interrupted.
      result = await request(`/api/v1/owner/books/recognize/${runId}`, {signal});
    }
    for (let attempt = 0; researching(result) && attempt < 40; attempt++) {
      await new Promise((resolve, reject) => {
        const abort = () => { clearTimeout(timer); reject(new DOMException("Cancelled", "AbortError")); };
        const timer = setTimeout(() => { signal.removeEventListener("abort", abort); resolve(); }, 1500);
        signal.addEventListener("abort", abort, {once:true});
        if (signal.aborted) abort();
      });
      result = await request(`/api/v1/owner/books/recognize/${runId}`, {signal});
    }
    if (researching(result)) throw new Error("Publisher lookup is taking longer. Your book details are ready to review.");
    return result;
  }
  const bookCover = item => {
    const result = item.bookResult, research = result?.research;
    const candidate = research?.candidates?.find(c => c.id === research.selected_candidate_id)
      || (research?.candidates?.length === 1 ? research.candidates[0] : null);
    const path = candidate?.image_path;
    return candidate && /^[0-9a-f-]{36}$/i.test(result.run_id || "") && /^[a-f0-9]{24}$/.test(candidate.id)
      && path === `/api/v1/owner/books/research/${result.run_id}/cover/${candidate.id}` ? path : null;
  };
  const bookCoverVerified = item => {
    const research = item.bookResult?.research;
    return research?.candidates?.some(candidate => candidate.id === research.selected_candidate_id
      && candidate.cover_matches_photo === true);
  };
  const sealed = item => [snapshot(selected(item)).product_type,
    snapshot(selected(item)).collectible_type].includes("SEALED");
  const nativeScript = value => /[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]/u.test(value || "");
  const samePrintedName = value => String(value || "").normalize("NFKC").replace(/[\s\u30fb\u00b7.\-]/gu, "").toLowerCase();
  const englishScanName = item => {
    const observed = item.run?.ai_observation, candidate = snapshot(selected(item));
    if (!observed || ["English", "Unknown"].includes(observed.language)
        || !observed.name_english_guess?.trim() || Number(observed.name_english_confidence || 0) < 0.80
        || (candidate.language && candidate.language !== observed.language)
        || (candidate.name && (!nativeScript(candidate.name) || !nativeScript(observed.name_guess)))
        // The scan's translation names the scanned card, so it may title a
        // suggestion only when that suggestion carries the same printed name.
        // On 2 Dec a Japanese DON!! scan titled the Thousand Sunny suggestion
        // (サウザンド・サニー号) "DON!! Card".
        || (candidate.name && samePrintedName(candidate.name) !== samePrintedName(observed.name_guess))) return "";
    return observed.name_english_guess.trim();
  };
  // Video review 4 Dec (item E): names and subtitles through one display
  // formatter (display-names.js), never internal codes. Identity is unchanged.
  const display = () => (typeof window !== "undefined" && window.DropRateDisplay) || null;
  /* Phone test 7 Dec 2026 (video review): sheets showed library ids ("428023:BT23-048.png", "583901:FP-045",
     "OP12-118_p2") as the version. Every variant shown goes through the display formatter: ids are
     never shown, and a One Piece "_p2" / "_r1" reads "Parallel 2" / "Reprint". */
  const shownVariant = card => {
    const formatter = display();
    if (!formatter) return /\.(png|jpe?g|webp)$/i.test(String(card?.variant || "")) || /:/.test(String(card?.variant || "")) ? "" : card?.variant || "";
    return formatter.variant(card || {}) || formatter.printingLabel(card?.variant || card?.provider_id) || "";
  };
  const shownName = card => (display() && card?.name ? display().name(card) : card?.name) || "";
  /* Owner, 6 Dec 2026: Korean cards are recognised only. The card is named in English with its
     number ("Korean Tauros 067/083"), never offered as the Japanese printing, never added. */
  const KOREAN_NOT_FOR_SALE = "Korean cards are recognised only: they can't be added for sale yet.";
  const koreanOnly = item => String(item?.run?.ai_observation?.language || "").trim().toLowerCase() === "korean";
  /* Owner, 7 Dec 2026: Korean cards CAN be kept in a collection; selling stays off. The server says so
     with the KOREAN_COLLECTION_ONLY flag (TCG_KOREAN_COLLECTION_ENABLED); without it Korean stays
     recognise-only. Either way a Korean card shows no price and never another language's picture. */
  const KOREAN_KEEP_NOT_SELL = "Korean cards can be kept in your collection but not sold on Drop Rate yet";
  const KOREAN_NO_PRICE = "No price yet · Korean";
  const koreanKeepable = item => koreanOnly(item)
    && (Array.isArray(item?.run?.risk_flags) ? item.run.risk_flags : []).includes("KOREAN_COLLECTION_ONLY");
  const koreanBlocked = item => koreanOnly(item) && !koreanKeepable(item);
  /* Phone test 7 Dec 2026: a Korean scan showed the Japanese printing's picture. A Korean scan shows
     a picture only when the printing itself is Korean; otherwise a placeholder labelled Korean. */
  const KOREAN_NO_PICTURE = "Korean card · no picture yet";
  const KOREAN_CANNOT_ADD = "Korean cards can't be added yet";
  const koreanPrinting = candidate => String(snapshot(candidate || {}).language || candidate?.language || "")
    .trim().toLowerCase() === "korean";
  const koreanName = item => {
    if (!koreanOnly(item)) return "";
    const observed = item.run.ai_observation || {}, card = snapshot(selected(item));
    const english = String(observed.name_english_guess || "").trim() || (!nativeScript(card.name) ? String(card.name || "").trim() : "");
    const number = String(observed.card_number || "").trim() || card.card_number || card.base_card_id || "";
    return ["Korean", english || "card", number].filter(Boolean).join(" ");
  };
  const name = item => koreanName(item) || englishScanName(item) || shownName(snapshot(selected(item))) || item.unlisted?.name || item.guess || "Check this match";
  const quickName = quick => [snapshot(quick).name, snapshot(quick).card_number].filter(Boolean).join(" · ") || "a catalogue card";
  /* The early sheet (8 Dec 2026, TCG_FREE_FIRST_EARLY_SHEET, founder and test accounts): the scan request is
     answered as an event stream. "free" carries the free reader's accepted card as soon as it is read; "result"
     is today's answer; "error" is a refusal with its status (a full queue is 429, retried as today). Only the
     first "free" counts and nothing after "result" does. A stream that ends without "result" (cut, a worker
     restart) throws STREAM_CUT, and the scan retries once; it never stays on "Checking…". */
  async function readEventStream(response, onEvent) {
    let buffer = "", result, failure = null, freeSeen = false;
    const parse = block => {
      let name = "message"; const data = [];
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) name = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).trim());
      }
      if (!data.length || result !== undefined || failure) return;
      let value; try { value = JSON.parse(data.join("")); } catch (_) { return; }
      if (name === "result") result = value;
      else if (name === "error") failure = value || {};
      else if (name === "free" && !freeSeen) { freeSeen = true; try { onEvent?.({type: "free", data: value}); } catch (_) { /* never stops the scan */ } }
    };
    const take = text => {
      buffer += text.replace(/\r\n/g, "\n");
      let index;
      while ((index = buffer.indexOf("\n\n")) >= 0) { const block = buffer.slice(0, index); buffer = buffer.slice(index + 2); parse(block); }
    };
    if (response.body && typeof response.body.getReader === "function") {
      const reader = response.body.getReader(), decoder = new TextDecoder();
      try {
        for (;;) {
          const {value, done} = await reader.read();
          if (done) break;
          take(decoder.decode(value, {stream: true}));
          if (result !== undefined || failure) break;
        }
      } catch (_) { /* a cut connection: handled below */ }
      try { reader.cancel?.(); } catch (_) { /* already closed */ }
    } else {
      take(await response.text());                 // no streaming support: everything at the end, as today
    }
    take("\n\n");
    if (result !== undefined) return result;
    const error = new Error(failure?.detail || "The answer was cut off. Retrying this photo…");
    error.status = failure ? Number(failure.status) || 500 : 0;
    error.code = failure ? "STREAM_ERROR" : "STREAM_CUT";
    throw error;
  }
  const earlyNumberKey = value => String(value || "").toUpperCase().replace(/\d+/g, digits => String(Number(digits))).replace(/[^A-Z0-9/]/g, "");
  const earlyNameKey = value => String(value || "").replace(/&amp;/g, "&").toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
  /* A version tile's words: its printing label (Base, Parallel, Reprint…), the set's name and the rarity. The library's
     set ids are often internal numbers ("569201"), so one is shown only when it reads as a set code (OP06, EB01). */
  /* 8 Dec 2026 (mobile live check): a tile read "Alt art – BOOSTER PACK -THE AZURE SEA'S SEVEN- [OP14-EB04] · BOOSTER
     PACK -THE AZURE SEA'S SEVEN- [OP14-EB04] · Special" (nine lines on a phone), and three promo tiles read the same
     words. The set is now named once, by the code in its brackets when it has one ("OP14-EB04"), and tiles that would
     still read alike say which version they are ("Version 3", from the picture's _p3 suffix, else their place). */
  const earlySetName = printing => {
    const name = printing?.set_name && !/^\s*\d+\s*$/.test(printing.set_name) ? String(printing.set_name).trim() : "";
    return name || (/^[A-Za-z]{1,5}-?\d{1,3}[A-Za-z]?$/.test(String(printing?.set_id || "")) ? String(printing.set_id) : "");
  };
  const earlyTileText = printing => {
    const name = earlySetName(printing), code = name.match(/\[([A-Za-z0-9-]{2,20})\]\s*$/)?.[1] || "";
    let label = String(printing?.printing_label || "").trim();
    if (name && label.endsWith(name)) label = label.slice(0, -name.length).replace(/[\s–—-]+$/, "").trim();
    const parts = [label, code || name, printing?.rarity].filter(Boolean);
    return parts.filter((part, i) => parts.indexOf(part) === i).join(" · ") || printing?.language || "This version";
  };
  const earlyTileLabel = (printing, row = []) => {
    const text = earlyTileText(printing), alike = row.filter(other => earlyTileText(other) === text);
    if (alike.length < 2) return text;
    const suffix = String(printing?.provider_id || "").match(/_p(\d+)$/i)?.[1];
    return text + " · Version " + (suffix ? Number(suffix) : alike.indexOf(printing) + 1);
  };
  // 11 Dec 2026 (live scan, Kyros OP10-046): the early card was named in Japanese (キュロス) and the list in English
  // (Kyros), so the same card was called "not in this scan's list". Names in two scripts cannot be compared: the same
  // number then decides, as the bench's names_match does.
  const latinOnly = value => /^[\p{Script=Latin}\p{N}\s\p{P}]*$/u.test(String(value || ""));
  const earlySameCard = (candidate, card) => {
    if (!candidate || !card) return false;
    const s = snapshot(candidate), a = earlyNameKey(s.name), b = earlyNameKey(card.name);
    if (earlyNumberKey(s.card_number || s.base_card_id) !== earlyNumberKey(card.number) || !a || !b) return false;
    return a === b || a.includes(b) || b.includes(a) || latinOnly(s.name) !== latinOnly(card.name);
  };
  /* Video review 4 Dec: the line under a suggested card showed the number
     the reader guessed ("No. FB05-030" under a different Vegeta, "No. P-159"
     under a P-007 picture), so a wrong card looked right. A card's line now
     shows only that card's own number; the read number is shown separately,
     and only when it differs (readNumberNote). */
  const cardNumber = card => card.card_number || card.product_code || card.base_card_id || "";
  const numberKey = value => String(value || "").toUpperCase().replace(/[^A-Z0-9/]/g, "").replace(/\d+/g, digits => String(Number(digits)));
  /* Live scan 11 Dec 2026 (Kyros OP10-046 read as "OP10-045"): the right card was chosen, yet the tile said "Read
     from your card: OP10-045" and doubted the card's own number. When the read is ONE character from the card's
     number and the engine itself settled the number from the card's catalogue listing (its card_number signal is a
     provider override that recovered exactly this number), the read is a misread, not a doubt: the card's number is
     shown, and the raw read only under a small "Details" fold. Two or more characters apart, or no such override,
     is as before. */
  const oneCharApart = (a, b) => {
    const x = String(a || "").toUpperCase().replace(/[^A-Z0-9]/g, ""), y = String(b || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
    if (!x || !y || x === y || Math.abs(x.length - y.length) > 1) return false;
    let i = 0, j = 0, edits = 0;
    while (i < x.length && j < y.length) {
      if (x[i] === y[j]) { i += 1; j += 1; continue; }
      edits += 1;
      if (edits > 1) return false;
      if (x.length > y.length) i += 1; else if (y.length > x.length) j += 1; else { i += 1; j += 1; }
    }
    return edits + (x.length - i) + (y.length - j) === 1;
  };
  const readConfirmedNearMiss = (candidate, read) => {
    const signal = candidate?.signals?.card_number, own = cardNumber(snapshot(candidate || {}));
    return Boolean(signal && signal.source === "provider_override" && Number(signal.match) >= 1 && own
      && numberKey(signal.recovered || signal.candidate) === numberKey(own) && oneCharApart(own, read));
  };
  /* Owner's test scans 20 Dec 2026 (and the recording of them): the sheet said "its number (OP12-106) is not the
     number read from your card (OP12-107)" and "(OP13-023) ... (OP06-023)" on rightly chosen cards. The reader had
     rated those number reads 0.48 and 0.55: guesses. Since 20 Nov a number read rated under 0.60 was not the
     confirmed card's number in 18 of 38 One Piece scans (rated 0.80 or more: 2 of 79). Such a read is no longer
     stated as what the card says: the seller is asked to check the card's number instead (still a doubt, so nothing
     is waved through), and the raw read sits under the "Details" fold. A read rated 0.60 or more, or with no
     rating, is as before. */
  const GUESSED_READ_BELOW = 0.60;
  const listingSettled = (candidate, own) => {
    const signal = candidate?.signals?.card_number;
    return Boolean(signal && signal.source === "provider_override" && Number(signal.match) >= 1 && own
      && numberKey(signal.recovered || signal.candidate) === numberKey(own));
  };
  const readWasAGuess = (item, candidate, read) => {
    const own = cardNumber(snapshot(candidate || {})), rated = item?.run?.ai_observation?.card_number_confidence;
    return Boolean(own && read && numberKey(own) !== numberKey(read)
      && typeof rated === "number" && Number.isFinite(rated) && rated < GUESSED_READ_BELOW);
  };
  const readNumberNote = item => {
    const chosen = selected(item), read = String(item.run?.ai_observation?.card_number || "").trim();
    if (!chosen || !read || book(item)) return "";
    const own = cardNumber(snapshot(chosen));
    if (readConfirmedNearMiss(chosen, read) || readWasAGuess(item, chosen, read)) return "";
    return own && numberKey(own) !== numberKey(read) ? "Read from your card: " + read : "";
  };
  // The read note, or for a confirmed one-character misread a "Details" fold holding the raw read.
  const readNumberBlock = item => {
    const note = readNumberNote(item);
    if (note) return node("p", "dr-scan-result-read", note);
    const chosen = selected(item), read = String(item.run?.ai_observation?.card_number || "").trim();
    const guess = Boolean(chosen && read && !book(item)) && !readConfirmedNearMiss(chosen, read) && readWasAGuess(item, chosen, read);
    if (!chosen || !read || book(item) || (!readConfirmedNearMiss(chosen, read) && !guess)) return null;
    const fold = node("details", "dr-scan-read-details");
    fold.append(node("summary", "", "Details"),
      node("p", "dr-scan-result-read", (guess ? "Unclear read from your card: " : "Read from your card: ") + read
        + (!guess || listingSettled(chosen, cardNumber(snapshot(chosen)))
          ? " · matched to " + cardNumber(snapshot(chosen)) + " by its listing" : "")));
    return fold;
  };
  const meta = item => {
    if (book(item)) {
      const fields = item.bookResult?.fields || {};
      return [fields.publisher, fields.language, fields.volume_identifier].filter(Boolean).join(" · ");
    }
    const card = snapshot(selected(item));
    const observed = item.run?.ai_observation || {};
    // 8 Dec 2026: a card line never shows a library set's internal number ("569901") as the set.
    return [card.game || observed.game, readable(card.set_name),
      selected(item) ? cardNumber(card) : observed.card_number,
      display() ? display().language(card.language || observed.language) : card.language || observed.language,
      // Plan 25 (5 Dec): "Regionals Finalist" etc., read from the official picture, when known.
      card.event_label,
      (display() ? display().variant(card) : card.variant) || card.art_treatment].filter(Boolean).join(" · ");
  };
  // CardSight stopgap (server: recognition_cardsight.py): the server names one
  // of our own candidates, or one of our reference printings, as the outside
  // service's suggestion. It is labelled, put first and never auto-confirmed.
  const assistSuggestion = (data, candidates) => {
    const assist = data && data.assist_suggestion;
    if (!assist || assist.auto_confirmed) return null;
    const label = assist.label || "Suggested by CardSight";
    if (assist.candidate_id) {
      const own = candidates.find(candidate => String(candidate.id) === String(assist.candidate_id));
      if (own) { own.assistLabel = label; return own; }
      return null;
    }
    const reference = assist.candidate;
    if (!reference || !reference.reference_selection) return null;
    const best = Math.max(0, ...candidates.map(candidate => Number(candidate.score || 0)));
    return {...reference, score: best, assistLabel: label};
  };
  const conditions = ["Near Mint", "Lightly Played", "Moderately Played", "Heavily Played", "Damaged"];
  // Plan 18 WP-B: when the catalogue entry has no language, use the one the
  // scan read from the card, so the saved copy is not left without one.
  const scanLanguages = ["English", "Japanese", "Chinese", "Korean", "French", "German", "Italian", "Spanish"];
  // Plan 18 WP-C: a slab whose card is not in the catalogue yet can still be
  // added from what its label says. Nothing is guessed: every field is shown
  // and must be filled in before Add is enabled.
  // Plan 23 WP-S: the game list has one source, the server's game registry
  // (GET /api/v1/recognition/status → manual_entry_games). It is empty until
  // loaded, so a game can never be offered here that the server would refuse.
  let unlistedGames = [];
  // Plan 23 WP-S: a storage-catalogue printing (Magic, Yu-Gi-Oh!, Lorcana)
  // suggested by a scan. A finish the camera cannot prove is chosen by the
  // person from that printing's own list; nothing is preselected.
  const storageCandidate = candidate => Boolean(candidate) && !candidate.browser_key
    && (candidate.candidate_snapshot || {}).source === "STORAGE_CATALOGUE";
  const storageFinishes = candidate => {
    const card = (candidate && candidate.candidate_snapshot) || {};
    return (card.needs_choice || []).includes("finish") ? ((card.choices || {}).finish || []) : [];
  };
  const storageOption = edit => {
    const candidate = edit?.selected;
    if (!storageCandidate(candidate)) return null;
    const finishes = storageFinishes(candidate), card = candidate.candidate_snapshot;
    if (!finishes.length) return card.reference_key ? {reference_key: card.reference_key, value: card.variant || null} : null;
    return finishes.find(option => option.reference_key === edit.storageFinishKey) || null;
  };
  const storageNeedsFinish = edit => storageCandidate(edit?.selected) && !edit.selected.catalogue_id
    && storageFinishes(edit.selected).length > 0 && !storageOption(edit);
  const unlistedReady = entry => Boolean(entry && (entry.name || "").trim() && (entry.set_name || "").trim()
    && (entry.card_number || "").trim() && unlistedGames.includes(entry.game) && scanLanguages.includes(entry.language));
  const scanLanguage = item => scanLanguages.includes(item.run?.ai_observation?.language) ? item.run.ai_observation.language : null;
  const graded = item => item.mode === "GRADED";
  const graders = ["PSA", "BGS", "CGC", "TAG", "ACE", "BVG", "BCCG"];
  const MANUAL_GRADERS = ["BGS", "BVG", "BCCG", "CGC", "TAG"];
  /* A slab's label as the reader saw it. The reader's own label fields come
     first (grader, certificate_number, grade); the free text is the fallback.
     Scan test 4 Dec: "Certification number 113437109" and "GEM MT 10" were
     read but dropped, because the patterns only knew "certificate" and
     "grading label: 10". */
  const SLAB_GRADE_WORDS = /(?:gem\s*mi?n?t|gem\s*mt|mint|nm-mt|pristine|near\s*mint|excellent|grading\s+label\s*:)\s*(\d{1,2}(?:\.5)?)\b/i;
  const SLAB_GRADE_FIRST = /^\s*(\d{1,2}(?:\.5)?)\s+(?:gem\s*mi?n?t|gem\s*mt|mint|nm-mt|pristine|near\s*mint|excellent)\b/i;
  /* A slab's printing (owner slab test 5 Dec): the certificate record's edition text ("One Piece
     Film Red Premium Card Collection") and the label's own words prefer the printing whose name or
     set carries them; a printing our stock already holds this certificate as breaks a tie only.
     Same number and name only; nothing is selected for the seller. */
  const EDITION_NOISE = /\b(?:one\s+piece|pok[eé]mon|dragon\s+ball(?:\s+super)?|fusion\s+world|magic|card\s+game|tcg|english|japanese|edition)\b/gi;
  const editionKeys = texts => [...new Set(texts.flatMap(text => String(text || "").split(/\s*[|/]\s*/))
    .map(text => nameKey(String(text).replace(EDITION_NOISE, " "))).filter(key => key.length >= 6))];
  const slabPrintingOrder = (candidates, {cardNumber, cardName, editions = [], stockIds = []}) => {
    const keys = editionKeys(editions), stock = new Set(stockIds.map(String));
    const number = nameKey(cardNumber), name = nameKey(cardName);
    const same = candidate => {
      const card = candidate?.candidate_snapshot || {};
      const candidateName = nameKey(String(card.name || "").replace(/\s*\(.*$/, ""));
      return number && nameKey(card.card_number || card.base_card_id) === number
        && (!name || !candidateName || candidateName === name || candidateName.includes(name) || name.includes(candidateName));
    };
    const carries = candidate => {
      const card = candidate?.candidate_snapshot || {};
      const text = nameKey([card.name, card.variant, card.set_name].join(" "));
      return keys.some(key => text.includes(key));
    };
    // Stock only breaks a tie between rows that carry the edition words; alone it moves nothing.
    const tier = candidate => carries(candidate) ? (stock.has(String(candidate.catalogue_id)) ? 0 : 1) : 2;
    const group = candidates.map((candidate, index) => ({candidate, index})).filter(entry => same(entry.candidate));
    if (!keys.length || group.length < 2) return candidates;
    const ordered = [...group].sort((a, b) => tier(a.candidate) - tier(b.candidate) || a.index - b.index);
    const result = [...candidates];
    group.forEach((slot, position) => { result[slot.index] = ordered[position].candidate; });
    return result;
  };
  const slabLabelHints = observation => {
    const markers = observation?.visible_markers || [];
    const text = [...markers, ...(observation?.ocr_lines || [])].join(" | ");
    // A grader named by the free text only counts in a label/grade marker: "Portgas D. Ace" is not ACE.
    const labelMarkers = markers.filter(marker => /label|grad|slab|cert/i.test(marker)).join(" | ");
    const company = (graders.includes(observation?.grader) ? observation.grader : "")
      || graders.find(grader => new RegExp(`\\b${grader}\\b`, "i").test(labelMarkers)) || "";
    const read = String(observation?.certificate_number || "").replace(/[\s-]+/g, "");
    const certificate = (/^[A-Za-z0-9]{4,14}$/.test(read) && Number(observation?.certificate_number_confidence || 0) >= 0.5 ? read : "")
      || text.match(/certif\w*\s*(?:number|no\.?|#)?\s*[:#]?\s*(\d{4,14})\b/i)?.[1] || "";
    const printed = String(observation?.grade || "");
    // Owner slab test 5 Dec: "10 GEM MINT" (number first, as ACE prints it) was not taken.
    const grade = printed.match(SLAB_GRADE_WORDS)?.[1] || printed.match(SLAB_GRADE_FIRST)?.[1]
      || printed.match(/^\D*?(\d{1,2}(?:\.5)?)\s*$/)?.[1] || text.match(SLAB_GRADE_WORDS)?.[1] || "";
    return {company, certificate, grade};
  };
  const gradeOptions = company => {
    const whole = Array.from({length: company === "BCCG" ? 6 : 10}, (_, index) => String(10 - index));
    const values = ["ACE", "TAG", "BCCG"].includes(company) ? whole
      : Array.from({length: 19}, (_, index) => String(10 - index / 2)).filter(value => company !== "PSA" || value !== "9.5");
    if (company === "BGS") values.unshift("10 BLACK LABEL");
    if (["CGC", "TAG"].includes(company)) values.unshift("Pristine 10");
    return values;
  };
  const certificateValid = item => (item.grading_company === "TAG" ? /^[A-Z0-9]{8}$/
    : item.grading_company === "PSA" ? /^\d{7,10}$/ : /^\d{4,14}$/).test(item.certificate_number || "");
  const gradeValid = item => graders.includes(item.grading_company) && gradeOptions(item.grading_company).includes(item.grade)
    && certificateValid(item)
    && !item.slab?.conflicts?.length;
  /* 21 Dec 2026 (owner decision; server slab_display.py, both switches default off): a slab is shown as a slab and
     with its own value before it is added. One read per exact card, grader and grade
     (GET /api/v1/grading-certificates/slab-view); asked only when the scan settings say slab_view is on, so switched off nothing is asked.
     The value is that exact grade's own figure, never the raw card's. */
  const slabViews = new Map();
  const slabViewKey = item => graded(item) && item.grading_company && item.grade && selected(item)
    ? [selected(item).catalogue_id || "", item.grading_company, item.grade].join("|") : null;
  const slabView = item => { const key = slabViewKey(item); return key ? slabViews.get(key)?.data || null : null; };
  const slabValueOf = item => {
    const value = slabView(item)?.value;
    return value?.status === "VALUE" && Number.isSafeInteger(value.value_minor) && value.value_minor > 0 ? value.value_minor : null;
  };
  // A raw reference valuation is never a quote for a different grader/grade.
  const valueOf = item => koreanOnly(item) ? null : graded(item) ? item.savedGradedValue ?? slabValueOf(item)
    : selected(item)?.market_value_minor ?? null;
  // Catalogue guides and historical quotes remain labelled display evidence;
  // valueOf deliberately excludes historical amounts from scan totals.
  /* Video review 4 Dec: a wrong card's price was shown with confidence (Black
     Maria £0.08 for a DON!! card). Until the seller confirms, a suggestion whose
     name is not the name read from the card shows no price. */
  /* Owner decision 19 Dec 2026: a raw card with no value shows its Drop Rate figure as a plain
     price. Display only: valueOf (scan totals, the Sell prefill) never includes it. */
  const figureOf = item => {
    const candidate = selected(item);
    if (!candidate || koreanOnly(item) || graded(item) || book(item) || valueOf(item) != null || candidate.shared_price) return null;
    return window.DropRateReferenceValue?.dropRateFigure(candidate) || null;
  };
  const nameKey = value => String(value || "").normalize("NFKC").toLowerCase().replace(/[^0-9a-z぀-ヿ㐀-鿿]/g, "");
  const priceWithheld = item => {
    const candidate = selected(item);
    if (!candidate || ["matched", "added"].includes(item.status) || item.pick?.state === "saved" || graded(item) || book(item)) return false;
    // Only a price that would be shown is held back; a plain "no value" reason still shows.
    if (valueOf(item) == null && !candidate.shared_price && !figureOf(item)) return false;
    const observed = item.run?.ai_observation || {};
    const read = [observed.name_guess, observed.name_english_guess].map(nameKey).filter(key => key.length >= 2);
    const shown = nameKey(snapshot(candidate).name);
    return Boolean(read.length && shown) && !read.some(key => shown.includes(key) || key.includes(shown));
  };
  const WITHHELD_PRICE = "Price shown once you confirm the card";
  const SLAB_ILLUSTRATION_CAPTION = "Illustration · not a photo of your slab";
  const priceText = item => koreanOnly(item) ? KOREAN_NO_PRICE : priceWithheld(item) ? WITHHELD_PRICE
    : !graded(item) && selected(item)?.shared_price && window.DropRateReferenceValue
    ? window.DropRateReferenceValue.text({reference_value: selected(item).shared_price}, money)
    : valueOf(item) == null ? (figureOf(item) ? money(figureOf(item).estimate_minor) : "Value unavailable") : money(valueOf(item));
  const usableRun = item => item.run?.id && ["EXACT_CANDIDATE", "NEEDS_REVIEW", "NO_MATCH"].includes(item.run.decision || item.run.status);
  /* Package 24-G: the scan result answers one question, "Is this your
     card?", in plain words: no internal ids, scan modes or provider names. */
  const NO_SUGGESTION_MESSAGE = "We couldn't recognise this card. Search for it";
  // Overnight 6-7 Dec, step 7: a Korean card with nothing to suggest is named, never "couldn't recognise".
  const KOREAN_NO_SUGGESTION = "Korean cards are not sold on Drop Rate yet.";
  const KOREAN_SEARCH_TO_KEEP = "Search for this card to keep it in your collection as Korean. Korean cards can't be sold on Drop Rate yet.";
  // Owner decisions 19 Dec 2026: the figure only ("£4.20"), never where it came from and never
  // a date beside it, or the plain reason there is none. Dates stay in the payload.
  const valueLine = item => {
    if (koreanOnly(item)) return KOREAN_NO_PRICE;           // never another language's price
    if (priceWithheld(item)) return WITHHELD_PRICE;
    if (!graded(item) && selected(item)?.shared_price && window.DropRateReferenceValue) return priceText(item);
    const amount = valueOf(item), figure = figureOf(item);
    if (amount == null && figure) return money(figure.estimate_minor);
    if (amount == null) return graded(item) ? "No value yet for this grade"
      : selected(item)?.value_note || "No value yet for this exact card";
    return money(amount);
  };
  // Owner test 4 Dec: a suggestion still to be checked shows its value too
  // ("£0.35 · Check match"); it is not counted in any total until chosen.
  const checkMatchText = item => {
    if (graded(item) || !item.suggested) return "Check match";
    const shown = priceText(item);
    return shown && shown !== "Value unavailable" && shown !== WITHHELD_PRICE ? shown + " · Check match" : "Check match";
  };
  /* Video review 4 Dec: the screen asked "Is this your card?" with no warning
     when the first suggestion was weak. Tonight, a first suggestion from the
     card library or with a number other than the one read caught 14 of the 15
     wrong first suggestions (and 15 of 67 right ones); the engine's
     art-treatment flag caught 7 of 15 but was on 42 of 67 right ones, so it is
     not used. A photo the reader rated POOR is also said plainly. */
  const doubtNumberKey = value => String(value || "").toUpperCase().replace(/[^A-Z0-9/]/g, "").replace(/\d+/g, digits => String(Number(digits)));
  const suggestionDoubts = (item, candidate) => {
    if (!candidate || book(item) || graded(item) || item.status === "added") return [];
    const card = snapshot(candidate), observed = item.run?.ai_observation || {};
    const own = card.card_number || card.product_code || card.base_card_id || "";
    const read = String(observed.card_number || "").trim();
    const doubts = [];
    if (candidate.source_kind === "PROVIDER" && !candidate.catalogue_id) doubts.push("it comes from our card library, not a checked catalogue card");
    // Night video 6 Dec: a catalogue "58" is the card read as "58/102" (Base Set Pikachu); same number.
    const sameNumber = (a, b) => doubtNumberKey(a) === doubtNumberKey(b)
      || (!/\//.test(a) && /\//.test(b) && doubtNumberKey(a) === doubtNumberKey(b.split("/")[0]));
    if (own && read && !sameNumber(own, read) && !readConfirmedNearMiss(candidate, read))
      doubts.push(readWasAGuess(item, candidate, read)
        ? "the number on your card was hard to read, so check it says " + own
        : "its number (" + own + ") is not the number read from your card (" + read + ")");
    // 6 Dec 2026: a printing in another language than the card reads (e.g. Korean read, Japanese printing).
    const readLanguage = String(observed.language || "").trim(), ownLanguage = String(card.language || "").trim();
    if (readLanguage && ownLanguage && !/^unknown$/i.test(readLanguage) && readLanguage.toLowerCase() !== ownLanguage.toLowerCase())
      doubts.push("it is the " + ownLanguage + " printing, and your card reads as " + readLanguage);
    if (observed.image_quality === "POOR") doubts.push("your photo was unclear, so a retake may read it better");
    return doubts;
  };
  // Set, number, language and version as a seller reads them.
  const plainIdentity = item => {
    const card = snapshot(selected(item));
    const observed = item.run?.ai_observation || {};
    const number = selected(item) ? cardNumber(card) : observed.card_number;
    const language = card.language || observed.language;
    return [card.set_name, number ? "No. " + number : "",
      language && language !== "English" ? language : "", shownVariant(card) || card.art_treatment].filter(Boolean).join(" · ");
  };
  // What the scan read, to start a search with when nothing was suggested.
  const scanSearchSeed = item => {
    const observed = item.run?.ai_observation || {};
    return [englishScanName(item) || observed.name_english_guess || observed.name_guess, observed.card_number]
      .filter(value => typeof value === "string" && value.trim()).map(value => value.trim()).join(" ").slice(0, 160);
  };
  // Package 24-B: a choice is saved the moment it is made. The scan row it is
  // recorded against: a card scan's own run, or the row the server made for a
  // slab reading. A slab's suggestions come from its label, so its choice is
  // always sent as a search choice; the server works out whether it was offered.
  /* Video review 4 Dec: a scan whose recognition failed (for example the AI
     service limit) was a dead end: search was refused and Add greyed out. A
     card the seller finds by search can always be added to a failed scan; the
     answer is a search correction marked RECOGNITION_INCOMPLETE, so it never
     counts as a recognition success. The photo is kept. */
  const SCANNER_VERSION = "scanner-20261204";
  const SLAB_CODE_FORMATS = ["qr_code", "code_128", "code_39"];
  // The code that names a certificate: an official link first, then a digits-only label barcode.
  const pickSlabCode = codes => {
    const found = (codes || []).filter(code => code?.rawValue);
    const link = found.find(code => /^https?:\/\//i.test(String(code.rawValue).trim()));
    if (link) return {raw: String(link.rawValue).trim(), format: link.format || "qr_code"};
    const digits = found.find(code => /^[0-9\s-]{4,20}$/.test(String(code.rawValue).trim()));
    return digits ? {raw: String(digits.rawValue).trim(), format: digits.format || null} : null;
  };
  // Camera and thumbnail events sent together once this many are waiting.
  const EVENT_FLUSH_BATCH = 20;
  const serviceBusy = run => Boolean(run) && (run.decision || run.status) === "FAILED"
    && ["VISION_PROVIDER_ERROR", "BOOK_VISION_ERROR"].includes(run.error_code)
    && /rate limit|quota|busy|paused|429/i.test(String(run.error_detail || ""));
  const busyMessage = run => /^Scanning\b/.test(String(run.error_detail || "")) ? String(run.error_detail)
    : "Scanning is busy right now. Your photo is kept: retry it in a moment, or search for the card.";
  const failedRun = item => Boolean(item.run?.id) && (item.run.decision || item.run.status) === "FAILED";
  const correctable = item => usableRun(item) || failedRun(item);
  const searchPickOnFailed = (item, searchSelected) => failedRun(item) && Boolean(searchSelected);
  const pickRunId = item => correctable(item) ? item.run.id : item.slabRunId || null;
  /* Video review 4 Dec: picking the second suggestion was saved as "confirmed
     top" (Sabo, Zoro) because the engine's own top was shown second. The
     answer now says what the seller saw: the top only when it was the card
     shown first, and which option was picked. */
  const shownPosition = (item, candidate) => {
    const index = (item.candidates || []).findIndex(row => row === candidate
      || (candidate?.id && String(row.id) === String(candidate.id)));
    return index < 0 ? null : index + 1;
  };
  const pickBody = (item, candidate, searchSelected, fromSearch) => {
    const position = shownPosition(item, candidate);
    const shownFirst = position === 1;
    const outcome = searchSelected || !usableRun(item) || !candidate.id ? "CORRECTED_BY_SEARCH"
      : candidate.catalogue_id === item.run.top_catalogue_id && shownFirst ? "CONFIRMED_TOP" : "CORRECTED_TO_CANDIDATE";
    const option = outcome === "CORRECTED_TO_CANDIDATE" && position > 1 ? " (option " + position + ")" : "";
    const body = {
      outcome,
      selected_catalogue_id: candidate.catalogue_id,
      notes: failedRun(item) ? "RECOGNITION_INCOMPLETE · chosen from search"
        : (fromSearch ? "chosen from search" : "chosen from scan suggestions") + option};
    // Part C: our own answer accepted without a tap. The server checks the
    // rule again and records it as ours, never as the seller's label.
    if (autoAccepted(item, candidate) && (body.outcome === "CONFIRMED_TOP" || body.outcome === "CORRECTED_BY_SEARCH"))
      return {...body, auto_accepted: true, notes: "accepted automatically"};
    return body;
  };
  const pickKey = body => body.outcome + ":" + body.selected_catalogue_id;
  const pickSaved = (item, body) => item.pick?.state === "saved" && item.pick.savedKey === pickKey(body);
  // A card's choice that is not saved yet (or failed) holds back Add for that
  // card. A slab was never held back by a missing answer record and still is not.
  const pickBlocks = item => !graded(item) && Boolean(item.pick) && item.pick.state !== "saved";
  /* Owner test 4 Dec (part B): details are filled from the scan, never asked
     for. Near Mint for a raw card; language and finish come from the matched
     printing (or the language read from the card). The seller is asked only
     where a wrong guess would put a different product in the collection: the
     engine found printings it cannot tell apart, or a finish a photo cannot
     show. That question is one tap. */
  const TIE_FLAGS = ["AMBIGUOUS_PRINTING", "STORAGE_REFERENCE_AMBIGUOUS_PRINTING"];
  /* Owner test 4 Dec (part C): a scan the server's strict rule accepts
     (recognition_auto_accept.py; OFF unless switched on) is added without a
     tap and shown as "Added automatically · tap to change", with one-tap
     undo. Only our own first suggestion, only a raw card, only a seller. */
  const autoAccepted = (item, candidate) => Boolean(item.autoAccept && candidate?.id)
    && String(candidate.id) === String(item.autoAccept.candidateId);
  /* The card number a printing carries: a catalogue card's own, or a card-library printing's
     base card (Punk Records "OP06-007_p1", Bandai "428018:BT18-025.png"). */
  const printingNumber = candidate => {
    const card = snapshot(candidate);
    const direct = String(card.card_number || card.base_card_id || "").trim();
    if (direct) return direct.toUpperCase();
    const id = String(candidate?.provider_id || card.provider_id || "").replace(/^\d+[:/]/, "")
      .replace(/\.(?:png|jpe?g|webp)$/i, "").replace(/_[pr]\d+$/i, "");
    return /\d/.test(id) ? id.toUpperCase() : "";
  };
  /* Phone test 6 Dec 2026: six scans had the right number but another version (base,
     parallel, reprint) first; picture scores were all but equal (0.96-1.00), so the order
     was a coin toss. Versions of the suggested number within this score band are shown
     together, with their artwork, for one tap. Nothing is chosen for the seller.
     Owner test 20 Dec 2026 (65 One Piece scans): only versions scoring within 0.06 of the first were shown, and in 8
     of his 22 "Wrong" taps a version of the suggested number was left out by that (Kaido OP17-063 Alternate Art was
     13th at 0.69 and he had to search; the P-104 and OP07-119 parallels likewise). Scores do not tell versions of
     one number apart, so every version of the suggested number is shown, in the engine's order. */
  /* 8 Dec 2026 (live check): a label a seller reads is never a bare internal number ("569201"). */
  const readable = value => (value && !/^\s*\d+\s*$/.test(String(value)) ? String(value) : "");
  const versionLabel = candidate => {
    const card = snapshot(candidate);
    return readable(card.art_treatment) || readable(shownVariant(card)) || readable(card.rarity) || readable(card.set_name) || "Standard";
  };
  /* A version picture comes through our own image proxy or our own stored copy, never the publisher's URL (some
     refuse cross-site loads and draw a blank tile). */
  const ownPicturesOnly = candidate => {
    const card = snapshot(candidate);
    return {...candidate, image_url: null, display_image_url: null,
      candidate_snapshot: {...card, image_url: null, display_image_url: null}};
  };
  const MAX_VERSION_TILES = 12;
  const tiedPrintings = item => {
    const flags = Array.isArray(item.run?.risk_flags) ? item.run.risk_flags : [];
    const top = item.suggested;
    const number = top ? printingNumber(top) : "";
    if (!number) return [];
    const tieFlag = flags.some(flag => TIE_FLAGS.includes(flag));
    if (!tieFlag && item.selected) return [];
    const seen = new Set();
    return (item.candidates || []).filter(candidate => {
      const key = candidate.catalogue_id || candidate.id;
      if (!key || seen.has(key) || printingNumber(candidate) !== number) return false;
      seen.add(key); return true;
    }).slice(0, MAX_VERSION_TILES);
  };
  // 12 Dec 2026 (owner scan 7488eec2): EB01-003 has nine printings of one number; the row kept four and the sheet
  // three, so his participation-pack printing was off screen and he had to search. Every printing of the number the
  // answer holds is a tile now (up to this many).
  /* Offered only when the versions can be told apart by their label as well as their art:
     two records both saying "Foil" are not a question the seller can answer. */
  const versionChoices = item => {
    const tied = tiedPrintings(item);
    return new Set(tied.map(versionLabel)).size > 1 ? tied : [];
  };
  /* Overnight 6-7 Dec, step 7: two versions of one number showed the same line in the sheet
     ("OP08-118 · English · Parallel" twice). Each tile adds the first thing that tells it apart; tiles
     nothing tells apart and with the same picture are shown once; same records, other artwork: "Artwork n". */
  const VERSION_FIELDS = ["set_name", "art_treatment", "variant", "rarity", "finish", "stamp", "printing_code", "language"];
  /* 8 Dec 2026 (mobile live check, lead): no two tiles on one sheet carry the same words. The live version row read
     "Foil · Foil · Parallel 2 · Foil" for EB01-003. The first field that tells a group apart is added (never a bare
     internal number); tiles still reading alike add the card's name when that differs (the tile does not show it),
     else "Version N" (the picture's _pN suffix when every tile has its own, else their place). */
  const groupByLabel = (candidates, labels) => {
    const groups = new Map();
    candidates.forEach(c => groups.set(labels.get(c), [...(groups.get(labels.get(c)) || []), c]));
    return [...groups.values()].filter(group => group.length > 1);
  };
  const addTellingField = (group, labels) => {
    const field = VERSION_FIELDS.find(key => new Set(group.map(c => readable(snapshot(c)[key]))).size > 1);
    if (field) group.forEach(c => labels.set(c, labels.get(c) + " · " + (readable(snapshot(c)[field]) || "Standard")));
    return Boolean(field);
  };
  const numberAlike = (candidates, labels) => {
    for (const group of groupByLabel(candidates, labels)) {
      const suffixes = group.map(c => String(c?.provider_id || snapshot(c).provider_id || "").match(/_p(\d+)$/i)?.[1]);
      const own = suffixes.every(Boolean) && new Set(suffixes).size === group.length;
      group.forEach((c, i) => labels.set(c, labels.get(c) + " · Version " + (own ? Number(suffixes[i]) : i + 1)));
    }
    return labels;
  };
  /* 12 Dec 2026 (owner scan bd0c7f35, BT23-048): the SR and the SPR showed as "… · Foil" and "…": nothing said which
     was his Super Rare, so he searched. Versions of one number that differ in rarity always say their rarity. */
  const withRarity = (candidates, labels) => {
    const byNumber = new Map();
    candidates.forEach(c => byNumber.set(printingNumber(c), [...(byNumber.get(printingNumber(c)) || []), c]));
    for (const group of byNumber.values()) {
      const rarities = group.map(c => readable(snapshot(c).rarity || c.rarity));
      if (new Set(rarities).size < 2) continue;
      group.forEach((c, i) => {
        const rarity = rarities[i];
        if (rarity && !String(labels.get(c) || "").includes(rarity)) labels.set(c, labels.get(c) + " · " + rarity);
      });
    }
    return labels;
  };
  const versionLabels = candidates => {
    const labels = new Map(candidates.map(c => [c, versionLabel(c)]));
    groupByLabel(candidates, labels).forEach(group => addTellingField(group, labels));
    return withRarity(candidates, numberAlike(candidates, labels));
  };
  const tileLabels = (candidates, base, title = () => "") => {
    const labels = new Map(), keys = new Map(), hidden = new Set();
    candidates.forEach(candidate => { labels.set(candidate, base(candidate)); keys.set(candidate, title(candidate) + "\u0000" + base(candidate)); });
    for (const group of groupByLabel(candidates, keys)) {   // only same name and line are versions of one card
      if (addTellingField(group, labels)) continue;
      const pictures = new Set();
      group.forEach(c => {
        const url = String(snapshot(c).image_url || c.image_url || "");
        if (url && pictures.has(url)) hidden.add(c); else pictures.add(url);
      });
      const shown = group.filter(c => !hidden.has(c));
      if (shown.length > 1) shown.forEach((c, i) => labels.set(c, labels.get(c) + " · Artwork " + (i + 1)));
    }
    const shown = candidates.filter(c => !hidden.has(c));
    for (const group of groupByLabel(shown, labels)) {
      if (new Set(group.map(title)).size > 1) group.forEach(c => labels.set(c, labels.get(c) + " · " + (title(c) || "Standard")));
    }
    numberAlike(shown, labels);
    withRarity(shown, labels);
    return {labels, hidden};
  };
  const waitingText = count => count === 1 ? "1 card waiting to be added" : count + " cards waiting to be added";
  const icons = {
    photo: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2" fill="currentColor"/><circle cx="8" cy="8" r="2" fill="#465050"/><path d="m4 18 5-6 3 3 4-6 5 9" fill="#465050"/></svg>',
    trash: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M4 6h16M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7M14 10v7"/></svg>',
  };
  const tokenClaims = session => {
    try { return JSON.parse(atob(session.access_token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/"))); }
    catch (_) { return {}; }
  };
  const sessionId = session => session?.access_token ? session.user?.id || tokenClaims(session).sub : null;
  const fingerprintDelta = (left, right) => {
    if (!left || !right || left.length !== right.length) return 1;
    return left.reduce((total, value, index) => total + Math.abs(value - right[index]), 0) / left.length / 255;
  };

  // Four-sided, straight-edge gate for the live scan guide. Frame variance
  // alone is NOT evidence of a trading card: patterned tables, hands, posters,
  // reflections and empty rooms can be extremely detailed. Fail closed when
  // we cannot establish a centered rectangular object with four visible edges.
  // The presence grid: the guide plus this margin on each side. The wider one is tried only with the capture gate.
  const PRESENCE_MARGIN = 0.11, PRESENCE_WIDE_MARGIN = 0.30;
  const analyzeCardPresence = (pixels, width, height, mode = "RAW") => {
    const empty = {present: false, box: null, edgeConfidence: 0};
    if (!pixels || width < 32 || height < 44 || pixels.length < width * height * 4) return empty;
    const rgbDifference = (left, right) => (
      Math.abs(pixels[left] - pixels[right])
      + Math.abs(pixels[left + 1] - pixels[right + 1])
      + Math.abs(pixels[left + 2] - pixels[right + 2])
    ) / (3 * 255);
    const edge = (position, scan, vertical) => {
      if (vertical) {
        const a = (scan * width + position - 2) * 4;
        const b = (scan * width + position + 2) * 4;
        return rgbDifference(a, b);
      }
      const a = ((position - 2) * width + scan) * 4;
      const b = ((position + 2) * width + scan) * 4;
      return rgbDifference(a, b);
    };
    const strongestLine = (vertical, from, through, spanStart, spanEnd) => {
      const measures = [];
      for (let position = from; position <= through; position += 1) {
        let total = 0, hits = 0, streak = 0, longest = 0;
        for (let scan = spanStart; scan <= spanEnd; scan += 1) {
          const difference = edge(position, scan, vertical);
          total += difference;
          if (difference >= 0.105) { hits += 1; streak += 1; longest = Math.max(longest, streak); }
          else streak = 0;
        }
        const samples = spanEnd - spanStart + 1;
        measures.push({position, mean: total / samples, support: hits / samples,
          continuity: longest / samples});
      }
      const baseline = measures.reduce((sum, value) => sum + value.mean, 0) / measures.length;
      const peak = measures.reduce((best, line) => line.mean > best.mean ? line : best);
      return {...peak, prominence: peak.mean / Math.max(0.012, baseline)};
    };
    const w = width, h = height, sealed = mode === "SEALED";
    const middleY1 = Math.floor(h * 0.30), middleY2 = Math.ceil(h * 0.70);
    const middleX1 = Math.floor(w * 0.28), middleX2 = Math.ceil(w * 0.72);
    // Sealed booster packs are often taller/narrower than raw cards; keep
    // four-sided evidence mandatory while widening ONLY those guide bands.
    const left = strongestLine(true, Math.ceil(w * 0.07), Math.floor(w * (sealed ? 0.39 : 0.31)), middleY1, middleY2);
    const right = strongestLine(true, Math.ceil(w * (sealed ? 0.61 : 0.69)), Math.floor(w * 0.93), middleY1, middleY2);
    const top = strongestLine(false, Math.ceil(h * 0.06), Math.floor(h * (sealed ? 0.36 : 0.30)), middleX1, middleX2);
    const bottom = strongestLine(false, Math.ceil(h * (sealed ? 0.64 : 0.70)), Math.floor(h * 0.94), middleX1, middleX2);
    const borders = [left, right, top, bottom];
    const widthRatio = (right.position - left.position) / w;
    const heightRatio = (bottom.position - top.position) / h;
    const centered = Math.abs((left.position + right.position) / 2 - w / 2) <= w * 0.12
      && Math.abs((top.position + bottom.position) / 2 - h / 2) <= h * 0.12;
    const rectangular = sealed
      ? (widthRatio >= 0.39 && widthRatio <= 0.92 && heightRatio >= 0.52 && heightRatio <= 0.93
         && Math.abs(widthRatio - heightRatio) <= 0.39)
      : (widthRatio >= 0.56 && widthRatio <= 0.91 && heightRatio >= 0.58 && heightRatio <= 0.92
         && Math.abs(widthRatio - heightRatio) <= 0.16);
    const fourEdges = borders.every(side => side.mean >= 0.105
      && side.support >= 0.54 && side.prominence >= 1.40);
    // Straight lines alone can still mistake an oval hand for a *narrow*
    // sealed pack. A true rectangular item's borders reach toward all four
    // corners; an ellipse's upper/lower outlines exist near the centre only.
    const edgeSpan = (vertical, position, from, through) => {
      let hits = 0;
      const count = Math.max(1, through - from + 1);
      for (let scan = from; scan <= through; scan += 1) {
        if (edge(position, scan, vertical) >= 0.105) hits += 1;
      }
      return hits / count;
    };
    const xSize = right.position - left.position;
    const ySize = bottom.position - top.position;
    const xInset = Math.max(3, Math.round(xSize * 0.12));
    const yInset = Math.max(4, Math.round(ySize * 0.12));
    const xQuarter = Math.max(xInset + 2, Math.round(xSize * 0.34));
    const yQuarter = Math.max(yInset + 3, Math.round(ySize * 0.34));
    const nearCorners = [
      edgeSpan(false, top.position, left.position + xInset, left.position + xQuarter),
      edgeSpan(false, top.position, right.position - xQuarter, right.position - xInset),
      edgeSpan(false, bottom.position, left.position + xInset, left.position + xQuarter),
      edgeSpan(false, bottom.position, right.position - xQuarter, right.position - xInset),
      edgeSpan(true, left.position, top.position + yInset, top.position + yQuarter),
      edgeSpan(true, left.position, bottom.position - yQuarter, bottom.position - yInset),
      edgeSpan(true, right.position, top.position + yInset, top.position + yQuarter),
      edgeSpan(true, right.position, bottom.position - yQuarter, bottom.position - yInset),
    ];
    const cornersSupported = nearCorners.every(support => support >= 0.48);
    // An oval can have high contrast at the four sampled 'corners' if its
    // bounding box was fit to its curved sides. Require that each chosen
    // BORDER actually remains in the SAME place from one end to the other.
    // A hand's curved silhouette drifts several pixels; a card/pack doesn't.
    const longitudinal = [
      edgeSpan(true, left.position, top.position + yInset, bottom.position - yInset),
      edgeSpan(true, right.position, top.position + yInset, bottom.position - yInset),
      edgeSpan(false, top.position, left.position + xInset, right.position - xInset),
      edgeSpan(false, bottom.position, left.position + xInset, right.position - xInset),
    ];
    const straightSides = longitudinal.every(support => support >= 0.72);
    // Hands and blank rectangular objects have smooth interiors. A printed
    // TCG card, graded slab or booster usually contains visible fine artwork
    // inside its outer edge. Confirm local print/detail rather than relying
    // on an isolated silhouette or the camera's overall image variation.
    const innerX1 = Math.ceil(left.position + xSize * 0.24);
    const innerX2 = Math.floor(right.position - xSize * 0.24);
    const innerY1 = Math.ceil(top.position + ySize * 0.20);
    const innerY2 = Math.floor(bottom.position - ySize * 0.20);
    let sum = 0, squared = 0, sampleCount = 0;
    for (let y = innerY1; y <= innerY2; y += 1) {
      for (let x = innerX1; x <= innerX2; x += 1) {
        const pixel = (y * w + x) * 4;
        const gray = pixels[pixel] * 0.299 + pixels[pixel + 1] * 0.587 + pixels[pixel + 2] * 0.114;
        sum += gray; squared += gray * gray; sampleCount += 1;
      }
    }
    const printDeviation = sampleCount
      ? Math.sqrt(Math.max(0, squared / sampleCount - (sum / sampleCount) ** 2)) / 255
      : 0;
    const printed = printDeviation >= 0.055;
    return {
      present: centered && rectangular && fourEdges && cornersSupported && straightSides && printed,
      box: {left: left.position, right: right.position, top: top.position, bottom: bottom.position},
      edgeConfidence: Math.min(...borders.map(side => side.support * side.prominence)),
    };
  };

  /* Photo checks on the phone, before a photo is sent. A blurry, glary, dark
     or skewed photo costs no server reading and the seller gets a plain
     retake hint; a card photographed at a slight angle is straightened.
     Thresholds are deliberately conservative: a false refusal costs the
     seller more than a borderline photo, which the server and the seller's
     own review still catch. The seller is never blocked: "Use anyway", and a
     few refusals of the same card in a row, always send the photo. */
  const PHOTO_CHECKS = Object.freeze({
    version: "pq5",
    analysisLongEdge: 400,      // every check runs on a copy at most this big
    outputLongEdge: 2800,       // never enlarged; 2800 lets a card filling ~90% of a 4K frame keep its pixels (2048 until 4 Dec 2026 evening)
    cardAspect: 63 / 88,        // standard trading card
    cardInset: 0.06,            // ignore the card's own outer border band
    guideInset: 0.08,           // no corners found: the guide area, inset
    uploadInset: 0.20,          // no corners found in an upload: its centre only
    // Brightness: luma 0-255 over the card area.
    darkMean: 40, darkP90: 85,
    brightMean: 232, brightP10: 205,
    // Blur 0 (sharp) to 1 (featureless), on the 400 px copy (see below).
    // Calibrated 4 Dec 2026 on the 109 kept photos with a capture record:
    // blur above 0.32 refused 18 of 19 photos the reader rated POOR, 0 of 20
    // GOOD and 1 of 25 whose number it read confidently (0.75 refused none).
    blurSpan: 9, blurLimit: 0.32,
    blurMinContrast: 12,        // a nearly plain card cannot be judged: pass
    // Glare: clipped, colourless pixels forming a solid patch.
    glareLuma: 248, glareChroma: 24,
    glareCell: 6, glareCellFill: 0.8,
    glareBandShare: 0.012,      // patch over the name or number band
    glareBodyShare: 0.06,       // patch anywhere else (artwork)
    glareSkipShare: 0.35,       // most of the card clipped: exposure, not a glare patch
    nameBand: 0.20, numberBand: 0.15,
    // Corners and straightening.
    edgeStep: 0.10, edgeInlierPx: 1.6, edgeInlierShare: 0.55, edgeMaxSlope: 0.6,
    sideSupport: 0.6, minCardArea: 0.25, aspectLow: 0.60, aspectHigh: 0.84,
    angledSideRatio: 0.72, angledCornerDegrees: 22,
    // Never block a seller: send anyway after this many refusals of one card
    // (live: one refusal per burst of frames, see burstFrames).
    autoRefusals: 6, manualRefusals: 2,
    // Small print (pq2). The score is read on the photo that is SENT, not on
    // the 400 px copy (fineDetailScore: 1 = pixel-sharp edges).
    detailTilesAcross: 24,      // tile = photo width / 24 (about 2 number heights)
    detailMinContrast: 40,      // a luma step smaller than this is not print
    detailMinPrintShare: 8,     // a tile needs 1/8 of its pixels on print to be judged
    detailMinTiles: 3,          // fewer judged tiles: cannot tell, pass
    detailTilePercentile: 0.75, // the sharper quarter of judged tiles speaks for the strip
    detailReferenceWidth: 750,  // detail = score x photo width / this (same blur on the card = same detail at any size)
    numberStrip: 0.12,          // bottom 12% of the card box: the printed number
    stripEdge: 0.02,            // ...kept this far off the box edge
    // PROVISIONAL limit, from synthetic number strips only (a 1.5 mm number
    // blurred by 0.3 mm on the card scores 0.24 to 0.27 and by 0.2 mm 0.33
    // to 0.36, at 540 to 1071 px photo widths; a sharp one 0.65 to 1.2).
    // NOT calibrated on real photos: run
    // backend/scripts/photo_sharpness_calibration.py on kept scan photos and
    // set the limit it prints before trusting NUMBER_UNREADABLE.
    // 4 Dec 2026 calibration: at 0.40 no GOOD or readable photo is refused
    // (0.55 refused 3 of 20 GOOD); blur does most of the work.
    numberDetailLimit: 0.40,
    // Smallest photo worth sending: short edge of the final crop, px.
    minShortEdge: 700,
    // Best frame, not first stable frame: frames scored once the card is still.
    burstFrames: 5, burstGapMs: 200,
    // Hold the phone further away: zoom where the camera offers it, else a
    // smaller guide cut from a larger stream (scanner-flow.css, 60%).
    farZoom: 2, farZoomMinRange: 1.5,
    minFrameRate: 15,           // 4K slower than this: 1080p instead
    tapFocusHoldMs: 2000,       // single-shot focus, then back to continuous
  });
  const PHOTO_HINTS = Object.freeze({
    BLURRY: "Too blurry — hold still.",
    GLARE: "Glare on the card — tilt it slightly away from the light.",
    TOO_DARK: "Too dark — move to better light.",
    TOO_BRIGHT: "Too bright — move out of direct light.",
    TOO_ANGLED: "Hold the phone flat above the card.",
    TOO_SMALL: "Camera is giving a small picture. Hold steady",
    NUMBER_UNREADABLE: "Hold the phone a little further away and keep it still",
  });
  // "Tap" is only said where this camera can focus on a tapped point.
  const TAP_FOCUS_HINT = "Too blurry — hold still or tap the card to focus.";
  /* Capture settings (plan 25 stage one). Defaults above; the server may
     change them (scan settings, TCG_CAPTURE_*) without a new page. */
  const CAPTURE = {blurLimit: PHOTO_CHECKS.blurLimit, numberDetailLimit: PHOTO_CHECKS.numberDetailLimit,
    outputLongEdge: PHOTO_CHECKS.outputLongEdge, jpegQuality: 0.92, stillLongEdge: 2560, anywayAfter: 2,
    // pq5 (5 Dec, lead-approved): with a measured number strip, the strip decides sharpness.
    // The whole-card blur score refused sharp cards (accepted photos scored 0.20-0.39, GOOD and
    // POOR overlapping, against a 0.32 limit); it now decides only when no strip is found.
    sharpNumberDetail: 0.40};
  const CAPTURE_LIMITS = {blur_limit: ["blurLimit", 0.1, 1], number_detail_limit: ["numberDetailLimit", 0, 2],
    output_long_edge: ["outputLongEdge", 1000, 3000], jpeg_quality: ["jpegQuality", 0.7, 0.98],
    still_long_edge: ["stillLongEdge", 1000, 4000], use_anyway_after: ["anywayAfter", 1, 6],
    sharp_number_detail: ["sharpNumberDetail", 0, 5]};
  const applyCaptureSettings = given => {
    if (!given || typeof given !== "object") return;
    for (const [field, [key, low, high]] of Object.entries(CAPTURE_LIMITS)) {
      const value = Number(given[field]);
      if (given[field] !== undefined && given[field] !== null && Number.isFinite(value) && value >= low && value <= high) CAPTURE[key] = value;
    }
  };
  const photoHint = (reason, tapFocus = false) => reason === "BLURRY" && tapFocus ? TAP_FOCUS_HINT : PHOTO_HINTS[reason] || "";
  const PHOTO_REASONS = Object.freeze(Object.keys(PHOTO_HINTS));
  const photoVerdict = (reason, metrics) => ({ok: !reason, reason: reason || null,
    hint: reason ? PHOTO_HINTS[reason] : "", metrics: {...metrics, reason: reason || null}});

  // Brightness, sharpness and glare of the card area of an RGBA buffer. `box`
  // is the card in buffer pixels (default: the whole buffer), `inset` the
  // share of each side ignored (border, background, guide edge).
  const assessCardPhoto = (pixels, width, height, {box = null, inset = PHOTO_CHECKS.cardInset} = {}) => {
    const C = PHOTO_CHECKS;
    if (!pixels || width < 16 || height < 16 || pixels.length < width * height * 4) return photoVerdict(null, {});
    const area = box || {left: 0, top: 0, right: width, bottom: height};
    const boxWidth = area.right - area.left, boxHeight = area.bottom - area.top;
    const x1 = Math.max(0, Math.round(area.left + boxWidth * inset));
    const x2 = Math.min(width, Math.round(area.right - boxWidth * inset));
    const y1 = Math.max(0, Math.round(area.top + boxHeight * inset));
    const y2 = Math.min(height, Math.round(area.bottom - boxHeight * inset));
    const w = x2 - x1, h = y2 - y1;
    if (w < 12 || h < 12) return photoVerdict(null, {});
    const luma = new Float32Array(w * h);
    const histogram = new Uint32Array(256);
    const blown = new Uint8Array(w * h);
    let total = 0, clipped = 0;
    for (let y = 0; y < h; y += 1) {
      for (let x = 0; x < w; x += 1) {
        const index = ((y + y1) * width + x + x1) * 4;
        const r = pixels[index], g = pixels[index + 1], b = pixels[index + 2];
        const value = r * 0.299 + g * 0.587 + b * 0.114;
        luma[y * w + x] = value; total += value;
        histogram[Math.min(255, Math.round(value))] += 1;
        if (value >= C.glareLuma && Math.max(r, g, b) - Math.min(r, g, b) <= C.glareChroma) { blown[y * w + x] = 1; clipped += 1; }
      }
    }
    const count = w * h, mean = total / count;
    const percentile = share => {
      let seen = 0;
      for (let value = 0; value < 256; value += 1) { seen += histogram[value]; if (seen >= count * share) return value; }
      return 255;
    };
    const p10 = percentile(0.10), p90 = percentile(0.90);
    // Blur (Crete et al. 2007): how much of the neighbour-to-neighbour
    // variation survives a further 9-pixel blur. A sharp photo loses most of
    // it (low score); an already-blurred one barely changes (high score).
    // Scored across and down; the worse direction counts (motion blur).
    let blur = 0;
    const span = C.blurSpan, half = span >> 1;
    for (const vertical of [false, true]) {
      let variation = 0, kept = 0;
      const lines = vertical ? w : h, length = vertical ? h : w, stride = vertical ? w : 1;
      const smooth = new Float32Array(length);
      for (let line = 0; line < lines; line += 1) {
        const base = vertical ? line : line * w;
        let sum = 0;
        for (let k = -half; k <= half; k += 1) sum += luma[base + Math.min(length - 1, Math.max(0, k)) * stride];
        for (let k = 0; k < length; k += 1) {
          smooth[k] = sum / span;
          sum += luma[base + Math.min(length - 1, k + half + 1) * stride] - luma[base + Math.max(0, k - half) * stride];
        }
        for (let k = 1; k < length; k += 1) {
          const original = Math.abs(luma[base + k * stride] - luma[base + (k - 1) * stride]);
          const blurred = Math.abs(smooth[k] - smooth[k - 1]);
          variation += original; kept += Math.max(0, original - blurred);
        }
      }
      if (variation > 0) blur = Math.max(blur, (variation - kept) / variation);
    }
    const contrast = Math.sqrt(Math.max(0, (() => {
      let squares = 0; for (let k = 0; k < count; k += 1) squares += (luma[k] - mean) ** 2; return squares / count;
    })()));
    // Glare: cells that are almost entirely clipped, joined into patches.
    // Holo sparkle is spread thinly and never fills a cell.
    const cell = C.glareCell, columns = Math.floor(w / cell), rows = Math.floor(h / cell);
    const solid = new Uint8Array(columns * rows);
    for (let row = 0; row < rows; row += 1) {
      for (let column = 0; column < columns; column += 1) {
        let hits = 0;
        for (let y = row * cell; y < (row + 1) * cell; y += 1) {
          for (let x = column * cell; x < (column + 1) * cell; x += 1) hits += blown[y * w + x];
        }
        if (hits >= cell * cell * C.glareCellFill) solid[row * columns + column] = 1;
      }
    }
    const nameRows = rows * C.nameBand, numberRows = rows * (1 - C.numberBand);
    let glareBand = 0, glareBody = 0;
    const cells = Math.max(1, columns * rows), stack = [];
    for (let start = 0; start < solid.length; start += 1) {
      if (solid[start] !== 1) continue;
      let size = 0, inBand = 0;
      solid[start] = 2; stack.push(start);
      while (stack.length) {
        const at = stack.pop(), row = Math.floor(at / columns), column = at % columns;
        size += 1;
        if (row < nameRows || row >= numberRows) inBand += 1;
        for (const next of [column > 0 ? at - 1 : -1, column < columns - 1 ? at + 1 : -1,
          row > 0 ? at - columns : -1, row < rows - 1 ? at + columns : -1]) {
          if (next >= 0 && solid[next] === 1) { solid[next] = 2; stack.push(next); }
        }
      }
      glareBand = Math.max(glareBand, inBand / cells);
      glareBody = Math.max(glareBody, size / cells);
    }
    const metrics = {brightness: mean, p10, p90, blur, contrast, glare: glareBand, glare_body: glareBody};
    if (mean <= C.darkMean && p90 <= C.darkP90) return photoVerdict("TOO_DARK", metrics);
    if (mean >= C.brightMean && p10 >= C.brightP10) return photoVerdict("TOO_BRIGHT", metrics);
    if (contrast >= C.blurMinContrast && blur > CAPTURE.blurLimit) return photoVerdict("BLURRY", metrics);
    if (clipped / count < C.glareSkipShare && (glareBand >= C.glareBandShare || glareBody >= C.glareBodyShare)) {
      return photoVerdict("GLARE", metrics);
    }
    return photoVerdict(null, metrics);
  };

  /* How sharp the small print in `rect` is, 0 (smeared) to 1 (pixel-sharp),
     or null when the area holds nothing to judge. `image` is {data, width,
     height} (RGBA) at the resolution that is sent; `rect` is {x, y, w, h} in
     its pixels. At every pixel that sits on print (the luma range within a
     quarter-tile either side is a real step), the step one pixel either
     side is compared with that range: on a sharp edge the whole step
     happens between neighbouring pixels, on a blurred one only a fraction.
     Contrast, brightness and how much print there is cancel out. A tile is
     as sharp as its sharpest edge pixels, the sharper quarter of tiles
     speaks for the strip (print is all in one plane; smooth artwork says
     nothing), and across and down are judged apart with the worse one
     counting (hand shake blurs one way only). Integer maths, mirrored in
     backend/scripts/photo_sharpness_calibration.py. */
  const fineDetailScore = (image, rect) => {
    const C = PHOTO_CHECKS, data = image?.data, width = image?.width | 0, height = image?.height | 0;
    if (!data || width < 16 || height < 16 || data.length < width * height * 4 || !rect) return null;
    const x0 = Math.max(0, Math.round(rect.x)), y0 = Math.max(0, Math.round(rect.y));
    const x1 = Math.min(width, Math.round(rect.x + rect.w)), y1 = Math.min(height, Math.round(rect.y + rect.h));
    const tile = Math.max(12, Math.round(width / C.detailTilesAcross)), lag = Math.max(2, Math.round(tile / 4));
    const w = x1 - x0, h = y1 - y0, columns = Math.floor(w / tile), rows = Math.floor(h / tile);
    if (columns < 1 || rows < 1) return null;
    const luma = new Uint8Array(w * h);
    for (let y = 0; y < h; y += 1) for (let x = 0; x < w; x += 1) {
      const at = ((y0 + y) * width + x0 + x) * 4;
      luma[y * w + x] = (data[at] * 77 + data[at + 1] * 150 + data[at + 2] * 29) >> 8;
    }
    const BINS = 65, tiles = columns * rows, longest = Math.max(w, h);
    const line = new Uint8Array(longest), range = new Uint8Array(longest), queueHigh = new Int32Array(longest), queueLow = new Int32Array(longest);
    // Luma range within `lag` either side of each position of line[0..n).
    const spread = n => {
      let highHead = 0, highTail = 0, lowHead = 0, lowTail = 0;
      for (let edge = 0, centre = -lag; centre < n; edge += 1, centre += 1) {
        if (edge < n) {
          while (highTail > highHead && line[queueHigh[highTail - 1]] <= line[edge]) highTail -= 1;
          queueHigh[highTail++] = edge;
          while (lowTail > lowHead && line[queueLow[lowTail - 1]] >= line[edge]) lowTail -= 1;
          queueLow[lowTail++] = edge;
        }
        if (centre < 0) continue;
        while (queueHigh[highHead] < centre - lag) highHead += 1;
        while (queueLow[lowHead] < centre - lag) lowHead += 1;
        range[centre] = line[queueHigh[highHead]] - line[queueLow[lowHead]];
      }
    };
    let worst = null;
    for (let direction = 0; direction < 2; direction += 1) {
      const histogram = new Uint32Array(tiles * BINS), onPrint = new Uint32Array(tiles);
      const lines = direction ? w : h, n = direction ? h : w;
      for (let index = 0; index < lines; index += 1) {
        for (let along = 0; along < n; along += 1) line[along] = direction ? luma[along * w + index] : luma[index * w + along];
        spread(n);
        for (let along = 1; along < n - 1; along += 1) {
          if (range[along] < C.detailMinContrast) continue;
          const column = Math.floor((direction ? index : along) / tile), row = Math.floor((direction ? along : index) / tile);
          if (column >= columns || row >= rows) continue;
          const at = row * columns + column;
          histogram[at * BINS + Math.floor(Math.abs(line[along + 1] - line[along - 1]) * 64 / range[along])] += 1;
          onPrint[at] += 1;
        }
      }
      const scores = [];
      for (let at = 0; at < tiles; at += 1) {
        const count = onPrint[at];
        if (count * C.detailMinPrintShare < tile * tile) continue;
        // The sharpest 1 in 2·lag of the pixels on print: the middle of its edges.
        const need = count - Math.floor(count / (2 * lag));
        let bin = 0;
        for (let seen = 0; bin < BINS; bin += 1) { seen += histogram[at * BINS + bin]; if (seen >= need) break; }
        scores.push(Math.min(64, bin) / 64);
      }
      if (scores.length < C.detailMinTiles) continue;
      scores.sort((left, right) => left - right);
      const value = scores[Math.floor(C.detailTilePercentile * (scores.length - 1))];
      worst = worst === null ? value : Math.min(worst, value);
    }
    return worst;
  };
  // The number strip and the name band of a card box {x, y, w, h}.
  const detailRects = box => {
    const C = PHOTO_CHECKS, x = box.x + box.w * 0.04, w = box.w * 0.92;
    return {
      number: {x, w, y: box.y + box.h * (1 - C.numberStrip - C.stripEdge), h: box.h * C.numberStrip},
      name: {x, w, y: box.y + box.h * C.stripEdge, h: box.h * (C.nameBand - C.stripEdge)},
    };
  };
  // Screen pixels per camera pixel: object-fit cover fills the view, contain shows the whole frame.
  const videoScaleOf = video => {
    const viewport = video.getBoundingClientRect();
    let fit = "cover";
    try { fit = globalThis.getComputedStyle?.(video)?.objectFit || "cover"; } catch (_) { /* not an element */ }
    return (fit === "contain" ? Math.min : Math.max)(viewport.width / video.videoWidth, viewport.height / video.videoHeight);
  };

  /* Height in pixels of the printed text line in a strip (the collector
     number's line in the number strip). Rows are counted as print where many
     pixels have a sharp luma step; bands of such rows are text lines. The
     tallest band that is still a line of text (not artwork filling the strip)
     is the measure. Null when no line can be told apart. Scan test 4 Dec: the
     record used to estimate 1.6% of the photo height, so every scan said 33. */
  const numberTextHeight = (image, rect) => {
    const C = PHOTO_CHECKS, data = image?.data, width = image?.width | 0, height = image?.height | 0;
    if (!data || width < 16 || height < 8 || data.length < width * height * 4 || !rect) return null;
    const x0 = Math.max(1, Math.round(rect.x)), x1 = Math.min(width - 1, Math.round(rect.x + rect.w));
    const y0 = Math.max(0, Math.round(rect.y)), y1 = Math.min(height, Math.round(rect.y + rect.h));
    if (x1 - x0 < 16 || y1 - y0 < 8) return null;
    const luma = at => (data[at] * 77 + data[at + 1] * 150 + data[at + 2] * 29) >> 8;
    const counts = [];
    for (let y = y0; y < y1; y += 1) {
      let count = 0;
      for (let x = x0; x < x1; x += 1) {
        const at = (y * width + x) * 4;
        if (Math.abs(luma(at + 4) - luma(at - 4)) >= C.detailMinContrast) count += 1;
      }
      counts.push(count);
    }
    const peak = Math.max(...counts);
    if (peak < 4) return null;
    const bands = [];
    let start = -1, gap = 0;
    counts.forEach((count, index) => {
      if (count >= peak * 0.4) { if (start < 0) start = index; gap = 0; }
      else if (start >= 0 && ++gap > 2) { bands.push(index - gap + 1 - start); start = -1; gap = 0; }
    });
    if (start >= 0) bands.push(counts.length - gap - start);
    const lines = bands.filter(rows => rows >= 4 && rows <= (y1 - y0) * 0.6);
    return lines.length ? Math.max(...lines) : null;
  };
  // Score x photo width: the same blur on the card reads the same at any photo size.
  const cardDetail = (score, cardWidth) => score === null || score === undefined ? null
    : score * cardWidth / PHOTO_CHECKS.detailReferenceWidth;
  // The sharpest shot that passed its checks; when none passed, the sharpest.
  /* 7 Dec 2026 (Fable step C): sharpness as the benchmark measured it (CAPTURE_MEASURES): the variance
     of the 4-neighbour Laplacian of the grey image, the region drawn at 1000 px on its long edge. */
  const laplacianVariance = (rgba, width, height) => {
    if (!rgba || width < 3 || height < 3) return null;
    const grey = new Float32Array(width * height);
    for (let index = 0; index < grey.length; index += 1) {
      const pixel = index * 4;
      grey[index] = rgba[pixel] * 0.299 + rgba[pixel + 1] * 0.587 + rgba[pixel + 2] * 0.114;
    }
    let sum = 0, squared = 0, count = 0;
    for (let y = 1; y < height - 1; y += 1) {
      for (let x = 1; x < width - 1; x += 1) {
        const at = y * width + x;
        const value = grey[at - 1] + grey[at + 1] + grey[at - width] + grey[at + width] - 4 * grey[at];
        sum += value; squared += value * value; count += 1;
      }
    }
    return count ? squared / count - (sum / count) ** 2 : null;
  };
  const GATE_CUES = {READY: "Ready · hold still", HOLD_STEADY: "Hold steady", MOVE_BACK: "Move back a little",
    MOVE_CLOSER: "Move closer"};
  // One cue at a time: overfilled, clearly underfilled, then not sharp; otherwise ready. Sharp is
  // RELATIVE (Fable, 7 Dec): this frame's number band within gate.relative of the sharpest of the last
  // gate.window preview frames (``best``); absolute floors only when set (> 0, from the trial).
  const gateCue = (reading, gate, best = null) => {
    if (!reading || !gate) return null;
    if (typeof reading.fill === "number" && reading.fill > gate.fill_max) return "MOVE_BACK";
    if (typeof reading.fill === "number" && reading.fill < gate.fill_min) return "MOVE_CLOSER";
    if (gate.bottom_min > 0 && typeof reading.sharp_bottom === "number" && reading.sharp_bottom < gate.bottom_min) return "HOLD_STEADY";
    if (gate.guide_min > 0 && typeof reading.sharp_guide === "number" && reading.sharp_guide < gate.guide_min) return "HOLD_STEADY";
    if (typeof best === "number" && best > 0 && typeof reading.sharp_bottom === "number"
      && reading.sharp_bottom < best * gate.relative) return "HOLD_STEADY";
    return "READY";
  };
  const gateSettings = value => {
    if (!value || typeof value !== "object") return null;
    const number = (key, low, high) => Number.isFinite(Number(value[key])) && Number(value[key]) >= low
      && Number(value[key]) <= high ? Number(value[key]) : null;
    const gate = {bottom_min: number("bottom_min", 0, 100000), guide_min: number("guide_min", 0, 100000),
      fill_max: number("fill_max", 0.5, 3), fill_min: number("fill_min", 0.1, 1.5),
      ready_ms: number("ready_ms", 0, 10000), auto_anyway_ms: number("auto_anyway_ms", 500, 60000),
      relative: number("relative", 0.5, 1), window: number("window", 2, 20), zoom: number("zoom", 1, 4)};
    if (!Object.values(gate).every(v => v !== null)) return null;
    gate.lens = ["default", "virtual", "wide"].includes(value.lens) ? value.lens : "default";
    return gate;
  };

  const pickBestShot = shots => {
    const detail = shot => typeof shot?.quality?.metrics?.number_detail === "number" ? shot.quality.metrics.number_detail : -1;
    let best = null;
    for (const shot of shots || []) {
      if (!shot) continue;
      if (!best || (shot.quality.ok && !best.quality.ok)
        || (shot.quality.ok === best.quality.ok && detail(shot) > detail(best))) best = shot;
    }
    return best;
  };

  // Our own coarse device word; the user agent itself is never recorded.
  const deviceClass = (agent = navigator.userAgent || "", touchPoints = navigator.maxTouchPoints || 0) => (
    /iPhone|iPad|iPod/.test(agent) || (/Macintosh/.test(agent) && touchPoints > 1) ? "IPHONE"
      : /Android/.test(agent) ? "ANDROID" : "DESKTOP");
  // What the camera says it is giving and can do: numbers and our own codes.
  /* 7 Dec 2026: which back camera the browser gave us, as a class only (never the label or deviceId).
     WebKit names them "Back Camera", "Back Ultra Wide Camera", "Back Telephoto Camera", "Back Dual
     Camera", "Back Dual Wide Camera", "Back Triple Camera"; the virtual (Dual/Triple) ones switch lens
     by themselves, and on them zoom 1 is the widest lens. */
  const lensClass = label => {
    const text = String(label || "");
    if (!text) return undefined;
    if (/triple/i.test(text)) return "TRIPLE";
    if (/dual wide/i.test(text)) return "DUAL_WIDE";
    if (/dual/i.test(text)) return "DUAL";
    if (/ultra ?wide/i.test(text)) return "ULTRA_WIDE";
    if (/telephoto/i.test(text)) return "TELEPHOTO";
    if (/^back camera$/i.test(text.trim())) return "WIDE";
    return "OTHER";
  };
  const describeCamera = (track, device) => {
    let settings = {}, capabilities = {};
    try { settings = track?.getSettings?.() || {}; } catch (_) { /* Optional. */ }
    try { capabilities = track?.getCapabilities?.() || {}; } catch (_) { /* Optional. */ }
    const number = value => typeof value === "number" && Number.isFinite(value) ? value : undefined;
    const info = {
      camera_width: number(settings.width), camera_height: number(settings.height), frame_rate: number(settings.frameRate),
      focus_mode: ["continuous", "single-shot", "manual", "none"].includes(settings.focusMode) ? settings.focusMode : undefined,
      focus_distance: number(settings.focusDistance),
      focus_distance_min: number(capabilities.focusDistance?.min), focus_distance_max: number(capabilities.focusDistance?.max),
      zoom: number(settings.zoom), zoom_max: number(capabilities.zoom?.max), device_class: device,
      zoom_min: number(capabilities.zoom?.min), camera_lens: lensClass(track?.label),
    };
    Object.keys(info).forEach(key => info[key] === undefined && delete info[key]);
    return {info, settings, capabilities};
  };

  // The card's four corners in an RGBA buffer: the outermost strong edge on
  // each side, sampled along the middle half and fitted to a straight line
  // that must agree with most samples. Null unless confident.
  const findCardCorners = (pixels, width, height) => {
    const C = PHOTO_CHECKS;
    if (!pixels || width < 40 || height < 40 || pixels.length < width * height * 4) return null;
    const difference = (left, right) => (Math.abs(pixels[left] - pixels[right])
      + Math.abs(pixels[left + 1] - pixels[right + 1]) + Math.abs(pixels[left + 2] - pixels[right + 2])) / 765;
    // Strength of an edge crossing `across` at position p on line t.
    const strength = (vertical, p, t) => vertical
      ? difference((t * width + p - 2) * 4, (t * width + p + 2) * 4)
      : difference(((p - 2) * width + t) * 4, ((p + 2) * width + t) * 4);
    const side = (vertical, outerLow) => {
      const along = vertical ? height : width, across = vertical ? width : height;
      const lo = outerLow ? 2 : Math.ceil(across * 0.55), hi = outerLow ? Math.floor(across * 0.45) : across - 3;
      const points = []; let sampled = 0;
      const values = new Float32Array(hi - lo + 1);
      for (let t = Math.floor(along * 0.25); t <= Math.ceil(along * 0.75); t += 2) {
        sampled += 1;
        let peak = 0;
        for (let p = lo; p <= hi; p += 1) { values[p - lo] = strength(vertical, p, t); peak = Math.max(peak, values[p - lo]); }
        const threshold = Math.max(C.edgeStep, peak * 0.25);
        const direction = outerLow ? 1 : -1;
        let k = outerLow ? 0 : hi - lo;
        while (k >= 0 && k <= hi - lo && values[k] < threshold) k += direction;
        // Some background must show outside the edge; a hit at the very
        // start of the band is texture or noise, not a card's outline.
        if (k < 0 || k > hi - lo || (outerLow ? k : hi - lo - k) < 2) continue;
        // The edge's response is a short run of strong positions: take its
        // weighted centre (an edge between pixels e-1 and e reads e - 0.5).
        let weight = 0, sum = 0;
        for (let run = 0; run < 5 && k >= 0 && k <= hi - lo && values[k] >= threshold; run += 1, k += direction) {
          weight += values[k]; sum += values[k] * (lo + k);
        }
        // Pixel units: index i covers [i, i + 1).
        points.push({t: t + 0.5, p: sum / weight + 0.5});
      }
      return fitEdgeLine(points, sampled);
    };
    const fitEdgeLine = (points, sampled) => {
      const n = points.length, needed = Math.max(8, sampled * C.edgeInlierShare);
      if (n < needed) return null;
      let best = null;
      for (let i = 0; i < n; i += 1) {
        for (const offset of [Math.floor(n / 3), Math.floor(n / 2)]) {
          const a = points[i], b = points[(i + offset) % n];
          if (a.t === b.t) continue;
          const slope = (b.p - a.p) / (b.t - a.t);
          if (Math.abs(slope) > C.edgeMaxSlope) continue;
          const intercept = a.p - slope * a.t;
          let inliers = 0;
          for (const point of points) if (Math.abs(point.p - (slope * point.t + intercept)) <= C.edgeInlierPx) inliers += 1;
          if (!best || inliers > best.inliers) best = {slope, intercept, inliers};
        }
      }
      if (!best || best.inliers < needed) return null;
      let st = 0, sp = 0, stt = 0, stp = 0, m = 0;
      for (const point of points) {
        if (Math.abs(point.p - (best.slope * point.t + best.intercept)) > C.edgeInlierPx) continue;
        st += point.t; sp += point.p; stt += point.t * point.t; stp += point.t * point.p; m += 1;
      }
      const denominator = m * stt - st * st;
      if (!denominator) return null;
      const slope = (m * stp - st * sp) / denominator;
      return {slope, intercept: (sp - slope * st) / m, share: best.inliers / sampled};
    };
    const left = side(true, true), right = side(true, false), top = side(false, true), bottom = side(false, false);
    if (!left || !right || !top || !bottom) return null;
    // Vertical sides: x = slope*y + intercept. Horizontal: y = slope*x + intercept.
    const meet = (upright, level) => {
      const denominator = 1 - upright.slope * level.slope;
      if (Math.abs(denominator) < 1e-6) return null;
      const x = (upright.slope * level.intercept + upright.intercept) / denominator;
      return {x, y: level.slope * x + level.intercept};
    };
    const corners = [meet(left, top), meet(right, top), meet(right, bottom), meet(left, bottom)];
    if (corners.some(corner => !corner || corner.x < -1 || corner.y < -1 || corner.x > width || corner.y > height)) return null;
    let doubled = 0, turn = 0;
    for (let index = 0; index < 4; index += 1) {
      const a = corners[index], b = corners[(index + 1) % 4], c = corners[(index + 2) % 4];
      doubled += a.x * b.y - b.x * a.y;
      const cross = (b.x - a.x) * (c.y - b.y) - (b.y - a.y) * (c.x - b.x);
      if (turn && Math.sign(cross) !== turn) return null;
      turn = Math.sign(cross) || turn;
    }
    if (Math.abs(doubled) / 2 < C.minCardArea * width * height) return null;
    // Every fitted side must really be an edge from corner to corner.
    const supported = (a, b, vertical) => {
      let hits = 0, samples = 0;
      for (let step = 0.08; step <= 0.921; step += 0.03) {
        const x = Math.floor(a.x + (b.x - a.x) * step), y = Math.floor(a.y + (b.y - a.y) * step);
        samples += 1;
        let strongest = 0;
        for (let shift = -1; shift <= 1; shift += 1) {
          const p = vertical ? x + shift : y + shift, t = vertical ? y : x;
          const limit = vertical ? width : height;
          if (p >= 2 && p < limit - 2 && t >= 0 && t < (vertical ? height : width)) strongest = Math.max(strongest, strength(vertical, p, t));
        }
        if (strongest >= C.edgeStep * 0.8) hits += 1;
      }
      return hits / samples;
    };
    const [tl, tr, br, bl] = corners;
    const support = Math.min(supported(tl, bl, true), supported(tr, br, true),
      supported(tl, tr, false), supported(bl, br, false));
    if (support < C.sideSupport) return null;
    const length = (a, b) => Math.hypot(b.x - a.x, b.y - a.y);
    const topLength = length(tl, tr), bottomLength = length(bl, br);
    const leftLength = length(tl, bl), rightLength = length(tr, br);
    let cornerDegrees = 0;
    for (let index = 0; index < 4; index += 1) {
      const previous = corners[(index + 3) % 4], at = corners[index], next = corners[(index + 1) % 4];
      const ax = previous.x - at.x, ay = previous.y - at.y, bx = next.x - at.x, by = next.y - at.y;
      const angle = Math.acos(Math.max(-1, Math.min(1, (ax * bx + ay * by) / (Math.hypot(ax, ay) * Math.hypot(bx, by))))) * 180 / Math.PI;
      cornerDegrees = Math.max(cornerDegrees, Math.abs(angle - 90));
    }
    return {
      corners, support, cornerDegrees,
      sideRatio: Math.min(topLength / bottomLength, bottomLength / topLength, leftLength / rightLength, rightLength / leftLength),
      aspect: ((topLength + bottomLength) / 2) / ((leftLength + rightLength) / 2),
      height: Math.max(leftLength, rightLength),
      confidence: Math.min(left.share, right.share, top.share, bottom.share, support),
    };
  };
  // Found corners → straighten, refuse as too angled, or leave unchanged.
  const cardGeometry = found => {
    const C = PHOTO_CHECKS;
    if (!found) return {straighten: false, angled: false};
    const angled = found.sideRatio < C.angledSideRatio || found.cornerDegrees > C.angledCornerDegrees;
    return {angled, straighten: !angled && found.aspect >= C.aspectLow && found.aspect <= C.aspectHigh};
  };

  // Perspective map from the unit square onto a quad [tl, tr, br, bl].
  const quadHomography = corners => {
    const [p0, p1, p2, p3] = corners;
    const dx1 = p1.x - p2.x, dx2 = p3.x - p2.x, dx3 = p0.x - p1.x + p2.x - p3.x;
    const dy1 = p1.y - p2.y, dy2 = p3.y - p2.y, dy3 = p0.y - p1.y + p2.y - p3.y;
    const denominator = dx1 * dy2 - dx2 * dy1;
    if (!denominator) return null;
    const g = (dx3 * dy2 - dx2 * dy3) / denominator, h = (dx1 * dy3 - dx3 * dy1) / denominator;
    return [p1.x - p0.x + g * p1.x, p3.x - p0.x + h * p3.x, p0.x,
      p1.y - p0.y + g * p1.y, p3.y - p0.y + h * p3.y, p0.y, g, h];
  };
  // Flat, upright card (outWidth x outHeight) from the quad in `pixels`,
  // with bilinear sampling. Corner coordinates are in pixel units (0..width).
  const warpCard = (pixels, width, height, corners, outWidth, outHeight) => {
    const H = quadHomography(corners);
    if (!H) return null;
    const [a, b, c, d, e, f, g, h] = H;
    const out = new Uint8ClampedArray(outWidth * outHeight * 4);
    const maxX = width - 1, maxY = height - 1;
    for (let j = 0; j < outHeight; j += 1) {
      const v = (j + 0.5) / outHeight;
      for (let i = 0; i < outWidth; i += 1) {
        const u = (i + 0.5) / outWidth, scale = 1 / (g * u + h * v + 1);
        const sx = Math.max(0, Math.min(maxX, (a * u + b * v + c) * scale - 0.5));
        const sy = Math.max(0, Math.min(maxY, (d * u + e * v + f) * scale - 0.5));
        const x0 = sx | 0, y0 = sy | 0, x1 = Math.min(maxX, x0 + 1), y1 = Math.min(maxY, y0 + 1);
        const tx = sx - x0, ty = sy - y0;
        const i00 = (y0 * width + x0) * 4, i10 = (y0 * width + x1) * 4;
        const i01 = (y1 * width + x0) * 4, i11 = (y1 * width + x1) * 4;
        const o = (j * outWidth + i) * 4;
        for (let channel = 0; channel < 3; channel += 1) {
          const top = pixels[i00 + channel] + (pixels[i10 + channel] - pixels[i00 + channel]) * tx;
          const bottom = pixels[i01 + channel] + (pixels[i11 + channel] - pixels[i01 + channel]) * tx;
          out[o + channel] = top + (bottom - top) * ty;
        }
        out[o + 3] = 255;
      }
    }
    return out;
  };

  // Check, and where safe straighten, one capture. `rect` is today's crop
  // in source pixels. Returns {quality, straightened, photo()}; photo()
  // gives today's JPEG unchanged unless the card was straightened. Only raw
  // cards are checked: slabs, sealed products and books keep today's photo.
  // `live` marks a camera frame (not an upload): only those can be too small.
  // `cardSeen`: the live presence check saw a card in the guide. The small
  // print is only refused on a card (corners found, or seen in the guide):
  // Auto mode also takes books and other items with no number strip.
  const prepareCardShot = (source, rect, {mode = "RAW", upload = false, live = false, cardSeen = false,
    longEdge = CAPTURE.outputLongEdge} = {}) => {
    const C = PHOTO_CHECKS;
    const canvasOf = (width, height) => {
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(width)); canvas.height = Math.max(1, Math.round(height));
      return canvas;
    };
    const scale = Math.min(1, longEdge / Math.max(rect.sw, rect.sh));
    const plain = canvasOf(rect.sw * scale, rect.sh * scale);
    const plainContext = plain.getContext("2d", {alpha: false, willReadFrequently: true});
    if (!plainContext) throw new Error("Capture unavailable. Choose a photo below.");
    plainContext.drawImage(source, rect.sx, rect.sy, rect.sw, rect.sh, 0, 0, plain.width, plain.height);
    const sourceWidth = source.videoWidth || source.naturalWidth || source.width;
    const sourceHeight = source.videoHeight || source.naturalHeight || source.height;
    const shot = {quality: photoVerdict(null, {}), straightened: false, checked: false,
      camera: {width: Math.round(sourceWidth) || 0, height: Math.round(sourceHeight) || 0},
      // The guide crop at the camera's own resolution, before any downscale (plan 25).
      crop: {width: Math.round(rect.sw) || 0, height: Math.round(rect.sh) || 0}, capturePath: "VIDEO_FRAME",
      photo: () => plain.toDataURL("image/jpeg", CAPTURE.jpegQuality)};
    if (mode !== "RAW") return shot;
    try {
      // A narrow margin around the guide, so a card's corners are in view.
      const xMargin = upload ? 0 : rect.sw * 0.11, yMargin = upload ? 0 : rect.sh * 0.11;
      const fx = Math.max(0, rect.sx - xMargin), fy = Math.max(0, rect.sy - yMargin);
      const fw = Math.min(sourceWidth - fx, rect.sw + 2 * xMargin), fh = Math.min(sourceHeight - fy, rect.sh + 2 * yMargin);
      if (!(fw > 0 && fh > 0)) return shot;
      const frame = canvasOf(fw * scale, fh * scale);
      const frameContext = frame.getContext("2d", {alpha: false, willReadFrequently: true});
      if (!frameContext) return shot;
      frameContext.drawImage(source, fx, fy, fw, fh, 0, 0, frame.width, frame.height);
      const reduce = Math.min(1, C.analysisLongEdge / Math.max(frame.width, frame.height));
      const analysis = canvasOf(frame.width * reduce, frame.height * reduce);
      const analysisContext = analysis.getContext("2d", {alpha: false, willReadFrequently: true});
      if (!analysisContext) return shot;
      analysisContext.imageSmoothingQuality = "high";
      analysisContext.drawImage(frame, 0, 0, analysis.width, analysis.height);
      const aw = analysis.width, ah = analysis.height;
      const pixels = analysisContext.getImageData(0, 0, aw, ah).data;
      const found = findCardCorners(pixels, aw, ah);
      const geometry = cardGeometry(found);
      let quality;
      if (geometry.straighten) {
        const cardHeight = Math.max(40, Math.round(found.height));
        const cardWidth = Math.round(cardHeight * C.cardAspect);
        quality = assessCardPhoto(warpCard(pixels, aw, ah, found.corners, cardWidth, cardHeight), cardWidth, cardHeight);
      } else {
        const k = aw / fw;
        quality = assessCardPhoto(pixels, aw, ah, {inset: upload ? C.uploadInset : C.guideInset, box: {
          left: (rect.sx - fx) * k, top: (rect.sy - fy) * k,
          right: (rect.sx - fx + rect.sw) * k, bottom: (rect.sy - fy + rect.sh) * k}});
      }
      // 7 Dec 2026 (Fable step B, logging only): how big the card is in the guide and how tilted it is.
      const cardShape = found ? (() => {
        const xs = found.corners.map(corner => corner.x), [, , br, bl] = found.corners;
        const guideWidth = rect.sw * (aw / fw);
        return {card_width_share: guideWidth > 0 ? (Math.max(...xs) - Math.min(...xs)) / guideWidth : undefined,
          tilt_degrees: Math.abs(Math.atan2(br.y - bl.y, br.x - bl.x) * 180 / Math.PI)};
      })() : {};
      const metrics = {...quality.metrics, corners_found: Boolean(found),
        ...(found ? {side_ratio: found.sideRatio, corner_degrees: found.cornerDegrees, ...cardShape} : {})};
      // The photo as it will be sent, and the card's box inside today's crop.
      let box = upload ? null : {x: 0, y: 0, w: plain.width, h: plain.height};
      shot.size = {width: plain.width, height: plain.height};
      if (geometry.straighten) {
        const k = frame.width / aw, outHeight = Math.min(longEdge, Math.round(found.height * k));
        shot.size = {width: Math.round(outHeight * C.cardAspect), height: outHeight};
        const toPlain = corner => ({x: (corner.x / aw * fw + fx - rect.sx) * scale, y: (corner.y / ah * fh + fy - rect.sy) * scale});
        const points = found.corners.map(toPlain), xs = points.map(point => point.x), ys = points.map(point => point.y);
        const left = Math.max(0, Math.min(...xs)), top = Math.max(0, Math.min(...ys));
        box = {x: left, y: top, w: Math.min(plain.width, Math.max(...xs)) - left, h: Math.min(plain.height, Math.max(...ys)) - top};
      }
      // Small print, read at the size that is sent (the 400 px copy cannot see it).
      if (box && box.w >= 16 && box.h >= 16) {
        const strips = detailRects(box);
        for (const [key, strip] of [["number_detail", strips.number], ["name_detail", strips.name]]) {
          const top = Math.max(0, Math.round(strip.y)), bottom = Math.min(plain.height, Math.round(strip.y + strip.h));
          if (bottom - top < 12) continue;
          const band = plainContext.getImageData(0, top, plain.width, bottom - top);
          const detail = cardDetail(fineDetailScore({data: band.data, width: plain.width, height: bottom - top},
            {x: strip.x, y: 0, w: strip.w, h: bottom - top}), box.w);
          if (detail !== null) metrics[key] = detail;
          if (key === "number_detail") {
            const rows = numberTextHeight({data: band.data, width: plain.width, height: bottom - top},
              {x: strip.x, y: 0, w: strip.w, h: bottom - top});
            // In the photo as sent: a straightened card is resized to shot.size.
            if (rows !== null) shot.numberPx = rows * (shot.size.height / box.h);
          }
        }
      }
      const small = live && Math.min(shot.size.width, shot.size.height) < C.minShortEdge;
      // An uploaded file is advice-only on other pages and is not always the
      // photo sent: its small print is measured but never refused, no size kept.
      const unreadable = !upload && (Boolean(found) || cardSeen)
        && typeof metrics.number_detail === "number" && metrics.number_detail < CAPTURE.numberDetailLimit;
      if (upload) shot.size = null;
      // The whole-card blur score is high on sharp cards with large plain areas.
      // A clearly sharp number strip overrules it (4 Dec 2026: every POOR photo
      // with a measured strip scored under 0.60; 16 of 20 GOOD scored 0.60 or more).
      const blurOverruled = quality.reason === "BLURRY" && typeof metrics.number_detail === "number"
        && metrics.number_detail >= CAPTURE.sharpNumberDetail;
      if (blurOverruled) metrics.blur_overruled = true;
      // A small picture always measures soft: say it is small, not blurry.
      const blurFromSize = small && quality.reason === "BLURRY";
      shot.quality = photoVerdict((blurOverruled || blurFromSize ? null : quality.reason) || (geometry.angled ? "TOO_ANGLED" : null)
        || (small ? "TOO_SMALL" : null) || (unreadable ? "NUMBER_UNREADABLE" : null), metrics);
      shot.checked = true;
      if (geometry.straighten) {
        shot.straightened = true;
        shot.photo = () => {
          try {
            const k = frame.width / aw;
            const outHeight = Math.min(longEdge, Math.round(found.height * k));
            const outWidth = Math.round(outHeight * C.cardAspect);
            const source = frameContext.getImageData(0, 0, frame.width, frame.height).data;
            const flat = warpCard(source, frame.width, frame.height,
              found.corners.map(corner => ({x: corner.x * k, y: corner.y * k})), outWidth, outHeight);
            const output = canvasOf(outWidth, outHeight);
            const outputContext = output.getContext("2d");
            if (!flat || !outputContext) throw new Error("straighten");
            outputContext.putImageData(new ImageData(flat, outWidth, outHeight), 0, 0);
            return output.toDataURL("image/jpeg", CAPTURE.jpegQuality);
          } catch (_) {
            shot.straightened = false;
            return plain.toDataURL("image/jpeg", CAPTURE.jpegQuality);
          }
        };
      }
    } catch (_) { /* Checks are advice only: today's photo is sent unchanged. */ }
    return shot;
  };

  // Do two crops show the same picture? (A still that ignored the zoom would not.)
  const sameView = (a, rectA, b, rectB) => {
    const small = (source, rect) => {
      const canvas = document.createElement("canvas"); canvas.width = 24; canvas.height = 34;
      const context = canvas.getContext("2d", {willReadFrequently: true});
      if (!context) return null;
      context.drawImage(source, rect.sx, rect.sy, rect.sw, rect.sh, 0, 0, 24, 34);
      const data = context.getImageData(0, 0, 24, 34).data, out = new Float32Array(24 * 34);
      for (let i = 0; i < out.length; i += 1) out[i] = data[i * 4] * 0.299 + data[i * 4 + 1] * 0.587 + data[i * 4 + 2] * 0.114;
      const mean = out.reduce((x, y) => x + y, 0) / out.length;
      return out.map(v => v - mean);
    };
    const x = small(a, rectA), y = small(b, rectB);
    if (!x || !y) return false;
    let dot = 0, xx = 0, yy = 0;
    for (let i = 0; i < x.length; i += 1) { dot += x[i] * y[i]; xx += x[i] * x[i]; yy += y[i] * y[i]; }
    return xx > 0 && yy > 0 && dot / Math.sqrt(xx * yy) >= 0.8;
  };

  // What the scan row keeps: our own reason codes and rounded numbers only.
  const captureQualityRecord = (shot, refusals, usedAnyway, frames = null) => {
    const round = (value, places) => typeof value === "number" && Number.isFinite(value)
      ? Math.round(value * 10 ** places) / 10 ** places : undefined;
    const m = shot.quality.metrics || {};
    const final = {reason: m.reason || null, brightness: round(m.brightness, 1), p10: round(m.p10, 0), p90: round(m.p90, 0),
      blur: round(m.blur, 4), contrast: round(m.contrast, 1), glare: round(m.glare, 4),
      glare_body: round(m.glare_body, 4), corners_found: typeof m.corners_found === "boolean" ? m.corners_found : undefined,
      side_ratio: round(m.side_ratio, 3), corner_degrees: round(m.corner_degrees, 1),
      card_width_share: round(m.card_width_share, 3), tilt_degrees: round(m.tilt_degrees, 1),
      number_detail: round(m.number_detail, 3), name_detail: round(m.name_detail, 3),
      blur_overruled: m.blur_overruled === true ? true : undefined};
    Object.keys(final).forEach(key => final[key] === undefined && delete final[key]);
    const counts = {};
    PHOTO_REASONS.forEach(reason => { if (refusals?.[reason]) counts[reason] = Math.min(1000, refusals[reason]); });
    const record = {checks_version: PHOTO_CHECKS.version, final, refusals: counts,
      straightened: Boolean(shot.straightened), used_anyway: Boolean(usedAnyway)};
    // pq5: each refused frame's own scores (the last ten), so a refusal can be checked later.
    if (Array.isArray(frames) && frames.length) record.refused_frames = frames.slice(-10);
    const camera = shot.camera || {};
    const whole = (value, high) => Number.isInteger(value) && value >= 1 && value <= high;
    if (whole(camera.width, 10000) && whole(camera.height, 10000)) {
      record.camera_width = camera.width; record.camera_height = camera.height;
    }
    if (whole(shot.size?.width, 10000) && whole(shot.size?.height, 10000)) {
      record.photo_width = shot.size.width; record.photo_height = shot.size.height;
    }
    if (whole(shot.burstFrames, 20)) record.burst_frames = shot.burstFrames;
    // 7 Dec 2026 (logging only): how long the card had been in the guide when this photo was taken.
    const shownMs = Math.round(shot.cardShownMs || 0);
    if (whole(shownMs, 600000)) record.card_shown_ms = shownMs;
    // 7 Dec 2026 (Fable step C): the capture gate at this photo (founder and test scans only).
    if (shot.gate && typeof shot.gate === "object") {
      const g = shot.gate, gate = {};
      if (["READY", "HOLD_STEADY", "MOVE_BACK", "MOVE_CLOSER"].includes(g.cue)) gate.cue = g.cue;
      const sharp = value => (typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 100000
        ? Math.round(value * 10) / 10 : undefined);
      if (sharp(g.sharp_bottom) !== undefined) gate.sharp_bottom = sharp(g.sharp_bottom);
      if (sharp(g.sharp_guide) !== undefined) gate.sharp_guide = sharp(g.sharp_guide);
      if (typeof g.fill === "number" && Number.isFinite(g.fill) && g.fill >= 0 && g.fill <= 3) gate.fill = round(g.fill, 3);
      if (typeof g.ready === "boolean") gate.ready = g.ready;
      if (["READY", "PRESS", "AUTO_ANYWAY"].includes(g.taken)) gate.taken = g.taken;
      if (Number.isInteger(g.waited_ms) && g.waited_ms >= 0 && g.waited_ms <= 600000) gate.waited_ms = g.waited_ms;
      if (Object.keys(gate).length) record.gate = gate;
    }
    // Plan 25: the crop at the camera's own resolution, how the photo was taken,
    // and how tall the collector number's line measures in the photo sent
    // (pq4; until then an estimate, 1.6% of the photo height).
    if (whole(shot.crop?.width, 20000) && whole(shot.crop?.height, 20000)) {
      record.crop_width = shot.crop.width; record.crop_height = shot.crop.height;
    }
    if (["VIDEO_FRAME", "STILL"].includes(shot.capturePath)) record.capture_path = shot.capturePath;
    const numberPx = Math.round(shot.numberPx || 0);
    if (whole(numberPx, 500)) record.number_px = numberPx;
    // What the camera said it was and what we could set on it (describeCamera).
    const d = shot.device || {};
    const within = (key, low, high, places) => {
      const value = round(d[key], places);
      if (value !== undefined && value >= low && value <= high) record[key] = value;
    };
    within("frame_rate", 0, 1000, 1); within("focus_distance", 0, 1000, 3);
    within("focus_distance_min", 0, 1000, 3); within("focus_distance_max", 0, 1000, 3);
    within("zoom", 0, 1000, 2); within("zoom_max", 0, 1000, 2); within("zoom_min", 0, 1000, 2);
    for (const [key, allowed] of [["focus_mode", ["continuous", "single-shot", "manual", "none"]],
      ["device_class", ["IPHONE", "ANDROID", "DESKTOP"]], ["distance_path", ["ZOOM", "SMALL_GUIDE", "UNCHANGED"]],
      ["zoom_code", ["NOT_OFFERED", "REJECTED"]], ["focus_code", ["NOT_OFFERED", "REJECTED"]],
      ["resolution_code", ["FELL_BACK_1080P", "FALLBACK_REJECTED", "REOPENED_BEST"]],
      ["camera_lens", ["TRIPLE", "DUAL_WIDE", "DUAL", "WIDE", "ULTRA_WIDE", "TELEPHOTO", "OTHER"]],
      ["lens_code", ["SELECTED", "ALREADY", "NOT_FOUND", "FAILED"]]]) {
      if (allowed.includes(d[key])) record[key] = d[key];
    }
    for (const key of ["zoom_applied", "focus_applied", "tap_focus"]) if (typeof d[key] === "boolean") record[key] = d[key];
    return record;
  };

  // The server answered and refused (validation, not found, forbidden): the
  // item was not saved. Timeouts, network errors, conflicts and rate limits may
  // hide a save that did happen, so those keep the request locked.
  function refusedSave(error) {
    const status = Number(error?.status);
    // A slab already in stock is a final answer, not a conflict that may hide a save.
    if (status === 409 && error?.detail?.code === "SLAB_ALREADY_IN_STOCK") return true;
    return status >= 400 && status < 500 && ![408, 409, 425, 429].includes(status);
  }

  class Scanner {
    constructor(options) {
      this.options = options;
      this.owner = sessionId(options.session());
      this.items = [];
      this.inFlight = 0;
      // Task 17c: how many photos are read at once and whether a quick
      // reference-picture match is shown first. The page passes the server's
      // values (GET /recognition/status → scan_settings); without them the
      // scanner behaves as before: two at a time, no quick match.
      this.scanLimit = 2;
      this.quickMatch = false;
      // 8 Dec 2026 (live /status 422 since #1495): where this scanner's settings came from, kept with every scan.
      // "pending" until /status answers, "server" when it did, "defaults" when it failed (never silently).
      // null on a host page that loads no server settings (nothing to report there).
      this.settingsSource = typeof options.scanSettings === "function" ? "pending" : null; this.settingsStatus = null;
      this.recognitionQueue = [];
      this.bookResearchQueue = [];
      this.researchInFlight = 0;
      this.captureBusy = false;
      this.epoch = 0;
      this.cameraRevision = 0;
      this.searchRevision = 0;
      this.mode = ["RAW", "GRADED", "SEALED", ...(options.openBooks ? ["COMIC"] : [])].includes(options.mode) ? options.mode : "RAW";
      this.auto = true;
      // On-phone photo checks for the card in front of the camera now.
      this.photoCheck = {refusals: {}, attempts: 0, pending: null, frames: []};
      // Auto capture requires an observed EMPTY guide before it can arm.
      // This prevents a static textured desk/background from triggering on
      // startup, even if camera exposure briefly resembles a card.
      this.autoArmed = false;
      this.facing = "environment";
      this.controllers = new Set();
      this.images = new Map();
      this.failedImages = new Map(); this.missingImages = new Set(); // 404: never asked again this session
      this.objectUrls = new Set();
      this.build();
      this.setMode(this.mode);
      this.loadScanSettings();
      /* Video review 4 Dec (item F): the camera went black for 26 s and
         "Start camera" appeared mid-session with nothing to explain it. A
         fixed list of camera and thumbnail events per scanner session, no
         images and no ids beyond a random session key (scanner_events.py). */
      this.telemetry = {session: (window.crypto?.randomUUID?.() || null), openedAt: Date.now(), events: [],
        stallSince: null, stallReported: false, lastVideoTime: null};
      /* No repeating timer: one would keep a page (and a Node test run) alive
         for nothing. Events go out in batches of EVENT_FLUSH_BATCH, when the page
         is hidden and when the scanner closes (keepalive, so a closing tab
         still delivers them; the reply is never read). */
      this.onVisibility = () => {
        if (document.visibilityState === "hidden") { this.stopCamera("page_hidden"); this.flushEvents(); }
      };
      this.onPageHide = () => this.destroy();
      document.addEventListener("visibilitychange", this.onVisibility);
      window.addEventListener("pagehide", this.onPageHide);
    }

    loadScanSettings() {
      if (typeof this.options.scanSettings !== "function") return;
      Promise.resolve().then(() => this.options.scanSettings()).then(data => {
        const settings = data?.scan_settings || data || {};
        const limit = Math.round(Number(settings.max_concurrent_scans));
        if (Number.isFinite(limit)) this.scanLimit = Math.min(6, Math.max(1, limit));
        this.quickMatch = settings.quick_match === true;
        // Plan 25 step (c): live number pre-read, founder accounts only (the route refuses others).
        this.preReadOn = settings.live_pre_read === true;
        // 8 Dec 2026: the early sheet, when the server tells this account and the host page can read a stream.
        this.earlyOn = settings.free_first_early === true && this.options.streams === true;
        // 7 Dec 2026 (Fable step C): the capture gate, founder and test accounts only (null for sellers).
        this.gate = gateSettings(settings.capture_gate);
        if (this.gate && this.stream) this.selectLens().then(reopened => { if (!reopened) this.applyDistance(this.cameraRevision); });
        applyCaptureSettings(settings.capture);
        // 21 Dec 2026: the slab view (drawn slab, slab value) is asked for only when the server says it is on.
        this.slabViewOn = settings.slab_view === true;
        this.settingsSource = "server";
        if (!this.destroyed) this.drainRecognition();
        // Scans read before the settings arrived: draw them again now. A drawing fault is never a settings fault.
        if (this.slabViewOn && !this.destroyed && this.items?.length) { try { this.render(); this.slabSheetRefresh(); } catch (_) { /* next redraw */ } }
      }).catch(error => {
        // Keep the safe defaults (two at a time, no quick match), but say so: in the scanner's events, on every
        // scan's timing, and on the founder marker. 8 Dec 2026: /status failed for 19 hours and nobody knew.
        const status = Number(error?.status) || 0;
        this.settingsSource = "defaults"; this.settingsStatus = status;
        this.recordEvent("SETTINGS_FAILED", {reason: status >= 500 ? "http_5xx" : status >= 400 ? "http_4xx" : "network"});
        this.flushEvents();
        if (!this.destroyed) this.render();
      });
    }

    /* Founder accounts only (the host page says who is a founder): the scanner is running without the server's
       settings. Sellers see nothing; their scans still record it. */
    settingsMarker() {
      if (this.settingsSource !== "defaults" || typeof this.options.founder !== "function" || !this.options.founder()) return null;
      const marker = node("p", "dr-scan-settings-marker", "Founder check: scan settings did not load ("
        + (this.settingsStatus ? "error " + this.settingsStatus : "no answer") + "). Scanning on defaults: no pre-read, no capture gate.");
      marker.setAttribute("role", "status");
      return marker;
    }

    active(epoch = this.epoch) {
      return !this.destroyed && epoch === this.epoch && this.owner && this.owner === sessionId(this.options.session());
    }

    async request(path, options = {}) {
      const epoch = this.epoch;
      if (!this.active(epoch)) throw new Error("Your account changed. Please reopen the scanner.");
      await this.ensureSession(epoch);
      if (!this.active(epoch)) throw new Error("Your account changed. Please reopen the scanner.");
      const result = await this.options.request(path, {...options, headers: {...options.headers,
        Authorization: "Bearer " + this.options.session().access_token}});
      if (!this.active(epoch)) throw new Error("Your account changed. Please reopen the scanner.");
      return result;
    }

    async requestImage(path, {signal} = {}) {
      const epoch = this.epoch;
      if (!this.active(epoch)) throw new Error("Your account changed.");
      // Image transport stays on our authenticated API, never an arbitrary URL.
      if (!path.startsWith('/api/v1/catalogue-browser/reference-image?')
          && !/^\/api\/v1\/owner\/books\/research\/[0-9a-f-]{36}\/cover\/[a-f0-9]{24}$/i.test(path)) throw new Error("Invalid artwork request.");
      await this.ensureSession(epoch);
      if (!this.active(epoch)) throw new Error("Your account changed.");
      // Shared, versioned catalogue art can use the browser's private cache.
      // Personal book research covers and recognition-run images remain no-store.
      const sharedReference = path.startsWith('/api/v1/catalogue-browser/reference-image?');
      const response = await fetch(path, {signal, cache:sharedReference?"default":"no-store",
        headers:{Authorization:"Bearer " + this.options.session().access_token}});
      if (!response.ok) throw new Error("Image unavailable.");
      const blob = await response.blob();
      if (!this.active(epoch)) throw new Error("Your account changed.");
      if (!/^image\/(png|jpeg|webp|avif)$/.test(blob.type) || blob.size > 2000000) throw new Error("Invalid artwork response.");
      return blob;
    }

    async ensureSession(epoch) {
      const session = this.options.session();
      const expires = tokenClaims(session).exp;
      if (!this.options.refreshSession || !expires || expires > Date.now() / 1000 + 60) return;
      if (!this.refreshing) {
        this.refreshing = (async () => {
          if (!session.refresh_token) throw new Error("Your session has expired. Sign in again.");
          const refreshed = await this.options.refreshSession(session.refresh_token);
          if (!this.active(epoch)) throw new Error("Your account changed. Please reopen the scanner.");
          if (sessionId(refreshed) !== this.owner) throw new Error("Session refresh did not match this account.");
          // A newer same-account refresh wins; never restore an older or different login.
          if (this.options.session().access_token === session.access_token) this.options.saveSession(refreshed);
        })().finally(() => { this.refreshing = null; });
      }
      await this.refreshing;
    }

    build() {
      this.dialog = node("dialog", "dr-scanner");
      this.dialog.setAttribute("aria-label", "Drop Rate scanner");
      this.dialog.innerHTML = '<section class="dr-scan-camera">' +
        '<video autoplay muted playsinline aria-label="Live camera"></video>' +
        '<header class="dr-scan-topbar"><button type="button" data-action="close" aria-label="Close scanner">←</button>' +
        '<strong>Scan your collection</strong><button type="button" data-action="settings" aria-label="Scanner settings">⚙</button></header>' +
        '<nav class="dr-scan-modes' + (this.options.openBooks ? ' dr-scan-modes-books' : '') + '" aria-label="Scan type">' +
        ['RAW', 'GRADED', 'SEALED'].map(mode => '<button type="button" data-mode="' + mode + '" aria-pressed="false">' + ({RAW:'Auto',GRADED:'Graded',SEALED:'Sealed'})[mode] + '</button>').join('') +
        (this.options.openBooks ? '<button type="button" data-mode="COMIC" aria-pressed="false">COMICS / MANGA</button>' : '') + '</nav>' +
        '<button type="button" class="dr-scan-certificate" data-action="certificate" hidden>Enter certificate</button>' +
        '<div class="dr-scan-guide" aria-hidden="true"></div><p class="dr-scan-preread" role="status" hidden></p><p class="dr-scan-status" role="status">Place a card or book inside the guide</p>' +
        '<button type="button" class="dr-scan-use-anyway" data-action="anyway" hidden>Use this photo anyway</button>' +
        '<button type="button" class="dr-scan-camera-resume" data-action="resume">Start camera</button>' +
        '<div class="dr-scan-settings" hidden><label><input type="checkbox" checked> Auto-scan</label>' +
        '<button type="button" data-action="switch">Switch camera</button><button type="button" data-action="torch" hidden>Torch off</button></div>' +
        '<div class="dr-scan-tray"><div class="dr-scan-strip" aria-label="Scanned items"></div>' +
        '<p class="dr-scan-total"></p><div class="dr-scan-controls">' +
        '<button type="button" data-action="gallery" class="dr-scan-gallery" aria-label="Choose a card photo">▧</button>' +
        '<button type="button" data-action="capture" class="dr-scan-shutter" aria-label="Scan this card"></button>' +
        '<button type="button" data-action="next" class="dr-scan-next">Next →</button></div></div>' +
        '<input type="file" class="dr-scan-file" accept="image/jpeg,image/png,image/webp" hidden></section>' +
        '<section class="dr-scan-review" hidden aria-labelledby="dr-scan-review-title">' +
        '<header class="dr-scan-review-header"><button type="button" data-action="back" aria-label="Resume scanning">←</button>' +
        '<h2 id="dr-scan-review-title">Is this your item?</h2><button type="button" data-action="close" aria-label="Close review">×</button></header>' +
        '<p class="dr-scan-destination">Adding to: <strong>Your inventory</strong></p>' +
        '<div class="dr-scan-review-list"></div><footer class="dr-scan-review-footer">' +
        '<strong class="dr-scan-review-total"></strong><span class="dr-scan-review-count"></span>' +
        '<p class="dr-scan-save-message" role="status"></p><button type="button" data-action="save" class="dr-scan-primary">Add to collection</button>' +
        '</footer></section><div class="dr-scan-sheet-backdrop" hidden><section class="dr-scan-details" aria-labelledby="dr-scan-details-title"></section></div>';
      document.body.append(this.dialog);
      this.camera = this.find(".dr-scan-camera");
      this.video = this.find("video");
      this.review = this.find(".dr-scan-review");
      this.sheet = this.find(".dr-scan-sheet-backdrop");
      this.details = this.find(".dr-scan-details");
      this.find('[data-action="gallery"]').innerHTML = icons.photo;
      this.dialog.querySelectorAll("[data-action]").forEach(control => control.addEventListener("click", () => {
        const actions = {
          close: () => this.close({userExit:true}), settings: () => { this.find(".dr-scan-settings").hidden = !this.find(".dr-scan-settings").hidden; },
          resume: () => this.startCamera(), switch: () => { this.facing = this.facing === "environment" ? "user" : "environment"; this.startCamera(); },
          torch: () => this.toggleTorch(), certificate: () => this.manualSlab(),
          gallery: () => { if (!mobileScannerOnly()) this.find(".dr-scan-file").click(); }, capture: () => this.capture(),
          next: () => this.showReview(), back: () => this.startCamera(), save: () => this.saveAll(),
          anyway: () => this.useAnyway(),
        };
        actions[control.dataset.action]();
      }));
      this.dialog.querySelectorAll("[data-mode]").forEach(control => control.addEventListener("click", () => this.setMode(control.dataset.mode)));
      this.find(".dr-scan-settings input").addEventListener("change", event => { this.auto = event.target.checked; });
      this.find(".dr-scan-file").addEventListener("change", event => this.upload(event));
      this.video.addEventListener("click", event => this.focusAt(event));
      this.dialog.addEventListener("cancel", event => {
        event.preventDefault();
        if (!this.sheet.hidden) this.closeDetails(); else this.close({userExit:true});
      });
      this.dialog.addEventListener("keydown", event => {
        if (event.key !== "Tab" || this.sheet.hidden) return;
        const controls = [...this.details.querySelectorAll('button:not(:disabled), input:not(:disabled), select:not(:disabled)')]
          .filter(control => !control.closest("[hidden]"));
        const first = controls[0], last = controls[controls.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
      });
    }

    find(selector) { return this.dialog.querySelector(selector); }
    status(text) { this.find(".dr-scan-status").textContent = text; }
    get processing() { return this.captureBusy || this.inFlight > 0 || this.recognitionQueue.length > 0; }
    atCapacity() { return this.captureBusy || this.recognitionQueue.length >= 50; }

    guideMessage() {
      return this.mode === "GRADED" ? "Show the full slab · keep the label and QR readable"
        : this.mode === "COMIC" ? "Frame the whole book cover · include the label if graded"
        : this.mode === "SEALED" ? "Frame the whole pack, box or sealed set" : "Place a card or book inside the guide";
    }

    setMode(mode) {
      if (!["RAW", "GRADED", "SEALED", ...(this.options.openBooks ? ["COMIC"] : [])].includes(mode) || this.processing || this.edit || this.saving) return;
      this.mode = mode; this.dialog.dataset.mode = mode;
      this.find(".dr-scan-topbar strong").textContent = mode === "COMIC" ? "Comics & Manga" : "Scan your collection";
      this.dialog.querySelectorAll("[data-mode]").forEach(control => control.setAttribute("aria-pressed", String(control.dataset.mode === mode)));
      this.find('[data-action="certificate"]').hidden = mode !== "GRADED";
      this.find('[data-action="capture"]').setAttribute("aria-label", "Scan " + (mode === "COMIC" ? "comic or manga" : mode === "GRADED" ? "graded slab" : mode === "SEALED" ? "sealed product" : "card or book"));
      this.find('[data-action="gallery"]').setAttribute("aria-label", "Choose an item photo");
      this.previous = null; this.stableFrames = 0; this.presenceFrames = 0;
      this.resetPhotoCheck();
      this.status(this.guideMessage());
      // Zoom and the smaller guide are for raw cards only.
      if (this.stream) this.applyDistance(this.cameraRevision).catch(() => {});
    }

    async captureSlabQr() {
      if (this.qrBusy || this.atCapacity() || this.awaitingRemoval) return;
      if (this.inFlight) { this.capture(); return; }
      this.qrBusy = true;
      const revision = this.cameraRevision;
      let raw, codeFormat = null;
      try {
        // Slab labels: an official QR link, or the printed barcode of the
        // certificate number (PSA: Code 128 / Code 39). Free, on the phone.
        const detector = await this.slabCodeDetector();
        if (detector) {
          const picked = pickSlabCode(await detector.detect(this.video));
          raw = picked?.raw; codeFormat = picked?.format || null;
        }
      } catch (_) { /* Label capture remains available when codes are unsupported. */ }
      finally { this.qrBusy = false; }
      if (revision !== this.cameraRevision || !this.active() || this.mode !== "GRADED" || this.processing || this.edit) return;
      if (!raw || raw === this.lastQr) { this.capture(); return; }
      this.captureBusy = true; this.render();
      try {
        const parsed = await this.request("/api/v1/grading-certificates/qr/resolve", {method: "POST",
          body: JSON.stringify({qr_value: raw, grader_hint: /^https?:\/\//i.test(raw) ? null : "PSA",
            code_format: codeFormat})});
        if (revision !== this.cameraRevision || this.mode !== "GRADED") return;
        this.lastQr = raw; this.awaitingRemoval = true;
        this.captureBusy = false;
        this.manualSlab(parsed);
        await this.lookupSlab();
      } catch (_) {
        if (this.active() && revision === this.cameraRevision) { this.captureBusy = false; this.capture(); }
      } finally { this.captureBusy = false; if (this.active()) this.render(); }
    }

    /* The label-code reader: the browser's own, or on iPhone Safari the
       self-hosted pure-JS reader, loaded only when a slab needs it. */
    async slabCodeDetector() {
      if (this.qrDetector) return this.qrDetector;
      if ("BarcodeDetector" in globalThis) {
        const supported = await BarcodeDetector.getSupportedFormats();
        const formats = SLAB_CODE_FORMATS.filter(format => supported.includes(format));
        if (formats.length) this.qrDetector = new BarcodeDetector({formats});
      } else {
        this.qrDetector = (await globalThis.DropRateSlabBarcode?.fallbackDetector?.()) || null;
      }
      return this.qrDetector;
    }

    /* Read the label's QR or barcode once from the captured photo itself. */
    async readSlabCodeFromPhoto(photo) {
      if (!photo) return null;
      const detector = await this.slabCodeDetector();
      if (!detector) return null;
      const image = new Image(); image.src = photo; await image.decode();
      return pickSlabCode(await detector.detect(image));
    }

    /* Scan test 4 Dec: a slab scanned in Auto was recognised but its
       certificate was never looked up. Now the certificate comes from the
       reader's label fields or, failing that, the label's QR or barcode read
       once from the same photo, and the official look-up runs by itself. PSA is
       checked automatically; other graders (ACE included) stay a manual check
       with the official page for that number. Nothing is chosen or saved. */
    async autoSlabCertificate(item, photo, epoch) {
      const current = () => this.active(epoch) && this.items.includes(item) && graded(item) && !item.requests;
      item.slabLookup = "reading";
      try {
        if (!item.certificate_number) {
          const code = await this.readSlabCodeFromPhoto(photo).catch(() => null);
          if (!current()) return;
          if (code?.raw) {
            const parsed = await this.request("/api/v1/grading-certificates/qr/resolve", {method: "POST",
              body: JSON.stringify({qr_value: code.raw, grader_hint: /^https?:\/\//i.test(code.raw) ? null : (item.grading_company || "PSA"),
                code_format: code.format || null})});
            if (!current()) return;
            if (parsed?.certificate_number) {
              item.certificate_number = parsed.certificate_number;
              if (graders.includes(parsed.provider)) item.grading_company = parsed.provider;
            }
          }
        }
        if (!item.certificate_number) { item.slabLookup = "none"; return; }
        /* Owner slab test 5 Dec (ACE 590532 read with grader "Unknown"): the certificate is looked
           up by its number even without the grader. The server tries the official records and
           returns one only when its number and name match the slab; that record is the identity.
           It is shown first, never chosen for the seller. */
        item.slabLookup = "checking"; this.render();
        const label = item.label || {}, readGrade = item.grade;
        const found = await this.request("/api/v1/grading-certificates/lookup-by-certificate", {method: "POST",
          body: JSON.stringify({certificate_number: item.certificate_number, grader: item.grading_company || null,
            card_number: label.card_number || "", card_name: label.card_name || ""})});
        if (!current()) return;
        const data = found?.result || null;
        if (!data?.provider || !data?.certificate_number) {
          item.slabLookup = item.grading_company ? "failed" : "none"; return;
        }
        if (found.agrees) {
          item.candidates = slabPrintingOrder(item.candidates || [], {cardNumber: data.card_number || label.card_number,
            cardName: data.subject || label.card_name, editions: [data.variety, ...(item.labelEditions || [])],
            stockIds: found.stock_catalogue_ids || []});
          item.suggested = item.candidates[0] || null;
        }
        this.applySlabEvidence(item, {...data, conflicts: [],
          normalized_provider: data.provider, normalized_certificate: data.certificate_number,
          observation: {card_name: label.card_name, card_number: label.card_number, set_name: label.set_name,
            language: label.language, grade: readGrade}});
        item.slabRecord = {verified: data.verified === true, provider: data.provider, certificate: data.certificate_number,
          subject: data.subject || "", grade: data.display_grade || data.grade || "", url: data.verification_url || ""};
        item.slabLookup = "done";
        item.error = item.slabRecord.verified
          ? `${data.provider} certificate ${data.certificate_number} verified: ${item.slabRecord.subject || "graded card"}`
            + (item.slabRecord.grade ? ` · grade ${item.slabRecord.grade}` : "") + ". Check the printing before adding."
          : MANUAL_GRADERS.includes(data.provider)
            // Beckett, TAG and CGC do not allow automatic look-ups (5 Dec 2026): say so plainly.
            ? `${data.provider} certificates can only be checked by hand: open the official ${data.provider} page for `
              + `${data.certificate_number}. This slab's listing will need your own front and back photos of the slab.`
            : `${data.provider} certificate ${data.certificate_number} read from the label. Check it on the official ${data.provider} page before adding.`;
      } catch (_) {
        if (current()) item.slabLookup = "failed";
      } finally {
        if (this.active(epoch)) this.render();
      }
    }

    manualSlab(parsed = {}) {
      if (this.saving) return;
      const item = {id: crypto.randomUUID(), mode: "GRADED", quantity: 1, photo: null,
        grading_company: parsed.provider || "PSA", certificate_number: parsed.certificate_number || "",
        grade: "", condition: "", selected: null, candidates: [], status: "unresolved", guess: "Choose the graded card"};
      this.items.push(item); this.openDetails(item); this.render();
    }

    applySlabEvidence(item, data) {
      const provider = data.provider_result || data, observation = data.observation || {};
      item.slab = data;
      const company = data.normalized_provider || provider.provider || observation.grader || item.grading_company;
      item.grading_company = graders.includes(company) ? company : "";
      item.certificate_number = data.normalized_certificate || provider.certificate_number || observation.certificate_number || item.certificate_number || "";
      const displayedGrade = Object.prototype.hasOwnProperty.call(data, "normalized_grade") ? data.normalized_grade
        : provider.display_grade ?? provider.grade ?? observation.grade ?? item.grade;
      item.grade = gradeOptions(item.grading_company).includes(displayedGrade) ? displayedGrade : "";
      item.guess = provider.subject || observation.card_name || "Choose the graded card";
      item.searchSeed = data.catalogue_search_seed || provider.card_number || observation.card_number || provider.subject || observation.card_name || "";
      item.label = data.catalogue_label || {card_name: provider.subject || observation.card_name || "",
        card_number: provider.card_number || observation.card_number || "", set_name: provider.set_brand || observation.set_name || "",
        language: provider.language_printing || observation.language || ""};
      item.error = data.conflicts?.length ? "Certificate and label disagree. Resolve this before adding the slab." : null;
    }

    async slabCandidates(item, signal, runId = null) {
      item.candidates = []; item.suggested = null;
      if (!item.searchSeed || item.searchSeed.length < 2 || item.slab?.conflicts?.length) return;
      const label = item.label || {};
      if (!label.card_number || (!label.card_name && !label.set_name)) return;
      const params = new URLSearchParams({limit: "80",
        slab_number: label.card_number.slice(0, 80), slab_name: (label.card_name || "").slice(0, 160),
        slab_set: (label.set_name || "").slice(0, 200)});
      if (["English", "Japanese", "Chinese", "Korean", "French", "German", "Italian", "Spanish"].includes(label.language)) params.set("language", label.language);
      // With the slab's scan row named, the server keeps these suggestions as what was offered.
      if (runId) params.set("run_id", runId);
      const data = await this.request("/api/v1/catalogue-browser/slab-suggestions?" + params, {signal});
      item.candidates = (data.items || []).filter(row => row.product_type !== "SEALED")
        .map(row => this.searchCandidate(row));
      item.suggested = item.candidates[0] || null;
    }

    async recogniseSlab(photo, item, isNew) {
      const epoch = this.epoch;
      item.selected = null; item.suggested = null; item.candidates = []; item.slab = null;
      item.grading_company = ""; item.grade = ""; item.certificate_number = ""; item.label = null;
      item.slabRunId = null; item.pick = null;
      item.status = "processing"; item.guess = "Reading slab label…"; item.error = null; item.failed = false;
      if (isNew) this.items.push(item);
      this.inFlight += 1; this.status("Reading slab · you can capture the next item"); this.render();
      const controller = new AbortController(); this.controllers.add(controller);
      item.recognitionController = controller;
      const timeout = setTimeout(() => controller.abort(), 70000);
      try {
        const data = await this.request("/api/v1/grading-certificates/scan", {method: "POST", signal: controller.signal,
          body: JSON.stringify({image_data_url: photo})});
        if (!this.active(epoch) || !this.items.includes(item)) return;
        this.applySlabEvidence(item, data);
        // The scan row the server made for this slab reading; the choice is recorded against it.
        item.slabRunId = typeof data.recognition_run_id === "string" ? data.recognition_run_id : null;
        item.guess = "Checking label against catalogue…"; this.render();
        await this.slabCandidates(item, controller.signal, item.slabRunId);
        if (!this.active(epoch) || !this.items.includes(item)) return;
        item.selected = null;
        item.guess = data.observation?.card_name || "Slab needs review";
        if (!item.suggested && !item.error) item.error = "No catalogue suggestion agrees with the label. Search for the exact printing; a shared number is not enough.";
        this.status("Slab read · tap its thumbnail to confirm the card and grade");
      } catch (error) {
        if (!this.active(epoch) || !this.items.includes(item)) return;
        // Plan 17 WP-D: the tile used to keep saying "Reading slab label…"
        // for ever after a failure. Say it failed and what to do next.
        item.failed = true; item.guess = "Couldn’t read this slab";
        item.error = error.name === "AbortError" ? "Slab reading timed out. Retry the photo or enter the certificate." : error.message;
        this.status("Couldn’t read the slab · tap it to enter the certificate or retry");
      } finally {
        clearTimeout(timeout); this.controllers.delete(controller);
        this.releaseRecognition(item, controller);
        if (this.active(epoch) && this.items.includes(item) && item.status === "processing") item.status = "unresolved";
        this.settle(item, "Couldn’t read this slab");
        if (this.active(epoch)) this.render();
      }
    }

    async lookupSlab() {
      const edit = this.edit; if (!edit || this.editBusy || !graded(edit)) return;
      this.editBusy = true;
      this.details.querySelectorAll("button,input,select").forEach(control => { control.disabled = true; });
      try {
        const data = await this.request("/api/v1/grading-certificates/lookup", {method: "POST",
          body: JSON.stringify({grader: edit.grading_company, certificate_number: edit.certificate_number})});
        // A manual lookup cannot erase a conflict observed in the original slab photo.
        const conflicts = edit.slab?.conflicts || edit.item.slab?.conflicts || [];
        const draft = {...edit.item, grading_company: edit.grading_company, certificate_number: edit.certificate_number, grade: edit.grade};
        this.applySlabEvidence(draft, {...data, conflicts,
          normalized_provider: data.provider, normalized_certificate: data.certificate_number,
          provider_error: data.warnings?.includes("PROVIDER_NOT_CONFIGURED") ? "PROVIDER_NOT_CONFIGURED" : null});
        await this.slabCandidates(draft);
        Object.assign(edit, {grading_company: draft.grading_company, certificate_number: draft.certificate_number,
          grade: draft.grade, slab: draft.slab, selected: edit.selected || draft.suggested});
        edit.item.candidates = draft.candidates;
        edit.lookupMessage = data.verified || data.provider_result?.verified
          ? "Certificate evidence found. Check the printing and label before confirming."
          : data.warnings?.includes("PROVIDER_NOT_CONFIGURED")
            ? "Automatic lookup is unavailable. Open the official record, then confirm the label manually."
            : "Confirm the label manually. Certificate verification is still required.";
      } catch (error) { if (this.active()) edit.lookupMessage = error.message + " You can read the label and confirm the card manually."; }
      finally { if (this.active()) { this.editBusy = false; this.renderDetails(); } }
    }

    async open(mode, {preferCamera = false, review = false} = {}) {
      if (mode) this.setMode(mode);
      if (!this.active()) throw new Error("Please sign in again before scanning.");
      // Repeated navigation cannot create a second dialog or camera stream.
      if (this.dialog.open) {
        if (review) this.showReview();
        else if (preferCamera && this.view !== "camera") await this.startCamera();
        return;
      }
      this.returnFocus = document.activeElement;
      this.dialog.showModal();
      document.body.classList.add("dr-scanner-open");
      this.loadWaiting();
      if (review || (!preferCamera && this.items.some(item => item.requests))) this.showReview();
      else await this.startCamera();
    }

    close({userExit=false}={}) {
      if (this.saving || this.editBusy) return;
      const wasOpen = Boolean(this.dialog.open);
      this.sizeReopened = false;
      this.closeDetails();
      this.stopCamera();
      this.dialog.close();
      document.body.classList.remove("dr-scanner-open");
      this.returnFocus?.focus();
      // An internal transition into comic/manga review or saved inventory
      // must NOT act like the user tapped Close. Only explicit close/cancel
      // leaves mobile Scan for Home.
      if (userExit && wasOpen) this.options.onClose?.();
    }

    /* The picture stopping (the 26 s black view): noted after 5 s without a
       new frame, and again when frames come back, with how long it lasted. */
    watchFrames() {
      const t = this.telemetry;
      if (!t || !this.stream || this.view !== "camera") return;
      const now = Date.now(), time = this.video.currentTime;
      if (time !== t.lastVideoTime) {
        if (t.stallReported && t.stallSince) this.recordEvent("CAMERA_FRAMES_RESUMED", {seconds: Math.round((now - t.stallSince) / 1000)});
        t.lastVideoTime = time; t.stallSince = null; t.stallReported = false;
        return;
      }
      t.stallSince ||= now;
      if (!t.stallReported && now - t.stallSince >= 5000) {
        t.stallReported = true;
        this.recordEvent("CAMERA_NO_FRAMES", {seconds: Math.round((now - t.stallSince) / 1000)});
      }
    }

    recordEvent(event, extra = {}) {
      const t = this.telemetry;
      if (!t?.session || t.events.length >= 200) return;
      t.events.push({event, at_ms: Math.min(86400000, Math.max(0, Date.now() - t.openedAt)), ...extra});
      if (t.events.length >= EVENT_FLUSH_BATCH) this.flushEvents();
    }

    flushEvents() {
      const t = this.telemetry;
      if (!t?.session || !t.events.length || typeof this.options.request !== "function") return;
      const events = t.events.splice(0, 50);
      const device = deviceClass();
      try {
        Promise.resolve(this.options.request("/api/v1/scanner/events", {method: "POST", keepalive: true,
          body: JSON.stringify({session: t.session, app_version: SCANNER_VERSION, events,
            device_class: device === "DESKTOP" ? "desktop" : "phone"})})).catch(() => {});
      } catch (_) { /* Telemetry never affects scanning. */ }
    }

    destroy() {
      if (this.destroyed) return;
      this.destroyed = true;
      this.epoch += 1;
      this.searchRevision += 1;
      clearTimeout(this.searchTimer);
      this.controllers.forEach(controller => controller.abort());
      this.recognitionQueue.splice(0).forEach(job => job.resolve());
      this.bookResearchQueue = [];
      this.stopCamera("closed");
      this.flushEvents();
      this.objectUrls.forEach(url => URL.revokeObjectURL(url));
      this.objectUrls.clear();
      this.images.clear();
      this.items = [];
      this.dialog.close();
      this.dialog.remove();
      document.body.classList.remove("dr-scanner-open");
      document.removeEventListener("visibilitychange", this.onVisibility);
      window.removeEventListener("pagehide", this.onPageHide);
    }

    stopCamera(reason = "user") {
      if (this.stream) this.recordEvent("CAMERA_STOPPED", {reason});
      if (this.telemetry) { this.telemetry.stallSince = null; this.telemetry.stallReported = false; }
      this.cameraRevision += 1;
      clearInterval(this.timer);
      this.stream?.getTracks().forEach(track => track.stop());
      this.stream = null;
      this.torchTrack = null; this.torchOn = false;
      this.burst = null; this.tapFocus = false; this.cardInGuide = false; clearTimeout(this.focusTimer);
      this.find('[data-action="torch"]').hidden = true;
      this.video.srcObject = null;
      this.autoArmed = false;
      this.absenceFrames = 0; this.presenceFrames = 0; this.stableFrames = 0;
      this.previous = null; this.previousBox = null;
      this.resetPhotoCheck();
      this.find(".dr-scan-camera-resume").hidden = false;
      this.find('[data-action="capture"]').disabled = true;
    }

    async startCamera({bestSize = false} = {}) {
      if (!this.active() || this.saving || this.editBusy) return;
      // Re-opening for a small picture asks for the largest size the last camera offered.
      const offered = bestSize ? this.cameraLimits : null;
      const long = Math.max(offered?.width?.max || 0, offered?.height?.max || 0) || 3840;
      const short = Math.min(offered?.width?.max || 0, offered?.height?.max || 0) || 2160;
      this.stopCamera("reopen");
      // Video review 4 Dec (9:41): after the save list the view was black with
      // "Start camera" while the camera was in fact opening (stopCamera shows the
      // button). It is shown again only if opening fails or the camera stops.
      this.find(".dr-scan-camera-resume").hidden = true;
      this.closeDetails();
      this.camera.hidden = false;
      this.review.hidden = true;
      this.camera.inert = false;
      this.view = "camera";
      this.render();
      const revision = this.cameraRevision;
      this.status("Opening camera…");
      try {
        if (!navigator.mediaDevices?.getUserMedia) throw new Error(mobileScannerOnly()
          ? "Live camera unavailable. Check browser camera permissions and retry."
          : "Camera unavailable. Choose a photo below.");
        const stream = await navigator.mediaDevices.getUserMedia({audio: false, video: {
          // 4K where the phone offers it: the guide covers only part of the
          // frame, so 1080p left ~730 px across the card (3 Dec 2026: one
          // capture arrived at 404 px and its number could not be read).
          // "ideal" falls back to the best the camera has.
          ...(this.lensDeviceId ? {deviceId: {exact: this.lensDeviceId}} : {facingMode: {ideal: this.facing}}),
          width: {ideal: bestSize ? long : 3840}, height: {ideal: bestSize ? short : 2160},
        }});
        if (!this.active() || revision !== this.cameraRevision || !this.dialog.open) {
          stream.getTracks().forEach(track => track.stop());
          return;
        }
        this.stream = stream;
        this.video.srcObject = stream;
        // A camera the phone takes away (another app, a call, the OS) used to
        // leave a black view with no message: stop and offer Start camera.
        stream.getVideoTracks?.()[0]?.addEventListener?.("ended", () => {
          if (this.stream !== stream || !this.active()) return;
          this.stopCamera("track_ended");
          this.status("The camera stopped. Tap Start camera to carry on.");
        });
        await this.video.play();
        if (revision !== this.cameraRevision) return;
        this.torchTrack = stream.getVideoTracks?.()[0] || null;
        let supportsTorch = false;
        try { supportsTorch = Boolean(this.torchTrack?.getCapabilities?.().torch); } catch (_) { /* Optional hardware capability. */ }
        this.find('[data-action="torch"]').hidden = !supportsTorch;
        this.find('[data-action="torch"]').textContent = "Torch off";
        // Focus, zoom and frame size are best effort and never stop the camera
        // opening; a camera that does not answer is left as it is.
        await Promise.race([this.configureCamera(revision, bestSize).catch(() => {}), new Promise(resolve => setTimeout(resolve, 2500))]);
        if (revision !== this.cameraRevision) return;
        if (this.lensCode && this.cameraInfo) this.cameraInfo.lens_code = this.lensCode;
        if (await this.selectLens()) return;
        this.find(".dr-scan-camera-resume").hidden = true;
        this.find('[data-action="capture"]').disabled = this.atCapacity();
        this.previous = null;
        this.previousBox = null;
        this.autoArmed = false;
        this.stableFrames = 0;
        this.presenceFrames = 0;
        this.absenceFrames = 0;
        // Preserve the removal gate when returning from details/review.
        this.status(this.awaitingRemoval ? "Remove the scanned item before continuing" : this.guideMessage());
        this.timer = setInterval(() => this.tick(), 420);
        this.recordEvent("CAMERA_STARTED", bestSize ? {reason: "reopen"} : {});
      } catch (error) {
        if (revision !== this.cameraRevision || !this.active()) return;
        this.stopCamera();
        this.recordEvent("CAMERA_STOPPED", {reason: error?.name === "NotAllowedError" ? "permission" : "error"});
        const messages = {
          NotAllowedError: mobileScannerOnly() ? "Allow camera access in browser settings, then tap Start camera." : "Allow camera access, or choose a photo below.",
          NotFoundError: mobileScannerOnly() ? "No camera found. Check device camera access and retry." : "No camera was found on this device. Choose a photo below to scan.",
          NotReadableError: mobileScannerOnly() ? "Your camera is busy. Close other camera apps and retry." : "Your camera is busy. Close other camera apps, retry, or choose a photo below.",
        };
        this.status(messages[error.name] || (mobileScannerOnly()
          ? "Camera unavailable. Tap Start camera to retry."
          : "Camera unavailable. Retry or choose a photo below to scan."));
      }
    }

    /* Read what the camera really is and ask it for what a small printed
       number needs: continuous focus, and room to hold the phone further
       away (most phones cannot focus at the 10-13 cm a full-width guide
       needs). Every request is optional: a camera that refuses is recorded
       with our own code and used as it is. */
    async configureCamera(revision, reopened = false) {
      const C = PHOTO_CHECKS, track = this.torchTrack;
      if (!track) return;
      const current = () => revision === this.cameraRevision && this.torchTrack === track;
      const apply = async constraints => {
        try { await track.applyConstraints(constraints); return true; } catch (_) { return false; }
      };
      let described = describeCamera(track, deviceClass());
      const info = this.cameraInfo = described.info, capabilities = this.cameraLimits = described.capabilities;
      if (reopened) info.resolution_code = "REOPENED_BEST";
      // 4K that the phone can only deliver slowly smears every frame: 1080p.
      if (info.frame_rate > 0 && info.frame_rate < C.minFrameRate && Math.max(info.camera_width || 0, info.camera_height || 0) > 1920
        && typeof track.applyConstraints === "function") {
        const applied = await apply({width: {ideal: 1920}, height: {ideal: 1080}});
        if (!current()) return;
        info.resolution_code = applied ? "FELL_BACK_1080P" : "FALLBACK_REJECTED";
      }
      const modes = Array.isArray(capabilities.focusMode) ? capabilities.focusMode : [];
      if (modes.includes("continuous")) {
        info.focus_applied = await apply({advanced: [{focusMode: "continuous"}]});
        if (!current()) return;
        if (!info.focus_applied) info.focus_code = "REJECTED";
      } else { info.focus_applied = false; info.focus_code = "NOT_OFFERED"; }
      let points = false;
      try { points = Boolean(navigator.mediaDevices.getSupportedConstraints?.().pointsOfInterest); } catch (_) { /* Optional. */ }
      this.focusModes = modes; this.focusPoints = points && modes.length > 0;
      this.tapFocus = info.tap_focus = modes.includes("single-shot") || this.focusPoints;
      const zoom = capabilities.zoom;
      this.baseZoom = typeof described.settings.zoom === "number" ? described.settings.zoom
        : typeof zoom?.min === "number" ? zoom.min : 1;
      await this.applyDistance(revision);
      if (!current()) return;
      // Re-read: the settings now show what the camera accepted.
      described = describeCamera(track, info.device_class);
      Object.assign(info, described.info);
    }

    // Zoom (raw cards only) or, where the camera has none, a smaller guide.
    async applyDistance(revision) {
      const C = PHOTO_CHECKS, track = this.torchTrack, info = this.cameraInfo;
      if (!track || !info || revision !== this.cameraRevision) return;
      const raw = this.mode === "RAW", zoom = this.cameraLimits?.zoom, base = this.baseZoom || 1;
      delete this.dialog.dataset.guide;
      delete info.zoom_code;
      // 7 Dec 2026: the capture gate's trial may set the raw-card zoom (2x may switch an iPhone to its
      // telephoto lens, which cannot focus as close).
      const far = this.gate?.zoom || C.farZoom;
      if (typeof zoom?.max === "number" && zoom.max >= base * Math.min(far, C.farZoomMinRange) && typeof track.applyConstraints === "function") {
        const target = raw ? Math.min(zoom.max, base * far) : base;
        let applied = true;
        try { await track.applyConstraints({advanced: [{zoom: target}]}); } catch (_) { applied = false; }
        if (revision !== this.cameraRevision) return;
        if (applied) { info.zoom_applied = raw; info.zoom = target; info.distance_path = raw ? "ZOOM" : "UNCHANGED"; return; }
        info.zoom_code = "REJECTED";
      } else info.zoom_code = "NOT_OFFERED";
      info.zoom_applied = false; info.distance_path = "UNCHANGED";
      if (!raw || this.mode !== "RAW" || info.device_class === "DESKTOP" || !this.video.videoWidth) return;
      // No zoom: a smaller guide, as long as the cut from this stream still
      // leaves enough pixels on the card.
      this.dialog.dataset.guide = "far";
      if (this.crop().sw >= C.minShortEdge) info.distance_path = "SMALL_GUIDE";
      else delete this.dialog.dataset.guide;
    }

    // Tap to focus, only where the camera offers a focus point or a single shot.
    async focusAt(event) {
      const track = this.torchTrack, revision = this.cameraRevision;
      if (!this.tapFocus || !track?.applyConstraints || this.view !== "camera" || !this.video.videoWidth) return;
      const viewport = this.video.getBoundingClientRect(), width = this.video.videoWidth, height = this.video.videoHeight;
      const scale = videoScaleOf(this.video);
      const clamp = value => Math.max(0, Math.min(1, value));
      const point = {x: clamp((event.clientX - viewport.left + (width * scale - viewport.width) / 2) / (width * scale)),
        y: clamp((event.clientY - viewport.top + (height * scale - viewport.height) / 2) / (height * scale))};
      const single = this.focusModes.includes("single-shot");
      const request = {focusMode: single ? "single-shot" : "continuous", ...(this.focusPoints ? {pointsOfInterest: [point]} : {})};
      try { await track.applyConstraints({advanced: [request]}); } catch (_) { return; }
      if (revision !== this.cameraRevision || !single || !this.focusModes.includes("continuous")) return;
      clearTimeout(this.focusTimer);
      this.focusTimer = setTimeout(() => {
        if (revision === this.cameraRevision) track.applyConstraints({advanced: [{focusMode: "continuous"}]}).catch(() => {});
      }, PHOTO_CHECKS.tapFocusHoldMs);
    }

    async toggleTorch() {
      if (!this.torchTrack?.applyConstraints) return;
      const revision = this.cameraRevision, control = this.find('[data-action="torch"]');
      control.disabled = true;
      try {
        const enabled = !this.torchOn;
        await this.torchTrack.applyConstraints({advanced: [{torch: enabled}]});
        if (revision !== this.cameraRevision) return;
        this.torchOn = enabled; control.textContent = enabled ? "Torch on" : "Torch off";
      } catch (_) { if (revision === this.cameraRevision) this.status("This camera could not change its torch setting."); }
      finally { control.disabled = false; }
    }

    crop() {
      // Capture exactly the visible guide, accounting for the video's object-fit,
      // and never past the camera frame.
      const viewport = this.video.getBoundingClientRect();
      const guide = this.find(".dr-scan-guide").getBoundingClientRect();
      const scale = videoScaleOf(this.video), width = this.video.videoWidth, height = this.video.videoHeight;
      const x = (guide.left - viewport.left + (width * scale - viewport.width) / 2) / scale;
      const y = (guide.top - viewport.top + (height * scale - viewport.height) / 2) / scale;
      const sx = Math.max(0, x), sy = Math.max(0, y);
      return {sx, sy, sw: Math.min(width - sx, guide.width / scale - (sx - x)),
        sh: Math.min(height - sy, guide.height / scale - (sy - y))};
    }

    frame() {
      const crop = this.crop(), canvas = document.createElement("canvas");
      const width = 48, height = 68;
      canvas.width = width; canvas.height = height;
      const context = canvas.getContext("2d", {willReadFrequently: true});
      if (!context) return null;
      // Include a narrow margin outside the visible guide so an actual
      // card's FOUR outer edges can be distinguished from a textured surface.
      const sample = margin => {
        const xMargin = crop.sw * margin, yMargin = crop.sh * margin;
        const sx = Math.max(0, crop.sx - xMargin), sy = Math.max(0, crop.sy - yMargin);
        const sw = Math.min(this.video.videoWidth - sx, crop.sw + 2 * xMargin);
        const sh = Math.min(this.video.videoHeight - sy, crop.sh + 2 * yMargin);
        if (!(sw > 0 && sh > 0)) return null;
        context.drawImage(this.video, sx, sy, sw, sh, 0, 0, width, height);
        const pixels = context.getImageData(0, 0, width, height).data;
        return {pixels, sx, sy, sw, sh, detected: analyzeCardPresence(pixels, width, height, this.mode)};
      };
      const near = sample(PRESENCE_MARGIN);
      if (!near) return null;
      const {pixels} = near;
      let detected = near.detected;
      // 13 Dec 2026 (camera trial round B, capture gate only): at 2x zoom the card is larger than the guide, so
      // its edges fall outside the usual margin and no frame is "present": the ready cue and the automatic capture
      // never fire. When the gate is on and nothing is found, look again over a wider margin. The box is given back
      // in the usual grid's units, so the gate's fill reading (over 1 = larger than the guide) stays right.
      if (!detected.present && this.gate && this.mode === "RAW") {
        const wide = sample(PRESENCE_WIDE_MARGIN);
        if (wide?.detected.present) {
          const originX = crop.sx - crop.sw * PRESENCE_MARGIN, originY = crop.sy - crop.sh * PRESENCE_MARGIN;
          const spanX = crop.sw * (1 + 2 * PRESENCE_MARGIN), spanY = crop.sh * (1 + 2 * PRESENCE_MARGIN);
          const x = value => (wide.sx + value / width * wide.sw - originX) / spanX * width;
          const y = value => (wide.sy + value / height * wide.sh - originY) / spanY * height;
          const box = wide.detected.box;
          detected = {...wide.detected, overfilled: true,
            box: {left: x(box.left), right: x(box.right), top: y(box.top), bottom: y(box.bottom)}};
        }
      }
      const fingerprint = new Uint8Array(width * height);
      for (let index = 0; index < fingerprint.length; index += 1) {
        const pixel = index * 4;
        fingerprint[index] = Math.round(
          pixels[pixel] * 0.299 + pixels[pixel + 1] * 0.587 + pixels[pixel + 2] * 0.114);
      }
      return {...detected, fingerprint};
    }

    /* Plan 25 step (c), founder accounts only: while a card is in the guide, the number
       strip is cut from the camera picture about 2.5 times a second and read on the server.
       A number counts only when 3 of the last 5 frames agree on the same valid number (2 when
       every agreeing read was an exact library number); the guide then turns green and shows it.
       Display only: nothing is added. The lock rides along with the photo's client timing. */
    /* Phone test 6 Dec 2026 (iPhone, Safari): 4 frames were sent for 33 scans. Frames went out only
       while the card detector saw a card, one missed detection reset the vote, a slow reply held the
       next frame back, a capture left the last card's number in place, and a 422 switched the
       pre-read off. Now a frame goes out every PRE_READ_GAP_MS while the camera is live and no
       sheet is open; a reply slower than PRE_READ_TIMEOUT_MS is dropped; the vote resets only after
       the card has been gone for PRE_READ_ABSENT_TICKS checks, and after every capture. Counts per
       scan ride along with the photo's client timing (pre_read_stats). */
    preReadTick(present) {
      if (!this.preReadOn || this.view !== "camera" || !this.stream || !this.video.videoWidth) return;
      const stats = this.preReadStats ||= {sent: 0, answered: 0, no_strip: 0, timeouts: 0, refused: 0};
      // Overnight 6-7 Dec, step 4: at 22:06 frames went out and were answered (6-49 a scan) but only one
      // scan locked. These say why: answers with a valid number, exact ones, the best agreement, the
      // silence causes, reply times, the time to the first number, and the distinct numbers read.
      stats.numbered ??= 0; stats.exact ??= 0; stats.best_agree ??= 0; stats.causes ??= {};
      stats.reply_ms ??= []; stats.numbers ??= [];
      const now = Date.now();
      // A photo taken before its number locked keeps reading for a moment (video review, evening).
      if (this.preReadPending && now > this.preReadPending.until) this.preReadFinish();
      if (present) { this.preReadAbsent = 0; this.preReadSince ||= now; }
      else {
        this.preReadAbsent = (this.preReadAbsent || 0) + 1;
        if (this.preReadAbsent >= PRE_READ_ABSENT_TICKS) {
          if (this.preReadPending) this.preReadFinish();
          else if (this.preReadVotes?.length || this.preReadNumber || this.preReadSince) this.preReadReset();
        }
      }
      // Up to PRE_READ_MAX_IN_FLIGHT strips at once (a card held 2-3 s gets several reads), each
      // dropped after PRE_READ_TIMEOUT_MS.
      const inFlight = this.preReadInFlight ||= [];
      inFlight.forEach(sent => { if (now - sent.at > PRE_READ_TIMEOUT_MS) sent.controller?.abort(); });
      if (inFlight.length >= PRE_READ_MAX_IN_FLIGHT || now - (this.preReadAt || 0) < PRE_READ_GAP_MS) return;
      const strip = this.preReadStrip();
      if (!strip) { stats.no_strip += 1; return; }
      this.preReadSend(strip, now, stats);
    }

    /* One strip read and counted in this card's vote: a live frame, or (overnight 7 Dec, section D)
       the number band of a photo taken before the number locked. */
    preReadSend(strip, now, stats) {
      const inFlight = this.preReadInFlight ||= [];
      this.preReadAt = now; stats.sent += 1;
      const epoch = this.epoch, round = this.preReadRound || 0;
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      const sent = {at: now, controller};
      inFlight.push(sent);
      this.request("/api/v1/recognition/pre-read", {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({strip}), ...(controller ? {signal: controller.signal} : {})}).then(data => {
        if (!this.active(epoch) || data?.busy) return;
        stats.answered += 1;
        if (stats.reply_ms.length < 60) stats.reply_ms.push(Math.max(0, Date.now() - sent.at));
        if (data?.number) {
          stats.numbered += 1;
          stats.first_number_ms ??= Math.max(0, Date.now() - (this.preReadSince || sent.at));
          if (!stats.numbers.includes(String(data.number)) && stats.numbers.length < 5) stats.numbers.push(String(data.number).slice(0, 32));
        } else if (data?.cause) {
          const cause = String(data.cause).slice(0, 32);
          if (cause in stats.causes || Object.keys(stats.causes).length < 8) stats.causes[cause] = (stats.causes[cause] || 0) + 1;
        }
        if (round !== (this.preReadRound || 0)) return;          // a reply for the card before: not this one's vote
        this.preReadCause = data?.cause || null;
        this.preReadFrames = (this.preReadFrames || 0) + 1;
        const vote = {number: data?.number || null, exact: Boolean(data?.number) && data?.snap_distance === 0
          && typeof data?.confidence === "number" && data.confidence >= PRE_READ_EXACT_MIN_CONFIDENCE};
        const votes = this.preReadVotes = [...(this.preReadVotes || []), vote].slice(-PRE_READ_WINDOW);
        const tally = {};
        votes.forEach(({number, exact}) => {
          if (!number) return;
          const entry = tally[number] ||= {count: 0, exact: true};
          entry.count += 1; entry.exact &&= exact;
        });
        if (vote.exact) stats.exact += 1;
        stats.best_agree = Math.max(stats.best_agree, ...Object.values(tally).map(entry => entry.count), 0);
        const agreed = Object.keys(tally).find(number => tally[number].count >= PRE_READ_AGREE
          || (tally[number].exact && tally[number].count >= PRE_READ_AGREE_EXACT)) || null;
        if (agreed && agreed !== this.preReadNumber) {
          this.preReadLock = {number: agreed, agree: tally[agreed].count, exact: tally[agreed].exact,
            frames: this.preReadFrames, lock_ms: Math.max(0, Math.min(600000, Date.now() - (this.preReadSince || Date.now())))};
          this.preReadShow(agreed);
          if (this.preReadPending) this.preReadFinish();         // the photo already taken gets this lock
        }
      }).catch(error => {
        if (error?.name === "AbortError") { stats.timeouts += 1; return; }
        // A refusal (not allowed, switched off) stops it for this session. A strip the server could
        // not take (422, e.g. too large) is not a refusal: the next strips are cut smaller.
        if (error?.status === 422) { stats.refused += 1; this.preReadSmall = true; return; }
        if ([401, 403, 404].includes(error?.status)) this.preReadOn = false;
      }).finally(() => {
        const index = (this.preReadInFlight || []).indexOf(sent);
        if (index >= 0) this.preReadInFlight.splice(index, 1);
      });
    }

    /* A photo was taken (automatic or the shutter). With its number already locked, the lock and
       the counts go with it and the next card starts clean. Without one, the same card keeps being
       read for PRE_READ_GRACE_MS: a lock reached then still goes with that photo (the shutter is
       never held). The counts always go with the photo. */
    preReadAfterCapture(item, photo = null) {
      if (this.preReadPending) this.preReadFinish();
      if (!item?.timing) return;
      const locked = this.preReadNumber && this.preReadLock?.number === this.preReadNumber;
      if (!this.preReadOn || locked) { this.preReadPending = {item, until: 0}; this.preReadFinish(); return; }
      this.preReadPending = {item, until: Date.now() + PRE_READ_GRACE_MS};
      // Overnight 7 Dec (section D): captured before a lock, the photo's own number band joins the
      // vote with the frames already read (it is sharper than a video frame). Never holds the shutter.
      if (photo && typeof this.preReadPhotoStrip === "function") {
        this.preReadPhotoStrip(photo).then(strip => {
          if (!strip || this.preReadPending?.item !== item || !this.preReadOn) return;
          const stats = this.preReadStats ||= {sent: 0, answered: 0, no_strip: 0, timeouts: 0, refused: 0};
          stats.from_capture = (stats.from_capture || 0) + 1;
          this.preReadSend(strip, Date.now(), stats);
        }).catch(() => { /* the photo is read by the scan as always */ });
      }
    }

    preReadFinish() {
      const pending = this.preReadPending;
      this.preReadPending = null;
      const timing = pending?.item?.timing;
      if (timing) {
        const lock = this.preReadNumber && this.preReadLock?.number === this.preReadNumber ? this.preReadLock : null;
        if (lock && !timing.sent) timing.preRead = {...lock};
        const stats = this.preReadStats;
        if (!timing.sent && (stats || this.preReadOn)) {
          const {reply_ms: replies = [], ...rest} = stats || {};
          const sorted = [...replies].sort((a, b) => a - b);
          timing.preReadStats = {on: Boolean(this.preReadOn), sent: 0, answered: 0, no_strip: 0, timeouts: 0, refused: 0,
            ...rest, ...(sorted.length ? {reply_ms_p50: sorted[Math.floor(sorted.length / 2)]} : {})};
        }
      }
      this.preReadStats = null;
      if (this.preReadVotes?.length || this.preReadNumber || this.preReadSince) this.preReadReset();
    }

    /* The number band of a taken photo, cut the way the free reader cuts it (the card fills
       PRE_READ_PHOTO_FILL of the photo's width, card-shaped and centred; the band is PRE_READ_BAND). */
    async preReadPhotoStrip(photo) {
      const image = new Image();
      await new Promise((resolve, reject) => { image.onload = resolve; image.onerror = reject; image.src = photo; });
      const width = image.naturalWidth || image.width, height = image.naturalHeight || image.height;
      if (!width || !height) return null;
      const cardW = width * PRE_READ_PHOTO_FILL, cardH = Math.min(height, cardW * 88 / 63);
      const left = (width - cardW) / 2, top = (height - cardH) / 2;
      const bandTop = top + cardH * PRE_READ_BAND[0], bandBottom = Math.min(height, top + cardH * PRE_READ_BAND[1]);
      if (!(bandBottom > bandTop)) return null;
      const scale = Math.min(1, (this.preReadSmall ? PRE_READ_SMALL_WIDTH : PRE_READ_MAX_WIDTH) / cardW);
      const canvas = document.createElement("canvas");
      canvas.width = Math.round(cardW * scale); canvas.height = Math.round((bandBottom - bandTop) * scale);
      const context = canvas.getContext("2d");
      if (!context) return null;
      context.drawImage(image, left, bandTop, cardW, bandBottom - bandTop, 0, 0, canvas.width, canvas.height);
      return canvas.toDataURL("image/jpeg", 0.85);
    }

    preReadStrip() {
      try {
        const crop = this.crop(), video = this.video;
        const top = crop.sy + crop.sh * PRE_READ_BAND[0];
        const bottom = Math.min(video.videoHeight, crop.sy + crop.sh * PRE_READ_BAND[1]);
        if (!(crop.sw > 0 && bottom > top)) return null;
        const scale = Math.min(1, (this.preReadSmall ? PRE_READ_SMALL_WIDTH : PRE_READ_MAX_WIDTH) / crop.sw);
        const canvas = document.createElement("canvas");
        canvas.width = Math.round(crop.sw * scale); canvas.height = Math.round((bottom - top) * scale);
        const context = canvas.getContext("2d");
        if (!context) return null;
        context.drawImage(video, crop.sx, top, crop.sw, bottom - top, 0, 0, canvas.width, canvas.height);
        return canvas.toDataURL("image/jpeg", 0.85);
      } catch (_) { return null; }
    }

    preReadShow(number) {
      this.preReadNumber = number;
      this.find(".dr-scan-guide").classList.add("is-read");
      const chip = this.find(".dr-scan-preread");
      chip.textContent = "Number read: " + number; chip.hidden = false;
    }

    preReadReset() {
      this.preReadVotes = []; this.preReadNumber = null; this.preReadSince = null; this.preReadCause = null;
      this.preReadRound = (this.preReadRound || 0) + 1;
      this.preReadFrames = 0; this.preReadLock = null;
      this.find(".dr-scan-guide")?.classList.remove("is-read");
      const chip = this.find(".dr-scan-preread");
      if (chip) { chip.hidden = true; chip.textContent = ""; }
    }

    tick() {
      this.watchFrames();
      if (this.edit || this.view !== "camera" || !this.stream || !this.video.videoWidth) return;
      const analysis = this.frame();
      if (!analysis) return;
      this.cardInGuide = Boolean(analysis.present);
      this.preReadTick(Boolean(analysis.present));
      // Frames are being scored: let them finish, unless the card has gone. 13 Dec 2026 (camera trial round B, run of
      // live presses at 2x zoom on an iPhone Triple camera): the card overflowed the guide, so no frame was "present",
      // and this cancelled every pressed burst: the shutter took nothing. A press is never cancelled here; only an
      // automatic burst stops when the card is no longer seen.
      if (this.burst) { if (analysis.present || this.burst.auto === false) return; this.burst = null; }
      if (!analysis.present) {
        this.presenceFrames = 0; this.stableFrames = 0; this.absenceFrames += 1;
        this.previous = analysis.fingerprint;
        this.previousBox = null;
        if (this.absenceFrames >= 3) {
          this.cardSeenAt = null;
          this.gateReadySince = null; this.gateLast = null; this.gateTaken = null; this.gateHistory = [];
          this.find(".dr-scan-guide")?.classList.remove("is-ready");
          this.autoArmed = true;
          this.awaitingRemoval = false; this.repeatHeld = false;
          // The card was taken away: the next one starts with a clean count.
          if (!this.photoCheck.pending || this.photoCheck.pending.auto) this.resetPhotoCheck();
        }
        this.status(this.awaitingRemoval ? "Remove the scanned item to continue" : this.guideMessage());
        return;
      }
      this.absenceFrames = 0;
      if (!this.cardSeenAt) this.cardSeenAt = Date.now();
      if (!this.auto) return; // Removal detection still re-arms deliberate manual captures.
      if (this.awaitingRemoval) {
        this.status(this.repeatHeld ? REPEAT_TEXT : "Photo captured · remove this item before scanning another copy");
        return;
      }
      if (!this.autoArmed) {
        // Most users show the card *after* opening the camera. If a card was
        // already there on the very first frame, permit an EXTRA-CONFIDENT,
        // long-stable rectangle to scan too; don't force a pointless
        // remove-and-represent gesture like a broken camera app.
        const strong = analysis.edgeConfidence >= 1.35 && Boolean(analysis.box);
        const previousBox = this.previousBox, box = analysis.box;
        const aligned = !previousBox || (
          Math.abs(previousBox.left - box.left) <= 2
          && Math.abs(previousBox.right - box.right) <= 2
          && Math.abs(previousBox.top - box.top) <= 2
          && Math.abs(previousBox.bottom - box.bottom) <= 2);
        const movement = fingerprintDelta(analysis.fingerprint, this.previous);
        this.previous = analysis.fingerprint; this.previousBox = box;
        this.presenceFrames = strong ? this.presenceFrames + 1 : 0;
        this.stableFrames = strong && movement <= 0.018 && aligned
          ? this.stableFrames + 1 : 0;
        if (this.presenceFrames < 5 || this.stableFrames < 4) {
          this.status(strong ? "Item detected · hold steady inside the guide"
            : "Clear the guide briefly, then place your item inside");
          return;
        }
        if (this.preReadHolds()) return;
        this.autoArmed = true;
        if (this.mode === "GRADED" && !this.qrBusy) this.captureSlabQr();
        else if (this.mode !== "GRADED") this.capture({auto: true});
        return;
      }
      this.presenceFrames += 1;
      if (this.atCapacity()) { this.status("Your scan queue is full · review a few items before continuing"); return; }
      const movement = fingerprintDelta(analysis.fingerprint, this.previous);
      const previousBox = this.previousBox, box = analysis.box;
      const aligned = !previousBox || !box || (
        Math.abs(previousBox.left - box.left) <= 2
        && Math.abs(previousBox.right - box.right) <= 2
        && Math.abs(previousBox.top - box.top) <= 2
        && Math.abs(previousBox.bottom - box.bottom) <= 2);
      this.previous = analysis.fingerprint;
      this.previousBox = box;
      this.stableFrames = movement <= 0.022 && aligned ? this.stableFrames + 1 : 0;
      if (this.presenceFrames < 3 || this.stableFrames < 3) {
        this.status("Item detected · hold steady inside the guide");
        return;
      }
      if (this.sameAsLastCapture(analysis.fingerprint)) {
        this.awaitingRemoval = true; this.stableFrames = 0; this.repeatHeld = true;
        this.status(REPEAT_TEXT);
        return;
      }
      if (this.gateHolds(analysis)) return;
      if (this.preReadHolds()) return;
      if (this.mode === "GRADED" && !this.qrBusy) this.captureSlabQr();
      else if (this.mode !== "GRADED") this.capture({auto: true});
    }

    /* 7 Dec 2026 (Fable step C), founder and test accounts only: the preview's sharpness (bottom band
       and whole guide) and the card's fill of the guide, one cue, then a ready state. Automatic capture
       waits until ready has held for gate.ready_ms, or until the card has been shown for
       gate.auto_anyway_ms (never trapped). The shutter is never held. */
    gateRead(analysis) {
      const crop = this.crop(), video = this.video;
      const reading = {fill: null, sharp_bottom: null, sharp_guide: null};
      const box = analysis?.box;
      // The presence check's grid is the guide plus an 11% margin on each side (frame()).
      if (box && Number.isFinite(box.left) && Number.isFinite(box.right)) reading.fill = (box.right - box.left) / (48 / (1 + 2 * PRESENCE_MARGIN));
      try {
        const draw = (sx, sy, sw, sh) => {
          if (!(sw > 0 && sh > 0)) return null;
          const scale = 1000 / Math.max(sw, sh), canvas = document.createElement("canvas");
          canvas.width = Math.max(3, Math.round(sw * scale)); canvas.height = Math.max(3, Math.round(sh * scale));
          const context = canvas.getContext("2d", {willReadFrequently: true});
          if (!context) return null;
          context.drawImage(video, sx, sy, sw, sh, 0, 0, canvas.width, canvas.height);
          return laplacianVariance(context.getImageData(0, 0, canvas.width, canvas.height).data, canvas.width, canvas.height);
        };
        reading.sharp_guide = draw(crop.sx, crop.sy, crop.sw, crop.sh);
        // The free reader's own lower cut: the card at 86% of the guide's width, card-shaped, 0.60-1.04.
        const cardW = crop.sw * 0.86, cardH = Math.min(crop.sh, cardW * 88 / 63);
        const left = crop.sx + (crop.sw - cardW) / 2, top = crop.sy + (crop.sh - cardH) / 2;
        const bandTop = top + cardH * 0.60, bandBottom = Math.min(crop.sy + crop.sh, top + cardH * 1.04, video.videoHeight);
        reading.sharp_bottom = draw(left, bandTop, cardW, bandBottom - bandTop);
      } catch (_) { /* No reading: the gate never blocks on a failure. */ }
      return reading;
    }

    gateHolds(analysis) {
      if (!this.gate || this.mode !== "RAW") return false;
      const reading = this.gateRead(analysis), now = Date.now();
      // The last gate.window number-band sharpness values while this card is shown.
      const history = this.gateHistory = [...(this.gateHistory || []),
        reading.sharp_bottom].filter(value => typeof value === "number").slice(-this.gate.window);
      const cue = gateCue(reading, this.gate, history.length >= 2 ? Math.max(...history) : null);
      this.gateLast = {...reading, cue};
      if (cue === "READY") this.gateReadySince = this.gateReadySince || now;
      else this.gateReadySince = null;
      this.find(".dr-scan-guide")?.classList.toggle("is-ready", cue === "READY");
      if (cue === "READY" && now - this.gateReadySince >= this.gate.ready_ms) { this.gateTaken = "READY"; return false; }
      if (this.cardSeenAt && now - this.cardSeenAt >= this.gate.auto_anyway_ms) { this.gateTaken = "AUTO_ANYWAY"; return false; }
      this.status(GATE_CUES[cue] || GATE_CUES.HOLD_STEADY);
      return true;
    }

    /* 7 Dec 2026 (capture trial, founder and test accounts): open a chosen back camera: "virtual" the
       multi-lens one (Triple / Dual Wide / Dual), which can switch to the ultra-wide for a close card;
       "wide" the plain main camera. Once per scanner; true when the camera is being re-opened. */
    async selectLens() {
      const wanted = this.gate?.lens;
      if (!wanted || wanted === "default" || this.lensTried || !this.stream || this.facing !== "environment") return false;
      this.lensTried = true;
      const now = lensClass(this.stream.getVideoTracks?.()[0]?.label);
      const fits = wanted === "virtual" ? ["TRIPLE", "DUAL_WIDE", "DUAL"] : ["WIDE"];
      if (fits.includes(now)) { this.lensCode = "ALREADY"; if (this.cameraInfo) this.cameraInfo.lens_code = "ALREADY"; return false; }
      try {
        const devices = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === "videoinput");
        const order = wanted === "virtual" ? ["TRIPLE", "DUAL_WIDE", "DUAL"] : ["WIDE"];
        const target = order.map(kind => devices.find(d => lensClass(d.label) === kind)).find(Boolean);
        if (!target?.deviceId) { this.lensCode = "NOT_FOUND"; if (this.cameraInfo) this.cameraInfo.lens_code = "NOT_FOUND"; return false; }
        this.lensDeviceId = target.deviceId; this.lensCode = "SELECTED";
        await this.startCamera();
        return true;
      } catch (_) {
        this.lensCode = "FAILED"; if (this.cameraInfo) this.cameraInfo.lens_code = "FAILED";
        return false;
      }
    }

    gateRecord() {
      if (!this.gate) return null;
      const last = this.gateLast || {};
      return {cue: last.cue || null, sharp_bottom: last.sharp_bottom, sharp_guide: last.sharp_guide, fill: last.fill,
        ready: last.cue === "READY", taken: this.gateTaken || "PRESS",
        waited_ms: this.cardSeenAt ? Date.now() - this.cardSeenAt : null};
    }

    /* Plan 25 step (g), founder accounts only (the live pre-read flag): automatic capture waits
       up to 5 s for the number to be read, then coaches from what the last frames showed for up
       to 1 s more, then captures anyway. The shutter button is never held. */
    preReadHolds() {
      if (!this.preReadOn || this.mode !== "RAW" || this.preReadNumber || !this.preReadSince) return false;
      const waited = Date.now() - this.preReadSince;
      if (waited >= PRE_READ_HOLD_MS) return false;
      this.status(waited < PRE_READ_COACH_MS ? "Reading the card number…" : coachingText(this.preReadCause));
      return true;
    }

    /* The card in the guide is the one just captured: its frame fingerprint is within
       REPEAT_SAME_DELTA of the last capture's, less than REPEAT_WINDOW_MS ago. */
    sameAsLastCapture(fingerprint) {
      const last = this.lastCapture;
      if (!last || !last.fingerprint || Date.now() - last.at > REPEAT_WINDOW_MS) return false;
      return fingerprintDelta(fingerprint, last.fingerprint) <= REPEAT_SAME_DELTA;
    }

    resetPhotoCheck() {
      this.photoCheck = {refusals: {}, attempts: 0, pending: null, frames: []};
      const control = this.dialog?.querySelector(".dr-scan-use-anyway");
      if (control) control.hidden = true;
    }

    /* Decide whether a checked shot is sent. A failed check shows its retake
       hint and keeps looking (live) or offers "Use anyway" (shutter, upload).
       Never blocks: after a few refusals of the same card it is sent. */
    photoGate(shot, {auto = false, retryItem = null, upload = false} = {}) {
      const check = this.photoCheck;
      if (shot.quality.ok) {
        const record = shot.checked ? captureQualityRecord(shot, check.refusals, false, check.frames) : null;
        this.resetPhotoCheck();
        return {send: true, record};
      }
      const reason = shot.quality.reason, hint = photoHint(reason, this.tapFocus) || shot.quality.hint;
      check.refusals[reason] = (check.refusals[reason] || 0) + 1;
      check.attempts += 1;
      const scored = shot.quality.metrics || {}, keep = (value, places) => typeof value === "number" && Number.isFinite(value)
        ? Math.round(value * 10 ** places) / 10 ** places : undefined;
      const frame = {reason, blur: keep(scored.blur, 4), number_detail: keep(scored.number_detail, 3),
        contrast: keep(scored.contrast, 1), glare: keep(scored.glare, 4)};
      Object.keys(frame).forEach(key => frame[key] === undefined && delete frame[key]);
      (check.frames ||= []).push(frame);
      if (check.frames.length > 10) check.frames.shift();
      // A small picture is the stream's fault, not the seller's.
      if (reason === "TOO_SMALL" && !upload) {
        // A desktop webcam is what it is: say so, and send.
        if ((this.cameraInfo?.device_class || deviceClass()) === "DESKTOP") {
          const record = captureQualityRecord(shot, check.refusals, true, check.frames);
          this.resetPhotoCheck();
          this.status(hint);
          return {send: true, record};
        }
        // Live: ask the camera once for its largest size. Never on the
        // shutter: re-opening the camera would drop the press and its
        // "Use anyway"; the shutter is handled like any other refusal below.
        if (auto && !this.sizeReopened) {
          this.sizeReopened = true;
          Promise.resolve(this.startCamera({bestSize: true})).catch(() => {});
          this.status(hint);
          return {send: false};
        }
      }
      // Never blocks: past the limit the photo is sent, recorded as such.
      const limit = auto ? PHOTO_CHECKS.autoRefusals : PHOTO_CHECKS.manualRefusals;
      if (check.attempts > limit) {
        const record = captureQualityRecord(shot, check.refusals, true, check.frames);
        this.resetPhotoCheck();
        return {send: true, record};
      }
      // Still small after the re-open: the seller may send it sooner.
      if (auto && reason === "TOO_SMALL" && !upload) {
        check.pending = {shot, retryItem: null, epoch: this.epoch, upload: false, auto: true};
        this.find(".dr-scan-use-anyway").hidden = false;
        this.status(hint + " · or tap Use this photo anyway.");
        return {send: false};
      }
      if (auto) {
        // Never trapped: after a couple of refusals the seller may send this photo.
        if (check.attempts >= CAPTURE.anywayAfter) {
          check.pending = {shot, retryItem: null, epoch: this.epoch, upload: false, auto: true};
          this.find(".dr-scan-use-anyway").hidden = false;
          this.status(hint + " · or press Use this photo anyway.");
        } else this.status(hint);
        return {send: false};
      }
      check.pending = {shot, retryItem, epoch: this.epoch, upload};
      this.find(".dr-scan-use-anyway").hidden = false;
      this.status(hint + (upload ? " Choose another photo, or tap Use this photo anyway." : " Retake, or tap Use this photo anyway."));
      return {send: false};
    }

    useAnyway() {
      const pending = this.photoCheck.pending;
      if (!pending || pending.epoch !== this.epoch || !this.active()) { this.resetPhotoCheck(); return; }
      if (this.atCapacity()) { this.status("Your scan queue is full · review a few items before continuing"); return; }
      const {shot, retryItem, upload} = pending;
      if (retryItem && (!this.items.includes(retryItem) || !this.editable(retryItem))) { this.resetPhotoCheck(); return; }
      const record = captureQualityRecord(shot, this.photoCheck.refusals, true, this.photoCheck.frames);
      this.resetPhotoCheck();
      let photo;
      try { photo = shot.photo(); } catch (error) { this.status(error.message); return; }
      if (!upload) { this.awaitingRemoval = true; this.stableFrames = 0; this.lastCapture = {at: Date.now(), fingerprint: this.previous}; }
      if (retryItem) { retryItem.photo = photo; this.closeDetails(); }
      this.recognise(photo, retryItem, {captureQuality: record});
    }

    capture({auto = false} = {}) {
      if (this.atCapacity() || this.edit || !this.stream || !this.video.videoWidth) return;
      if (this.awaitingRemoval) { this.status("Photo captured · remove this item before scanning another copy"); return; }
      // The shutter always wins over frames still being scored.
      if (this.burst) { if (auto) return; this.burst = null; }
      // Live raw cards: the sharpest of a few frames, not the first still one.
      if (auto && this.mode === "RAW") { this.captureBurst(); return; }
      // 7 Dec 2026 (Fable step C): with the capture gate, a press takes the sharpest of a short burst too.
      if (!auto && this.gate && this.mode === "RAW") { this.gateTaken = "PRESS"; this.captureBurst({auto: false}); return; }
      try { this.sendShot(this.takeShot({cardSeen: Boolean(this.cardInGuide)}), {auto}); } catch (error) { this.status(error.message); }
    }

    // Today's guide crop (≤ 1500 px), checked on the phone first and
    // straightened when the card's corners are certain.
    takeShot({cardSeen = false} = {}) {
      const shot = prepareCardShot(this.video, this.crop(), {mode: this.mode, live: true, cardSeen});
      shot.device = this.cameraInfo || null;
      shot.cardShownMs = this.cardSeenAt ? Date.now() - this.cardSeenAt : null;
      shot.gate = this.gateRecord();
      return shot;
    }

    sendShot(shot, {auto = false} = {}) {
      const gate = this.photoGate(shot, {auto});
      if (!gate.send) return;
      this.awaitingRemoval = true; this.stableFrames = 0;
      this.lastCapture = {at: Date.now(), fingerprint: this.previous};
      const send = (photo, record) => this.recognise(photo, null, {captureQuality: record});
      // Android Chrome: a full-resolution still where the camera gives one (plan 25).
      // Any doubt (slow, failed, different view, worse photo) and the frame is sent.
      if (this.mode !== "RAW" || typeof this.stillCapable !== "function" || !this.stillCapable()) {
        send(shot.photo(), gate.record); return;
      }
      const revision = this.cameraRevision, epoch = this.epoch;
      this.takeStill(shot).catch(() => null).then(still => {
        if (revision !== this.cameraRevision || !this.active(epoch)) return;
        if (!still) { send(shot.photo(), gate.record); return; }
        const extra = captureQualityRecord(still.shot, {}, false);
        const record = {...(gate.record || extra), capture_path: "STILL"};
        for (const key of ["crop_width", "crop_height", "photo_width", "photo_height", "number_px"]) {
          if (extra[key] !== undefined) record[key] = extra[key];
        }
        send(still.photo, record);
      });
    }

    stillCapable() {
      return (this.cameraInfo?.device_class || deviceClass()) === "ANDROID" && typeof globalThis.ImageCapture === "function"
        && typeof globalThis.createImageBitmap === "function" && Boolean(this.stream?.getVideoTracks?.()[0]);
    }

    /* The guide crop from a full-sensor still. The video is the centre of the
       still when their shapes differ. Returns null unless the still is larger,
       passes the same checks and shows the same view as the frame. */
    async takeStill(frameShot) {
      const track = this.stream?.getVideoTracks?.()[0];
      if (!track) return null;
      const blob = await Promise.race([new ImageCapture(track).takePhoto(),
        new Promise((_, reject) => setTimeout(() => reject(new Error("still timeout")), 2500))]);
      const bitmap = await createImageBitmap(blob);
      try {
        const rect = this.crop(), vw = this.video.videoWidth, vh = this.video.videoHeight;
        if (!vw || !vh) return null;
        const stillAspect = bitmap.width / bitmap.height, videoAspect = vw / vh;
        let width = bitmap.width, height = bitmap.height, ox = 0, oy = 0;
        if (stillAspect > videoAspect) { width = bitmap.height * videoAspect; ox = (bitmap.width - width) / 2; }
        else if (stillAspect < videoAspect) { height = bitmap.width / videoAspect; oy = (bitmap.height - height) / 2; }
        const k = width / vw;
        if (!(k >= 1.05)) return null;
        const mapped = {sx: ox + rect.sx * k, sy: oy + rect.sy * k, sw: rect.sw * k, sh: rect.sh * k};
        if (!sameView(this.video, rect, bitmap, mapped)) return null;
        const shot = prepareCardShot(bitmap, mapped, {mode: "RAW", live: true, cardSeen: true,
          longEdge: CAPTURE.stillLongEdge});
        if (!shot.quality.ok) return null;
        shot.capturePath = "STILL";
        return {shot, photo: shot.photo()};
      } finally { bitmap.close?.(); }
    }

    /* The card is still: score a few frames over under a second and send the
       sharpest that passes. If none passes the seller gets the hint of the
       best one and the scanner keeps trying (photoGate counts one refusal). */
    async captureBurst({auto = true} = {}) {
      const C = PHOTO_CHECKS, token = this.burst = {auto}, revision = this.cameraRevision, epoch = this.epoch;
      let best = null, frames = 0;
      try {
        for (let index = 0; index < C.burstFrames; index += 1) {
          if (index) await new Promise(resolve => setTimeout(resolve, C.burstGapMs));
          // Anything that ends this card's turn ends the burst: nothing is sent.
          if (this.burst !== token || revision !== this.cameraRevision || !this.active(epoch) || !this.stream
            || this.edit || this.mode !== "RAW" || this.view !== "camera" || this.awaitingRemoval || this.atCapacity()) return;
          // Auto-capture only fires once a card is present in the guide.
          best = pickBestShot([best, this.takeShot({cardSeen: true})]);
          frames += 1;
        }
        best.burstFrames = frames;
        this.sendShot(best, {auto});
      } catch (error) { if (this.burst === token) this.status(error.message); }
      finally { if (this.burst === token) this.burst = null; }
    }

    async upload(event, retryItem = null) {
      const file = event.target.files?.[0]; event.target.value = "";
      if (mobileScannerOnly()) { this.status("Use the live scanner to capture your item."); return; }
      if (!file || this.atCapacity() || this.editBusy || (retryItem && !this.editable(retryItem))) return;
      const epoch = this.epoch;
      let url, prepared, gate;
      this.captureBusy = true; this.render();
      try {
        if (!/^image\/(jpeg|png|webp)$/.test(file.type) || file.size > 20 * 1024 * 1024) {
          throw new Error("Choose a JPEG, PNG or WebP photo under 20 MB.");
        }
        url = URL.createObjectURL(file);
        const image = new Image(); image.src = url; await image.decode();
        if (!this.active(epoch)) return;
        const mode = retryItem?.mode || this.mode;
        const shot = prepareCardShot(image, {sx: 0, sy: 0, sw: image.width, sh: image.height}, {mode, upload: true});
        gate = this.photoGate(shot, {retryItem, upload: true});
        if (gate.send) prepared = shot.photo();
      } catch (error) { if (this.active(epoch)) this.status(error.message); }
      finally {
        if (url) URL.revokeObjectURL(url);
        this.captureBusy = false;
        if (this.active(epoch)) this.render();
      }
      if (prepared && this.active(epoch)) {
        if (retryItem && (!this.items.includes(retryItem) || !this.editable(retryItem))) return;
        if (retryItem) { retryItem.photo = prepared; this.closeDetails(); }
        await this.recognise(prepared, retryItem, {captureQuality: gate?.record || null});
      }
    }

    async recognise(photo, retryItem = null, {force = false, captureQuality = null, testUpload = false} = {}) {
      // 9 Dec 2026: a pane check (a stock or shop picture sent through the scanner to test it) tags its photo, so no
      // benchmark, replay or labelling queue ever takes it for a phone photo (app.benchmark_exclusions).
      if (testUpload === true) captureQuality = {...(captureQuality || {checks_version: "pane-check"}), test_upload: true};
      if (this.atCapacity() || !this.active() || ["processing", "queued"].includes(retryItem?.status) || retryItem?.requests || this.saving) return;
      const item = retryItem || {id: crypto.randomUUID(), photo, mode: this.mode, quantity: 1, condition: "Near Mint", selected: null,
        capturedAt: Date.now()};   // Plan 27: "seconds from scan to on sale"
      if (!retryItem) this.items.push(item);
      // A new photo carries its own check record; a retry of the same
      // photo keeps the one it had.
      if (photo !== item.photo || captureQuality) item.captureQuality = captureQuality || null;
      // Timing marks for this photo's own reading (client_ms, sent once per run).
      if (photo !== item.photo || !item.timing) {
        item.timing = {captured: Date.now(), capturedClock: (globalThis.performance || Date).now()};
        // The live pre-read's lock for this photo, if the guide was green (founder scans only).
        this.preReadAfterCapture(item, photo);
      }
      item.photo = photo; item.status = "queued"; item.error = null; item.guess = "Queued · waiting to read";
      item.researchController?.abort();
      this.bookResearchQueue = this.bookResearchQueue.filter(job => job.item !== item);
      item.run = null; item.bookResult = null; item.selected = null; item.suggested = null; item.candidates = [];
      return new Promise(resolve => {
        this.recognitionQueue.push({item, photo, resolve, epoch:this.epoch, force});
        this.drainRecognition(); this.render();
        if (item.status === "queued") this.status("Photo queued · keep scanning while we identify your items");
      });
    }

    drainRecognition() {
      if (!this.active()) return;
      while (this.inFlight < this.scanLimit && this.recognitionQueue.length) {
        const job = this.recognitionQueue.shift();
        if (!this.active(job.epoch) || !this.items.includes(job.item)) { job.resolve(); continue; }
        this.runRecognition(job.photo, job.item, job.force === true).finally(() => { job.resolve(); this.drainRecognition(); });
      }
    }

    async runRecognition(photo, item, force = false) {
      const epoch = this.epoch;
      if (book(item)) { await this.recogniseBook(photo, item, false); return; }
      if (graded(item)) { await this.recogniseSlab(photo, item, false); return; }
      item.run = null; item.selected = null; item.suggested = null; item.candidates = []; item.storageNotice = null;
      item.pick = null; item.slabRunId = null; item.searched = false;
      item.quick = null; item.quickOutcome = null; item.quickNote = null; item.early = null;
      item.status = "processing"; item.error = null; item.failed = false; item.guess = "Photo captured · identifying…";
      this.inFlight += 1;
      this.status("Identifying your items · keep scanning"); this.render();
      const controller = new AbortController(); this.controllers.add(controller);
      item.recognitionController = controller;
      // 70 s for the reading itself. Time spent waiting for a free reading
      // slot (429) is not counted: the clock stops while the photo waits.
      const clock = {left: 70000, started: 0, timer: null,
        start() { this.started = Date.now(); this.timer = setTimeout(() => controller.abort(), this.left); },
        stop() { clearTimeout(this.timer); this.timer = null; this.left = Math.max(0, this.left - (Date.now() - this.started)); }};
      clock.start();
      if (this.quickMatch) this.quickLook(photo, item, controller, epoch);
      try {
        // A new photo is a new reading anyway; force_refresh (which pays for
        // a second AI reading of the same photo) is only for "Retry this photo".
        if (item.timing && !item.timing.requested) item.timing.requested = Date.now();
        let data = await this.resolveWithWait(photo, item, controller, force, epoch, clock);
        // The same photo sent again returns its earlier run. If that run
        // FAILED, read it again once (a failed run gave no answer, so this
        // never pays twice for a successful reading); a second failure is
        // shown with "Retry this photo".
        if (!force && (data?.run?.decision || data?.run?.status) === "FAILED" && this.active(epoch)
          && this.items.includes(item) && !controller.signal.aborted) {
          data = await this.resolveWithWait(photo, item, controller, true, epoch, clock);
        }
        if (!this.active(epoch) || !this.items.includes(item)) return;
        if (item.timing && !item.timing.answered) item.timing.answered = Date.now();
        item.run = data.run || {};
        // Plan 23 WP-S: the server says when storage-catalogue suggestions
        // are held back (their save could not be recorded yet) and why.
        item.storageNotice = typeof data.storage_catalogue_notice === "string" && data.storage_catalogue_notice
          ? data.storage_catalogue_notice : null;
        if (data.book_result) {
          item.mode = "COMIC";
          this.acceptBookResult(item, data.book_result, photo, epoch);
          return;
        }
        const observed = item.run.ai_observation || {};
        const detectedObject = Number(observed.object_type_confidence || 0) >= 0.90
          ? observed.object_type : "UNKNOWN";
        // Auto is a camera mode, not a declaration that every photographed
        // object is an ungraded card. Route confidently identified packaging
        // and slabs before filtering the recognition candidates.
        if (item.mode === "RAW" && detectedObject === "SEALED_PRODUCT") item.mode = "SEALED";
        if (item.mode === "RAW" && detectedObject === "GRADED_CARD") {
          item.mode = "GRADED";
          const hints = slabLabelHints(observed);
          item.grading_company = hints.company;
          item.grade = hints.grade;
          item.certificate_number = hints.certificate;
          item.label = {card_name: observed.name_english_guess || observed.name_guess,
            card_number: observed.card_number, set_name: observed.set_name_guess, language: observed.language};
          // The label's product / edition lines ("ONE PIECE FILM RED", "PREMIUM CARD COLLECTION").
          item.labelEditions = (observed.visible_markers || [])
            .map(marker => String(marker).match(/^\s*grading\s+label\s*:\s*(.+)$/i)?.[1] || "")
            .filter(text => text && !/\d{5,}|^\W*\d{1,2}(?:\.5)?\b/.test(text));
          // Vision transcription is never certificate-provider verification.
          item.slab = {verified: false, conflicts: [], observation: {source: "vision_label_only"}};
        }
        // Video review 6 Dec 2026: a provider row with no catalogue card and no saved library
        // printing (a live CardTrader listing) can never be saved ("not backed by the persisted
        // reference library"), so it is not offered.
        item.candidates = (data.candidates || []).filter(candidate => !candidate.hard_rejected
          && (candidate.catalogue_id || (candidate.source_kind === "PROVIDER"
            && (Boolean(candidate.reference_selection) || storageCandidate(candidate))))
          && !(item.storageNotice && storageCandidate(candidate)))
          .sort((a, b) => Number(a.rank ?? 9999) - Number(b.rank ?? 9999));
        item.candidates = item.candidates.filter(candidate => item.mode === "SEALED"
          ? sealed({selected: candidate}) : !sealed({selected: candidate}));
        const ownTop = item.candidates[0] || null;
        const assisted = item.mode === "SEALED" ? null : assistSuggestion(data, item.candidates);
        // 8 Dec 2026: a free-reader answer the server put first (free_first) stays first; CardSight's
        // suggestion then comes second, still labelled, instead of pushing the free card down.
        if (assisted) {
          const rest = item.candidates.filter(candidate => candidate !== assisted);
          item.candidates = rest[0] && rest[0].free_first && assisted !== rest[0]
            ? [rest[0], assisted, ...rest.slice(1)] : [assisted, ...rest];
        }
        const top = item.candidates[0] || null;
        item.suggested = top;
        // A suggestion from the card-recognition service is shown first but is
        // never chosen for the seller; when it disagrees with our own exact
        // match, nothing is pre-selected either.
        item.selected = item.mode !== "GRADED" && item.run.decision === "EXACT_CANDIDATE" && ownTop?.catalogue_id === item.run.top_catalogue_id
          && ownTop?.catalogue_id && (!assisted || assisted === ownTop) ? ownTop : null;
        item.status = item.selected ? "matched" : "unresolved";
        const auto = data.auto_accept;
        item.autoAccept = auto?.apply === true && this.options.role === "seller" && item.mode === "RAW"
          && ownTop && ownTop === top && String(ownTop.id) === String(auto.candidate_id)
          && (ownTop.catalogue_id ? String(ownTop.catalogue_id) === String(auto.catalogue_id)
            : ownTop.source_kind === "PROVIDER" && !auto.catalogue_id && Boolean(auto.library_printing))
          && !sealed({selected: ownTop}) ? {candidateId: ownTop.id, pending: true} : null;
        item.guess = englishScanName(item) || observed.name_guess || "No match found";
        this.settleQuickMatch(item, top);
        this.applyPaidToEarly(item);
        if (!top && data.candidates?.length) item.error = koreanOnly(item) ? (koreanKeepable(item) ? KOREAN_SEARCH_TO_KEEP : KOREAN_NO_SUGGESTION) : item.mode === "SEALED"
          ? "We don't have this sealed product in the catalogue yet. If it is not sealed, choose the correct scan type and scan it again."
          : NO_SUGGESTION_MESSAGE;
        if (!usableRun(item)) item.error = "Recognition could not complete. Retry this photo, or search for the card.";
        // Video review 4 Dec: the AI service refusing (rate limit or quota) was
        // shown as "No match found". Say it is busy; the photo is kept.
        if (serviceBusy(item.run)) { item.guess = "Scanning busy · photo kept"; item.error = busyMessage(item.run); }
        if (item.mode === "GRADED" && detectedObject === "GRADED_CARD") {
          item.error = "Graded slab detected. Confirm the label, certificate and exact printing before adding. An ungraded card price is not a slab valuation.";
          this.autoSlabCertificate(item, photo, epoch);
        }
        this.status(item.selected ? "Match found · tap its thumbnail to check details" : "Check the match · tap its thumbnail");
        this.sendClientTiming(item);
      } catch (error) {
        if (!this.active(epoch) || !this.items.includes(item)) return;
        item.status = "unresolved"; item.guess = "Recognition failed"; item.failed = true;
        item.error = error.name === "AbortError" ? "Recognition timed out. Retry this photo." : error.message;
        this.status("Couldn’t recognise this item · tap its thumbnail to retry");
      } finally {
        clock.stop(); this.controllers.delete(controller); item.waitingForSlot = false;
        this.releaseRecognition(item, controller);
        this.settle(item, "Recognition failed");
        if (this.active(epoch)) this.render();
        if (this.active(epoch) && item.autoAccept?.pending) this.autoAdd(item);
        if (this.active(epoch) && item.early?.sendAdd) { const chosen = item.early.sendAdd; item.early.sendAdd = null; this.quickAdd(item, chosen, {queued: true}); }
        if (this.active(epoch) && item.early?.notHere && !item.early.versionsOpened && this.editable(item)) {
          item.early.versionsOpened = true; this.openVersions(item);
        }
        if (this.active(epoch)) this.flushEarlyTaps(item);
      }
    }

    /* The early sheet: the free reader's card arrived before the paid answer. Shown at once in the scan's row,
       marked "Checking…"; ignored when it comes late (the paid answer is in) or twice. */
    showEarly(item, event, epoch) {
      if (event?.type !== "free" || !this.active(epoch) || !this.items.includes(item) || item.status !== "processing" || item.early) return;
      const data = event.data || {}, card = data.card || {};
      if (!card.number || !card.name) return;
      item.early = {card, printings: Array.isArray(data.printings) ? data.printings.slice(0, 12) : [], by: data.by || null,
        queued: null, taps: [], outcome: null, agreed: null, another: null, ask: false, unmatched: false};
      if (item.timing && !item.timing.firstCard) {
        item.timing.firstCard = (globalThis.performance || Date).now(); item.timing.firstCardBy = "free";
      }
      item.guess = card.name + " · " + card.number;
      this.render();
    }

    /* A tap on the early card before the paid answer: it waits ("Adding when checked…") and is sent only if the
       paid answer agrees (applyPaidToEarly); nothing is added from the free answer alone. */
    earlyChoose(item, printing) {
      const early = item.early;
      if (!early || item.status !== "processing" || early.queued) return;
      early.queued = printing ? {...printing} : {card: true};
      early.taps.push({shown_by: "free", action: printing && early.printings.length > 1 ? "version" : "add", before_paid: true});
      // Fable, 8 Dec: the seller never waits for the check. The row says "Adding when checked…" and the camera is
      // back for the next card at once; the add goes (or he is asked) when the paid answer arrives.
      if (this.view === "review" && !this.saving && !this.editBusy) { this.startCamera(); this.status("Adding when checked · scan the next card"); return; }
      this.render();
    }

    /* "Mine isn't here": no add is queued; every version of the card number (catalogue and library, with printing
       labels) opens as soon as the scan has its answer, where he picks his own. */
    earlyNotHere(item) {
      const early = item.early;
      if (!early || early.notHere) return;
      early.notHere = true; early.queued = null;
      early.taps.push({shown_by: "free", action: "not_here", before_paid: item.status === "processing"});
      if (item.status === "processing") { this.render(); return; }
      this.openVersions(item);
    }

    openVersions(item) {
      const number = item.early?.card?.number;
      if (!number || !this.editable(item)) return;
      this.openDetails(item);
      if (!this.edit || this.edit.item !== item) return;
      const edit = this.edit;
      this.details.replaceChildren(); this.details.classList.add("is-search");
      const header = node("header", "dr-scan-details-header");
      const title = node("h2", "", "All versions of No. " + number); title.id = "dr-scan-details-title";
      const searchInstead = button("Search instead", () => {
        edit.searchState = {query: number, system: "", language: "", sort: "newest", rows: [], cache: new Map()};
        this.openSearch();
      }, "dr-scan-versions-search");
      header.append(title, button("Back", () => this.renderDetails()));
      const message = node("p", "dr-scan-search-message", "Loading every version…");
      const results = node("div", "dr-scan-search-results dr-scan-versions");
      this.details.append(header, message, results, searchInstead);
      this.request("/api/v1/recognition/early-versions?number=" + encodeURIComponent(number)).then(data => {
        if (!this.active() || this.edit !== edit) return;
        const rows = data?.items || [];
        message.textContent = rows.length ? "Tap the version you have · compare the picture, set and label" : "No versions held for this number · search instead";
        for (const row of rows) {
          const candidate = this.searchCandidate(row);
          const choice = button("", () => this.chooseSearch(row), "dr-scan-search-result");
          choice.dataset.version = String(row.key || "");
          choice.append(this.thumb({selected: candidate}, "dr-scan-search-art", ownPicturesOnly(candidate)));
          const copy = node("span");
          copy.append(node("strong", "", row.name || number), node("small", "", meta({selected: candidate})));
          const words = [readable(row.printing_label), readable(row.set_name), readable(row.rarity)].filter(Boolean).join(" · ");
          if (words) copy.append(node("small", "dr-scan-version-label", words));
          choice.append(copy); results.append(choice);
        }
      }).catch(() => {
        if (this.active() && this.edit === edit) message.textContent = "Couldn't load the versions · search instead";
      });
    }

    /* The one place the paid answer meets a row the seller has already seen. Agree: nothing visible moves, a
       waiting add goes. Disagree: the early card stays first, the paid card is "Another possibility" below, and a
       waiting add is not sent: the seller is asked. Auto-accept never fires on a disagreement. */
    applyPaidToEarly(item) {
      const early = item.early;
      if (!early) return;
      early.paidArrived = true;
      const candidates = item.candidates || [];
      const top = candidates[0] || null;
      const byProvider = id => candidates.find(c => id && String(c.provider_id || snapshot(c).provider_id || "") === String(id));
      early.agreed = earlySameCard(top, early.card);
      if (early.agreed) {
        early.outcome = "agreed";
        if (early.queued) early.sendAdd = (early.queued.provider_id && byProvider(early.queued.provider_id)) || top;
        return;
      }
      early.outcome = "disagreed";
      early.another = top;
      const mine = candidates.find(candidate => earlySameCard(candidate, early.card));
      if (mine) {
        item.candidates = [mine, ...candidates.filter(candidate => candidate !== mine)];
        item.suggested = mine;
      } else {
        early.unmatched = true;
      }
      item.selected = null; item.autoAccept = null;
      if (item.status === "matched") item.status = "unresolved";
      if (early.queued) early.ask = true;
    }

    /* Taps on an early-sheet scan, kept with the run once it exists (whose card was on screen). */
    flushEarlyTaps(item) {
      const taps = item.early?.taps, runId = item.run?.id;
      if (!taps?.length || !runId) return;
      item.early.taps = [];
      for (const tap of taps) {
        this.request("/api/v1/recognition/runs/" + encodeURIComponent(runId) + "/early-tap", {method: "POST",
          body: JSON.stringify(tap)}).catch(() => { /* never affects scanning */ });
      }
    }

    /* Sends the photo; if the server says too many of this seller's scans are
       being read, waits and tries again (nothing was read or charged). */
    async resolveWithWait(photo, item, controller, force, epoch, clock = null) {
      let cutRetried = false;
      for (let attempt = 0; ; attempt++) {
        try {
          const body = force ? {image_data_url: photo, force_refresh: true} : {image_data_url: photo};
          if (item.captureQuality && item.photo === photo) body.capture_quality = item.captureQuality;
          const options = {method: "POST", signal: controller.signal, body: JSON.stringify(body)};
          // 8 Dec 2026: the early sheet asks for the answer as a stream (raw card scans only).
          if (this.earlyOn && item.mode === "RAW") Object.assign(options, {headers: {Accept: "text/event-stream"},
            readStream: readEventStream, onEvent: event => this.showEarly(item, event, epoch)});
          return await this.request("/api/v1/recognition/resolve", options);
        } catch (error) {
          // A cut stream (a dropped connection, a worker restart) is sent once more: the same photo returns its
          // stored run, so nothing is read or charged twice.
          if (error?.code === "STREAM_CUT" && !cutRetried && !controller.signal.aborted && this.active(epoch)) { cutRetried = true; continue; }
          // A page that cannot read a stream: this scanner stops asking for one and sends the photo once more (the
          // same photo returns its stored run: nothing is read or charged twice).
          if (error?.code === "STREAM_UNREADABLE" && this.earlyOn && !controller.signal.aborted && this.active(epoch)) {
            this.earlyOn = false; continue;
          }
          if (error?.status !== 429 || attempt >= 10 || controller.signal.aborted || !this.active(epoch)) throw error;
          clock?.stop();
          item.waitingForSlot = true;
          if (!item.quick) item.guess = "Waiting for a free reading slot…";
          this.render();
          await new Promise(resolve => setTimeout(resolve, 2000));
          item.waitingForSlot = false;
          if (controller.signal.aborted) throw error;
          clock?.start();
        }
      }
    }

    /* Quick guess: a reference-picture suggestion shown while the full
       reading runs. It is not a certain match (the server can only compare a
       window of reference pictures), never selects a card and nothing can be
       added from it. */
    quickLook(photo, item, controller, epoch) {
      this.request("/api/v1/recognition/quick-match", {method: "POST", signal: controller.signal,
        body: JSON.stringify({image_data_url: photo})}).then(data => {
        const quick = data?.quick_match, instant = window.DropRateScanInstant;
        if (!(instant ? instant.usable(quick) : quick?.catalogue_id) || !this.active(epoch) || !this.items.includes(item) || item.status !== "processing") return;
        item.quick = quick;
        // Package 24-D: provisional wording and picture live in scanner-instant.js.
        item.guess = instant ? instant.label(quick) : "Quick guess: " + quickName(quick) + " · checking…";
        this.render();
        if (item.timing && !item.timing.quickShown) item.timing.quickShown = Date.now();
      }).catch(() => { /* The full reading carries on without it. */ });
    }

    settleQuickMatch(item, top) {
      const quick = item.quick;
      if (!quick) return;
      const instant = window.DropRateScanInstant;
      if (instant ? instant.same(quick, top) : (top?.catalogue_id && top.catalogue_id === quick.catalogue_id)) {
        item.quickOutcome = "confirmed";
        return;
      }
      item.quickOutcome = "corrected";
      item.quickNote = "The quick guess (" + quickName(quick) + ") was not right. The full check found "
        + (top ? name({selected: top}) : "no match") + " instead. Check it before adding.";
    }

    async recogniseBook(photo, item, addItem) {
      const epoch = this.epoch;
      item.bookResult = null; item.status = "processing"; item.error = null; item.failed = false;
      item.guess = "Photo captured · identifying book…";
      if (addItem) this.items.push(item);
      this.inFlight += 1; this.status("Reading the book cover · you can capture the next book"); this.render();
      const controller = new AbortController(); this.controllers.add(controller);
      item.recognitionController = controller;
      const timeout = setTimeout(() => controller.abort(), 100000);
      try {
        const result = await this.request("/api/v1/owner/books/recognize", {method: "POST", signal: controller.signal,
          body: JSON.stringify({images: [photo], defer_research: true})});
        if (!this.active(epoch) || !this.items.includes(item)) return;
        this.acceptBookResult(item, result, photo, epoch);
      } catch (error) {
        if (!this.active(epoch) || !this.items.includes(item)) return;
        item.status = "unresolved"; item.guess = "Couldn’t read this book"; item.failed = true;
        item.error = error.name === "AbortError" ? "Book recognition timed out. Retry the photo in review." : error.message;
        this.status("Couldn’t read this book · tap its thumbnail to retry");
      } finally {
        clearTimeout(timeout); this.controllers.delete(controller); this.releaseRecognition(item, controller);
        this.settle(item, "Couldn’t read this book");
        if (this.active(epoch)) this.render();
      }
    }

    acceptBookResult(item, result, photo, epoch) {
      item.bookResult = result; item.status = "unresolved"; item.error = null;
      item.selected = null; item.suggested = null; item.candidates = [];
      const fields = result.fields || {};
      item.guess = result.status === "NEEDS_REVIEW" ? [fields.series_title || "Book details read",
        fields.issue_number ? (fields.system_code === "MANGA" ? "Vol. " : "#") + fields.issue_number : ""].filter(Boolean).join(" ") : "Book not recognised";
      if (result.status !== "NEEDS_REVIEW") item.error = (result.warnings || []).join(" ") || "Try a clearer cover or barcode photo.";
      this.status(result.status === "NEEDS_REVIEW" ? "Book recognised · review the cover and add your copy"
        : "Couldn’t read this book · tap its thumbnail to retry");
      if (researching(result)) {
        this.bookResearchQueue.push({item, result, photo, epoch}); this.drainBookResearch();
      }
    }

    drainBookResearch() {
      while (this.active() && this.researchInFlight < 2 && this.bookResearchQueue.length) {
        const job = this.bookResearchQueue.shift();
        if (!this.items.includes(job.item) || job.item.bookResult !== job.result || job.item.status === "added") continue;
        this.finishBookResearch(job);
      }
    }

    async finishBookResearch({item, result, photo, epoch}) {
      const controller = new AbortController(); this.controllers.add(controller);
      item.researchController = controller; this.researchInFlight++;
      const timeout = setTimeout(() => controller.abort(), 75000);
      const active = () => this.active(epoch) && this.items.includes(item) && item.bookResult === result
        && item.status !== "added" && !item.bookSavePending;
      try {
        const completed = await researchBook(this.request.bind(this), result, [photo], controller.signal);
        if (!active()) return;
        item.bookResult = completed;
        const fields = completed.fields || {};
        item.guess = [fields.series_title || "Book details read", fields.issue_number ?
          (fields.system_code === "MANGA" ? "Vol. " : "#") + fields.issue_number : ""].filter(Boolean).join(" ");
        window.DropRateBooks?.updateScan?.(item.id, completed);
      } catch (_) {
        if (!active()) return;
        item.bookResult = {...result, research:{status:"UNAVAILABLE", candidates:[],
          message:"Publisher cover lookup did not finish. Your book details are ready to review."}};
        window.DropRateBooks?.updateScan?.(item.id, item.bookResult);
      } finally {
        clearTimeout(timeout); this.controllers.delete(controller);
        if (item.researchController === controller) item.researchController = null;
        this.researchInFlight = Math.max(0, this.researchInFlight - 1);
        this.drainBookResearch(); if (this.active(epoch)) this.render();
      }
    }

    async artwork(image, item, candidate = selected(item)) {
      const epoch = this.epoch;
      if (!this.active(epoch)) { image.hidden = true; return; }
      const card = snapshot(candidate);
      const path = candidate?.reference_image_path || card.reference_image_path;
      const direct = candidate?.r2_image_url || candidate?.image_url || card.display_image_url || card.image_url;
      const runPath = item.run?.id && candidate?.id
        ? "/api/v1/recognition/runs/" + encodeURIComponent(item.run.id) + "/candidates/" + encodeURIComponent(candidate.id) + "/image" : null;
      const local = path?.startsWith("/api/v1/catalogue-browser/reference-image?") || (book(item) && path === bookCover(item)) ? path : runPath;
      const placeholder = image.parentElement?.querySelector(".dr-scan-image-placeholder");
      const captureLabel = image.parentElement?.querySelector(".dr-scan-capture-label");
      const missing = text => { image.hidden = true; if (placeholder) placeholder.textContent = text; if (captureLabel) captureLabel.hidden = true; };
      const scannedFallback = reason => {
        // An owned scan remains clearly labelled, including after its upload.
        // Saving a photo does not approve it or make it catalogue artwork.
        if (!this.active(epoch)) { missing(reason); return; }
        const photo = scanPreview(item);
        if (photo && image.dataset.scannedFallback !== "true") {
          image.dataset.scannedFallback = "true";
          image.alt = "Your scanned photo — reference artwork unavailable";
          image.title = "Scanned photo, not verified catalogue artwork";
          image.referrerPolicy = "no-referrer"; image.crossOrigin = "anonymous";
          image.addEventListener("error", () => missing(reason), {once: true});
          image.hidden = false; image.src = photo;
          // Before saving, the photo is standing in for a missing reference
          // picture: say so. A saved copy's own photo stays "Scan photo".
          if (captureLabel) { captureLabel.textContent = item.status === "added" ? "Scan photo" : "Your photo · no reference picture"; captureLabel.hidden = false; }
          return;
        }
        missing(reason);
      };
      if (!local) {
        if (direct && /^https:\/\//i.test(direct)) {
          image.addEventListener("error", () => scannedFallback("Image could not load"), {once: true});
          image.src = direct;
        } else scannedFallback("No verified reference artwork");
        return;
      }
      // The signed private R2 mirror (our own stored copy) is the fastest source for an exact provider printing;
      // the authenticated image proxy is its fallback. 8 Dec 2026 (live check): with a proxy route available, the
      // publisher's own URL is never tried first: some refuse cross-site loads and the picture drew late or blank.
      const own = candidate?.r2_image_url;
      if (own && /^https:\/\//i.test(own)) {
        image.addEventListener("error", () => {
          const retry = {...candidate, r2_image_url: null, image_url: null,
            candidate_snapshot: {...card, image_url: null, display_image_url: null}};
          this.artwork(image, item, retry);
        }, {once: true});
        image.src = own; return;
      }
      const key = local;
      // A picture that just failed is not asked for again on every redraw
      // (3 Dec 2026: 13 missing pictures were requested ~39 times each in
      // 3.5 minutes, each request holding a database connection).
      if (this.missingImages.has(key)) { scannedFallback("No reference picture"); return; }
      const failedAt = this.failedImages.get(key);
      if (failedAt && Date.now() - failedAt < IMAGE_RETRY_AFTER_MS) { scannedFallback("Image could not load · reopen to retry"); return; }
      if (!this.images.has(key)) {
        const controller = new AbortController(); this.controllers.add(controller);
        const timeout = setTimeout(() => controller.abort(), 12000);
        this.images.set(key, (async () => {
          try {
            let blob;
            if (path === local) blob = await this.requestImage(local, {signal: controller.signal});
            else {
              await this.ensureSession(epoch);
              if (!this.active(epoch)) return null;
              const response = await fetch(local, {headers: {Authorization: "Bearer " + this.options.session()?.access_token},
                cache: "no-store", signal: controller.signal});
              if (response.status === 404) this.missingImages.add(key);
              if (!response.ok || !/^image\/(jpeg|png|webp)$/i.test(response.headers.get("content-type")?.split(";")[0] || "")) return null;
              // 12 Dec 2026: an English card with no English picture anywhere may be shown with the Japanese
              // printing's picture (server flag): it is labelled, never passed off as the English card.
              if (response.headers.get("x-picture-language") === "Japanese") (this.standInImages ||= new Set()).add(key);
              blob = await response.blob();
              if (blob.size > 8 * 1024 * 1024) return null;
            }
            if (!blob || !this.active(epoch)) return null;
            const url = URL.createObjectURL(blob); this.objectUrls.add(url); return url;
          } catch (_) { return null; }
          finally { clearTimeout(timeout); this.controllers.delete(controller); }
        })());
      }
      const url = await this.images.get(key);
      if (!this.active(epoch)) return;
      if (url) {
        image.hidden = false; image.src = url;
        if (this.standInImages?.has(key)) {
          const label = image.parentElement?.querySelector(".dr-scan-capture-label");
          if (label) { label.textContent = "Japanese version shown"; label.hidden = false; label.dataset.standIn = "japanese"; }
          image.alt = (image.alt ? image.alt + " · " : "") + "Japanese version shown";
        }
      }
      else { this.images.delete(key); this.failedImages.set(key, Date.now()); scannedFallback("Image could not load · reopen to retry"); }
    }

    thumb(item, className = "dr-scan-thumb", candidate = selected(item), captured = false) {
      const cover = book(item) && bookCover(item);
      if (cover) candidate = {reference_image_path: cover};
      captured = captured || (book(item) && !cover);
      if (!captured && item.status !== "processing" && koreanOnly(item) && !koreanPrinting(candidate)) {
        const art = node("div", className + " dr-scan-korean-art");
        art.append(node("span", "dr-scan-image-placeholder dr-scan-korean-placeholder", KOREAN_NO_PICTURE));
        art.setAttribute("role", "img"); art.setAttribute("aria-label", KOREAN_NO_PICTURE);
        return art;
      }
      const wrap = node("div", className);
      const image = node("img"); image.alt = captured ? "Your scanned photo" : name({...item, selected: candidate});
      image.addEventListener("error", () => { image.hidden = true; this.recordEvent("THUMB_BLANK", {kind: captured ? "photo" : "reference"}); });
      const captureLabel = node("span", "dr-scan-capture-label", "Scan photo");
      captureLabel.hidden = !captured;
      wrap.append(node("span", "dr-scan-image-placeholder", captured ? "Photo cleared" : "Loading reference image…"), image, captureLabel);
      if (!captured && item.status === "processing" && item.quick && window.DropRateScanInstant?.showPicture(
        image, captureLabel, item.quick, () => this.active() ? scanPreview(item) : null)) return wrap;
      if (captured || item.status === "processing") {
        const photo = this.active() ? scanPreview(item) : null;
        if (photo) {
          image.referrerPolicy = "no-referrer"; image.crossOrigin = "anonymous";
          image.title = "Scanned photo, not verified catalogue artwork"; image.src = photo;
        } else { image.hidden = true; captureLabel.hidden = true; }
      }
      else this.artwork(image, item, candidate);
      return wrap;
    }

    /* Plan 17 WP-D: no tile may stay "processing" once its request has
       finished, whatever happened (lost session, early return, error). */
    settle(item, guess) {
      if (!this.items.includes(item) || item.status !== "processing") return;
      item.status = "unresolved"; item.failed = true; item.guess = guess;
      item.error ||= "This scan was interrupted. Tap it to try again.";
    }

    /* What the tray is really doing: being read, waiting, and finished scans
       that still need a person to check them. */
    /* One count for the bar and the end sheet (phone test 7 Dec 2026: the bar said 25 added + 2 ready
       + 5 to check, the sheet "29 identified · 3 to review", for 33 scans with one removed). */
    counts() {
      const waiting = item => ["processing", "queued"].includes(item.status);
      // Queued photos (and photos waiting for a free reading slot) are
      // counted apart from the ones being read now.
      const queued = this.items.filter(item => item.status === "queued"
        || (item.status === "processing" && item.waitingForSlot)).length;
      const added = this.items.filter(item => item.status === "added").length;
      // 6 Dec 2026: a save that failed was counted as "ready" (it still has its requests). It is
      // counted, and shown, as not added until a retry succeeds.
      const notAdded = this.items.filter(item => item.status === "save-error").length;
      const isReady = item => !waiting(item) && !["added", "save-error"].includes(item.status) && this.ready(item);
      const ready = this.items.filter(isReady).length;
      const reading = this.items.filter(waiting).length - queued;
      const toCheck = this.items.length - reading - queued - added - ready - notAdded;
      return {queued, added, notAdded, ready, reading, toCheck, isReady, removed: this.removed || 0};
    }

    progress() {
      const {queued, added, notAdded, ready, reading, toCheck, removed} = this.counts();
      return reading + " reading" + (queued ? " · " + queued + " waiting" : "") + " · " + toCheck + " to check · "
        + ready + " ready" + (added ? " · " + added + " added" : "") + (notAdded ? " · " + notAdded + " not added" : "")
        + (removed ? " · " + removed + " removed" : "");
    }

    /* Video review 4 Dec: the rows showed a suggestion's value while the
       footer said "Market value unavailable · 52 without a market value" (it
       counted every unconfirmed scan, in copies, against the number of scans).
       One count for every screen: money only for confirmed cards; scans still
       to check are counted apart, with how many show a value. */
    totals() {
      let value = 0, valued = 0, unknown = 0, copies = 0, toCheck = 0, toCheckValued = 0;
      for (const item of this.items) {
        if (!item.selected) {
          if (item.status === "processing" || item.status === "queued") continue;
          toCheck += 1;
          if (!graded(item) && !koreanOnly(item) && item.suggested && (item.suggested.market_value_minor != null || item.suggested.shared_price)) toCheckValued += 1;
          continue;
        }
        copies += item.quantity;
        if (valueOf(item) == null) unknown += item.quantity;
        else { value += Number(valueOf(item)) * item.quantity; valued += item.quantity; }
      }
      return {value: valued ? value : null, valued, unknown, copies, toCheck, toCheckValued};
    }

    editable(item) { return !this.saving && !this.editBusy && !item.requests && !["processing", "queued"].includes(item.status) && !(book(item) && item.status === "added"); }
    // A scan whose save the server definitely refused (nothing was saved) can
    // be removed; one that may have saved (timeout, network, conflict) stays
    // locked so a retry can never add a second copy. 3 Dec 2026 video review:
    // five refused scans could neither be saved nor removed.
    removable(item) { return !this.saving && !this.editBusy && !item.bookSavePending
      && (!item.requests || item.status === "added" || (item.status === "save-error" && item.saveRefused))
      && this.items.includes(item); }
    releaseRecognition(item, controller) {
      if (item.recognitionController === controller) {
        item.recognitionController = null; this.inFlight = Math.max(0, this.inFlight - 1);
        queueMicrotask(() => this.drainRecognition());
      }
    }
    removeControl(item, className = "dr-scan-text-button") {
      const control = button(item.status === "added" ? "Dismiss scan" : "Remove scan", () => this.remove(item), className);
      control.disabled = !this.removable(item);
      control.setAttribute("aria-label", (item.status === "added" ? "Dismiss saved scan: " : "Remove scan: ") + name(item));
      control.title = item.saveRefused && item.status === "save-error" ? "This scan could not be saved; remove it from the queue"
        : item.bookSavePending || (item.requests && item.status !== "added")
        ? "Check the pending save before removing this scan" : item.status === "added" ? "Remove from this queue; your collection copy stays saved" : "Remove from scan queue";
      return control;
    }
    ready(item) { return !book(item) && !koreanBlocked(item) && Boolean(item.requests
      || (graded(item) && !item.selected && unlistedReady(item.unlisted) && gradeValid(item) && item.status === "matched")
      || (item.selected?.catalogue_id && item.status === "matched" && !pickBlocks(item)
      && (graded(item) ? gradeValid(item) && item.quantity === 1 : (usableRun(item) || searchPickOnFailed(item, item.searchSelected)) && (!item.condition || conditions.includes(item.condition))))); }

    scanPhoto(item) {
      if (this.options.role !== "seller" || !window.DropRateScanPhotos || !item.photo) return item.photoDraft || null;
      if (!item.photoDraft || (!item.photoDraft.asset && item.photoDraft.dataUrl !== item.photo)) {
        item.photoDraft = window.DropRateScanPhotos.create(item.photo);
      }
      return item.photoDraft;
    }

    async saveScanPhoto(item, epoch = this.epoch) {
      const draft = this.scanPhoto(item);
      if (!draft || !window.DropRateScanPhotos) return;
      const limited = async (path, options = {}) => {
        const limit = timeoutSignal(PHOTO_TIMEOUT_MS);
        try { return await this.request(path, {...options, signal: limit.signal}); }
        catch (error) { throw error.name === "AbortError" && this.active(epoch) ? new Error(PHOTO_SLOW) : error; }
        finally { limit.done(); }
      };
      const result = await window.DropRateScanPhotos.attach({request: limited,
        inventory: item.requests?.[0]?.result?.inventory, drafts: [draft], active: () => this.active(epoch)});
      if (!this.active(epoch)) return;
      item.photoPending = !result.complete;
      item.photoError = result.failed.map(failure => failure.message).join(" ");
      if (result.complete) { item.photo = null; draft.dataUrl = null; }
    }

    async retryScanPhoto(item) {
      if (this.saving || !this.active() || item.status !== "added" || !item.photoPending || item.photoUploading) return;
      const epoch = this.epoch; this.saving = true; this.renderReview();
      try { await this.saveScanPhoto(item, epoch); }
      catch (error) { if (this.active(epoch)) item.photoError = error.message; }
      finally {
        if (this.active(epoch)) {
          this.saving = false; this.render();
          const pending = this.items.filter(copy => copy.photoPending).length;
          let message = pending
            ? `${pending} ${pending === 1 ? "photo still needs" : "photos still need"} retrying; the items are already saved.`
            : "Photo saved for review. Your item is in your collection.";
          if (this.items.some(copy => copy.requests && copy.status !== "added")) message += " Some item saves still need retrying.";
          this.find(".dr-scan-save-message").textContent = message;
          this.status(message);
        }
      }
    }

    render() {
      const totals = this.totals();
      const strip = this.find(".dr-scan-strip"); strip.replaceChildren();
      const settingsMarker = this.settingsMarker(); if (settingsMarker) strip.append(settingsMarker);
      if (!this.items.length) strip.append(node("p", "dr-scan-strip-empty", "Your scans will appear here"));
      if (this.waiting) this.renderWaiting();
      for (const item of [...this.items].reverse()) {
        const autoAdded = Boolean(item.autoAccept) && item.status === "added";
        const tile = button("", () => autoAdded ? this.undoAuto(item, {reopen: true}) : this.openDetails(item), "dr-scan-tile " + item.status
          + (item.status === "processing" && item.quick ? " provisional" : ""));
        tile.disabled = autoAdded ? this.saving || this.editBusy : !this.editable(item);
        tile.setAttribute("aria-label", (item.status === "queued" ? "Photo queued" : item.status === "processing" ? "Recognising item" : "Review " + name(item)));
        tile.append(this.thumb(item));
        const copy = node("span", "dr-scan-tile-copy");
        copy.append(node("strong", "", item.status === "processing" ? item.guess : name(item)));
        if (item.status === "processing" && item.early) copy.append(node("span", "dr-scan-early-checking", item.early.queued ? "Adding when checked…" : "Checking…"));
        const card = snapshot(selected(item));
        if (!["processing", "queued"].includes(item.status)) copy.append(node("span", "", card.card_number || card.product_code || ""),
          node("span", "", book(item) ? (item.status === "added" ? "Added to collection" : researching(item.bookResult) ? "Finding publisher cover…" : item.failed ? "Tap to retry" : bookCoverVerified(item) ? "Review and add" : "Review publisher cover")
            : koreanBlocked(item) && item.status !== "added" ? "Recognised only · not for sale"
            : koreanKeepable(item) && item.status !== "added" ? "Korean · keep only, not for sale"
            : item.status === "unresolved" ? (item.failed ? (graded(item) ? "Tap to enter certificate" : "Tap to retry") : checkMatchText(item))
            : item.autoAccept && item.status === "added" ? "Added automatically · tap to change"
            : item.status === "save-error" ? "Not added · tap to see why" : priceText(item)));
        if (item.quickOutcome === "corrected" && item.status !== "processing") copy.append(node("span", "dr-scan-quick-corrected", "Corrected after full check"));
        tile.append(copy);
        const queued = node("div", "dr-scan-queued"), remove = this.removeControl(item, "dr-scan-remove-queued");
        remove.innerHTML = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5"/></svg>';
        queued.append(tile, remove); strip.append(queued);
      }
      this.find(".dr-scan-total").textContent = this.progress()
        + (this.mode === "COMIC" && this.researchInFlight ? " · finding covers" : "")
        + (this.mode !== "COMIC" && totals.value != null ? " · " + money(totals.value) : "");
      this.find('[data-action="next"]').disabled = !this.items.length;
      this.find('[data-action="capture"]').disabled = this.atCapacity() || !this.stream;
      this.find('[data-action="gallery"]').disabled = mobileScannerOnly() || this.atCapacity();
      this.dialog.querySelectorAll('[data-mode]').forEach(control => { control.disabled = this.processing || this.saving; });
      this.find('[data-action="certificate"]').disabled = this.saving;
      if (this.view === "review") this.renderReview();
    }

    showReview() {
      if (this.editBusy || this.saving) return;
      this.closeDetails(); this.stopCamera();
      this.view = "review"; this.camera.hidden = true; this.review.hidden = false;
      this.review.inert = false;
      this.renderReview();
      this.find('[data-action="back"]').focus();
    }

    renderReview() {
      const list = this.find(".dr-scan-review-list"); list.replaceChildren();
      for (const item of [...this.items].reverse()) {
        const row = node("article", "dr-scan-review-item " + item.status);
        row.append(node("h3", "", item.status === "queued" ? "Photo queued" : item.status === "processing"
          ? (item.early ? item.early.card.name : "Recognising…") : name(item)), node("p", "dr-scan-card-meta", meta(item)));
        if (item.early) row.append(this.earlyBlock(item));
        const readBlock = readNumberBlock(item);
        if (readBlock) row.append(readBlock);
        // Phone test 6 Dec 2026: scoring sits at the top of the result, never below the photo choice.
        if (this.scoreShown(item)) row.append(this.scoreRow(item));
        const body = node("div", "dr-scan-review-body"), reviewThumb = this.thumb(item, "dr-scan-review-thumb");
        // 21 Dec 2026: a slab's tile shows its card drawn as a slab (server switch; slab-frame.js).
        if (graded(item)) { this.slabViewWanted(item); this.slabDress(reviewThumb, item); }
        body.append(reviewThumb);
        const copy = node("div", "dr-scan-review-copy");
        copy.append(node("strong", "dr-scan-card-value", priceText(item)));
        // Plan 31 (13 Dec 2026): a card on the wanted list gets one line of text under its price. Never a step.
        const wantedTile = item.status === "queued" || item.status === "processing" ? null : this.wantedNote(item, selected(item));
        if (wantedTile) copy.append(wantedTile);
        // 12 Dec 2026 (375x812): the tile's Sell block sits right under the price, above the details and Add.
        const sellSlot = node("div", "dr-scan-sell-slot"); copy.append(sellSlot);
        const fields = node("dl");
        const card = snapshot(selected(item));
        const bookFields = item.bookResult?.fields || {};
        const details = book(item) ? [["Type", bookFields.system_code === "MANGA" ? "Manga" : "Comic / book"],
          ["Printing", bookFields.printing_number || "Check your copy"],
          ["Copy details", item.status === "added" ? "Confirmed in book review" : "Review edition, condition and any grading label"], ["Quantity", 1]] : [["Variant", shownVariant(card) || card.art_treatment || card.sealed_product_type || "—"],
          ["Type", graded(item) ? item.grading_company + " " + item.grade : sealed(item) ? "Sealed product" : "Ungraded card"],
          [graded(item) ? "Certificate" : "Condition", graded(item) ? item.certificate_number : sealed(item) ? "Sealed" : item.condition || "Not recorded"], ["Quantity", item.quantity]];
        for (const [label, value] of details) {
          fields.append(node("dt", "", label), node("dd", "", value));
        }
        copy.append(fields);
        const psaCheck = this.psaCheckBlock(item);
        if (psaCheck) copy.append(psaCheck);
        if (graded(item)) {
          const slabPicture = this.slabPictureNode(item, "tile");
          if (slabPicture) copy.append(slabPicture);
        }
        const photoDraft = !book(item) ? this.scanPhoto(item) : null;
        if (photoDraft && item.status !== "added") {
          copy.append(window.DropRateScanPhotos.choice(photoDraft, {disabled: this.saving || Boolean(item.requests)}));
          copy.append(node("p", "dr-scan-photo-note", item.quantity > 1
            ? "Your photo is saved to the first copy. Other copies need their own photos."
            : "Adding confirms you can use this photo for selling. It will be saved to this copy for review."));
        }
        if (this.quickAddable(item)) {
          const sellBlock = this.scanSellBlock(item);           // Plan 27: under the price, when the sell check says SELL
          if (sellBlock) sellSlot.append(sellBlock);
          const sellHolds = this.scanSellHolds(item);
          const tied = versionChoices(item);
          if (tied.length > 1) {
            const pick = node("div", "dr-scan-quick-choice");
            pick.append(node("p", "dr-scan-review-note", "Which version is it? Tap the one that matches your card."));
            const versions = node("div", "dr-scan-version-row"), shownLabels = versionLabels(tied);
            this.sendVersionChoice(item, tied.length, null);
            tied.forEach((candidate, index) => {
              const choice = button("", () => { this.sendVersionChoice(item, tied.length, index + 1, versionLabel(candidate));
                if (item.scanSell?.answer?.offer === "VERSIONS") this.scanSellVersion(item, candidate); else this.quickAdd(item, candidate); },
                "dr-scan-version-choice");
              choice.append(this.thumb(item, "dr-scan-version-thumb", ownPicturesOnly(candidate)), node("span", "dr-scan-version-label", shownLabels.get(candidate)));
              choice.setAttribute("aria-label", name({selected: candidate}) + " · " + shownLabels.get(candidate) + " · " + (meta({selected: candidate}) || ""));
              choice.dataset.quickChoice = "true"; choice.disabled = this.saving || sellHolds; versions.append(choice);
            });
            pick.append(versions); copy.append(pick);
          } else {
            const add = button("Add", () => this.quickAdd(item, item.suggested), "dr-scan-primary");
            add.dataset.quickAdd = "true"; add.disabled = this.saving || sellHolds; copy.append(add);
          }
          const more = button("Edit details", () => this.openDetails(item), "dr-scan-text-button");
          more.dataset.editDetails = "true"; more.disabled = !this.editable(item); copy.append(more);
        } else if (koreanBlocked(item) && item.status !== "added") {
          // 7 Dec 2026: no Add that cannot add. The reason is said below the card; the details stay viewable.
          const view = button("View details", () => this.openDetails(item), "dr-scan-text-button");
          view.dataset.koreanDetails = "true"; view.disabled = !this.editable(item); copy.append(view);
        } else {
          // Plan 27 (owner, 11 Dec: Sell is always there on a sellable raw card): a card already chosen (Right, or a
          // version picked) is no longer a quick Add, yet it is still offered for sale, above its Add link.
          const sellable = item.status === "matched" && this.sellableChosen(item);
          const sellBlock = sellable ? this.scanSellBlock(item) : null;
          if (sellBlock) sellSlot.append(sellBlock);
          const edit = button(book(item) ? "Review book details" : item.status === "unresolved" ? "Confirm match" : "Add to collection", () => this.openDetails(item));
          edit.disabled = !this.editable(item) || (sellable && this.scanSellHolds(item)); copy.append(edit);
        }
        // Plan 27: once Sell has added the card, its block ("On sale at £X · Stop selling") stays on the tile.
        if (!this.quickAddable(item) && item.scanSell?.done && item.scanSell.block && !sellSlot.contains(item.scanSell.block))
          sellSlot.append(item.scanSell.block);
        copy.append(this.removeControl(item));
        if (item.status === "added") copy.append(node("span", "dr-scan-added", item.autoAccept ? "Added automatically" : "Added to collection"));
        if (item.status === "added" && item.finishPick && window.DropRateFinishPick?.needed(item.finishPick)) {
          copy.append(window.DropRateFinishPick.render(item.finishPick, {className: "dr-scan-finish-pick",
            request: (url, options) => this.request(url, options), onDone: () => { item.finishPick = null; }}));
        }
        if (item.status === "added" && item.autoAccept) {
          const undo = button("Undo", () => this.undoAuto(item), "dr-scan-text-button");
          undo.dataset.autoUndo = "true"; undo.disabled = this.saving || this.editBusy; copy.append(undo);
        }
        if (item.photoUploading) copy.append(node("p", "dr-scan-photo-note", "Photo uploading… you can keep going."));
        else if (item.photoPending) {
          copy.append(node("p", "dr-scan-item-error", "Item added. " + (item.photoError || "Its photo still needs saving.")));
          const retryPhoto = button("Retry photo", () => this.retryScanPhoto(item));
          retryPhoto.disabled = this.saving; copy.append(retryPhoto);
        } else if (photoDraft?.asset) copy.append(node("p", "dr-scan-photo-note", "Scan photo saved · awaiting selling review"));
        if (item.error) copy.append(node("p", "dr-scan-item-error", item.error));
        if (koreanOnly(item)) copy.append(node("p", "dr-scan-review-note dr-scan-korean-note",
          koreanKeepable(item) ? KOREAN_KEEP_NOT_SELL : KOREAN_NOT_FOR_SALE));
        if (item.pick && item.pick.state !== "saved" && !item.requests) {
          const pickHost = node("div", "dr-scan-pick-notice"); this.pickNotice(pickHost, item); copy.append(pickHost);
        }
        body.append(copy); row.append(body); list.append(row);
      }
      const totals = this.totals();
      this.find(".dr-scan-review-total").textContent = totals.value == null ? "No confirmed value yet"
        : (totals.unknown ? "Known value: " : "Total value: ") + money(totals.value);
      // Identified = added or ready, as the bar counts them (books keep their own rule).
      const shown = this.counts();
      const identified = item => item.status === "added" || shown.isReady(item) || (book(item) && item.status !== "save-error"
        && (item.selected || (item.bookResult?.status === "NEEDS_REVIEW"
          && item.bookResult.fields?.series_title && item.bookResult.fields?.issue_number)));
      const missingCondition = this.items.filter(item => item.selected && !graded(item) && !sealed(item) && !item.condition).length;
      const matched = this.items.filter(identified).length;
      const unresolved = this.items.length - matched;
      this.find(".dr-scan-review-count").textContent = matched + " identified " + (matched === 1 ? "scan" : "scans") +
        (unresolved ? " · " + unresolved + " to review" : "") + (shown.removed ? " · " + shown.removed + " removed" : "")
        + (missingCondition ? " · condition can be added later" : "") +
        (totals.unknown ? " · " + totals.unknown + " identified without a market value" : "")
        + (totals.toCheckValued ? " · " + totals.toCheckValued + " to check show a value" : "") + ".";
      const done = this.items.length && this.items.every(item => item.status === "added");
      const retry = this.items.some(item => item.requests && item.status !== "added");
      const save = this.find('[data-action="save"]');
      const reviewBook = this.items.find(item => book(item) && this.editable(item));
      const ready = this.items.some(item => item.status !== "added" && this.ready(item));
      // Video review 4 Dec: with 55 cards waiting, one comic scan turned the
      // bulk button into "Review book details". The book prompt is only for a
      // list of books; with cards waiting and none ready, the button points to
      // each card's own one-tap Add instead of offering an action it cannot do.
      const cardsWaiting = this.items.filter(item => !book(item) && item.status !== "added" && !item.requests).length;
      const bookOnly = Boolean(reviewBook) && !cardsWaiting;
      const koreanWaiting = this.items.filter(item => koreanBlocked(item) && item.status !== "added" && !item.requests).length;
      save.textContent = this.saving ? "Adding…" : done ? "View collection" : retry ? "Retry remaining saves"
        : ready ? "Add to collection" : bookOnly ? "Review book details"
        : cardsWaiting && koreanWaiting === cardsWaiting ? KOREAN_CANNOT_ADD
        : cardsWaiting ? "Choose each card above" : "Add to collection";
      save.disabled = this.saving || !this.items.length || (!done && !retry && !ready && !bookOnly);
      this.find('[data-action="back"]').disabled = this.saving;
      this.review.querySelector('[data-action="close"]').disabled = this.saving;
    }

    /* Scan test 4 Dec: how long the seller waited, by stage, kept with the
       run's capture record (the server measures only its own part). Sent once
       per run, after the result is drawn; never affects scanning. */
    sendClientTiming(item) {
      const t = item.timing, runId = item.run?.id;
      if (!t || !runId || t.sent || !t.captured || !t.requested || !t.answered) return;
      t.sent = true;
      const span = (from, to) => Math.max(0, Math.min(600000, Math.round(to - from)));
      const send = () => {
        if (!this.active()) return;
        const body = {capture_to_request: span(t.captured, t.requested), request_to_response: span(t.requested, t.answered),
          response_to_render: span(t.answered, Date.now()), quick_shown_at: t.quickShown ? span(t.captured, t.quickShown) : null};
        if (t.preRead) body.pre_read = t.preRead;
        if (t.preReadStats) body.pre_read_stats = t.preReadStats;
        // Whether this scan ran with the server's settings or the scanner's defaults (and why).
        if (this.settingsSource) body.settings = this.settingsSource;
        if (this.settingsStatus) body.settings_status = this.settingsStatus;
        if (this.earlyOn) {
          // The phone's own clock only: shutter to the first card drawn (never against the server's clock).
          const now = (globalThis.performance || Date).now();
          if (!t.firstCard) { t.firstCard = now; t.firstCardBy = "paid"; }
          const early = item.early;
          body.early = {first_card_ms: span(t.capturedClock ?? t.firstCard, t.firstCard), first_card_by: early ? "free" : "paid",
            shown_early: Boolean(early), printings: early ? early.printings.length : 0,
            acted_before_paid: Boolean(early?.queued), agreed: early ? Boolean(early.agreed) : null};
        }
        this.request("/api/v1/recognition/runs/" + encodeURIComponent(runId) + "/client-timing", {method: "POST",
          body: JSON.stringify(body)}).catch(() => { /* Timing never affects scanning. */ });
      };
      (globalThis.requestAnimationFrame || (callback => setTimeout(callback, 0)))(send);
    }

    /* Scan test 4 Dec: one tap scores each result, so a test session scores
       itself. "Right" saves the first suggestion as the seller's answer (the
       same record a tap on it makes; adding still waits for Add). "Wrong"
       opens the card's other choices and search; the answer is whatever is
       then chosen, or "none of these" if the scan is removed. */
    scoreable(item) {
      return Boolean(item.suggested) && !book(item) && !graded(item) && item.status !== "added" && !item.requests
        && usableRun(item) && !(item.pick && item.pick.state === "saved");
    }

    /* Phone test 6 Dec 2026: Right / Wrong was only in the review list, so a seller who opens
       results from the tile never saw it, and it vanished once an answer was saved. It is now at
       the top of every result that shows a suggested card, on any account, also after Add, and
       each tap is kept on the scan (/score) apart from the answer. */
    scoreShown(item) {
      return Boolean(item.suggested) && !book(item) && !graded(item) && usableRun(item) && !item.failed;
    }

    scoreRow(item) {
      const score = node("div", "dr-scan-score");
      const ask = node("p", "dr-scan-score-ask", item.scoreState === "failed" ? "Score not saved · tap again"
        : item.score ? "Scored: " + item.score + (item.scoreState === "saved" ? " · saved" : "") : "Was the first suggestion right?");
      const right = button("Right", () => this.scoreRight(item), "dr-scan-score-right");
      const wrong = button("Wrong", () => this.scoreWrong(item), "dr-scan-score-wrong");
      right.dataset.score = "right"; wrong.dataset.score = "wrong";
      right.disabled = this.saving || Boolean(item.requests) || this.addedOther(item);
      wrong.disabled = this.saving || Boolean(item.requests);
      right.setAttribute("aria-pressed", String(item.score === "right")); wrong.setAttribute("aria-pressed", String(item.score === "wrong"));
      right.setAttribute("aria-label", "Right: " + name({...item, selected: item.suggested}) + " is this card");
      wrong.setAttribute("aria-label", "Wrong: " + name({...item, selected: item.suggested}) + " is not this card");
      const buttons = node("div", "dr-scan-score-buttons"); buttons.append(right, wrong);
      score.append(ask, buttons);
      return score;
    }

    // Added as another card than our first suggestion: "Right" would contradict the answer.
    addedOther(item) {
      const chosen = item.selected, first = item.suggested;
      return item.status === "added" && Boolean(chosen) && Boolean(first) && chosen !== first
        && !(chosen.catalogue_id && chosen.catalogue_id === first.catalogue_id) && String(chosen.id) !== String(first.id);
    }

    /* Test 6 Dec 2026: the "Which version?" row is counted on the scan (shown once, then the pick),
       so a test shows how often it appeared and what was chosen. Never affects scanning. */
    sendVersionChoice(item, shown, picked, label = null) {
      const runId = item.run?.id;
      if (!runId || (picked == null && item.versionShownSent === shown)) return;
      if (picked == null) item.versionShownSent = shown;
      const body = {shown, picked, label: label ? String(label).slice(0, 60) : null};
      this.request("/api/v1/recognition/runs/" + encodeURIComponent(runId) + "/version-choice", {method: "POST",
        body: JSON.stringify(body)}).catch(() => { /* Counting never affects scanning. */ });
    }

    sendScoreTap(item, tap) {
      const runId = item.run?.id;
      if (!runId) return;
      item.scoreState = "saving";
      this.request("/api/v1/recognition/runs/" + encodeURIComponent(runId) + "/score", {method: "POST", body: JSON.stringify({tap})})
        .then(() => { item.scoreState = "saved"; }, () => { item.scoreState = "failed"; })
        .finally(() => { if (this.active()) this.refreshScore(item); });
    }

    refreshScore(item) {
      this.render();
      if (this.edit?.item === item && !this.sheet.hidden && !this.details.classList.contains("is-search")) this.renderDetails();
    }

    scoreRight(item) {
      if (!this.scoreShown(item) || this.saving || item.requests || this.addedOther(item)) return;
      item.score = "right";
      this.sendScoreTap(item, "RIGHT");
      if (this.scoreable(item)) this.recordPick(item, item.suggested, {fromSearch: false});
      this.refreshScore(item);
    }

    scoreWrong(item) {
      if (!this.scoreShown(item) || item.requests) return;
      item.score = "wrong";
      this.sendScoreTap(item, "WRONG");
      if (item.status === "added") { this.refreshScore(item); return; }
      if (!(this.edit?.item === item && !this.sheet.hidden)) this.openDetails(item);
      if (this.edit?.item === item) { this.edit.showAlternatives = true; this.renderDetails(); }
    }

    /* One tap adds the suggestion with details filled from the scan. Not for
       slabs (certificate and grade are on the label), sealed items (identity
       review), books, a failed reading, or a finish a photo cannot show. */
    quickAddable(item) {
      const candidate = item.suggested;
      return Boolean(candidate) && !koreanBlocked(item) && this.editable(item) && !book(item) && !graded(item) && item.mode !== "SEALED"
        && item.status === "unresolved" && !item.failed && !item.requests && usableRun(item)
        && !sealed({selected: candidate}) && !(storageCandidate(candidate) && !candidate.catalogue_id
          && storageFinishes(candidate).length)
        && !(item.pick && item.pick.state === "failed");
    }

    async autoAdd(item) {
      if (!item.autoAccept?.pending || !this.items.includes(item) || item.requests || item.status === "added") return;
      if (this.saving || this.editBusy) return; // picked up when the current save ends (saveAll)
      const candidate = (item.candidates || []).find(row => String(row.id) === String(item.autoAccept.candidateId));
      if (!candidate) { item.autoAccept = null; this.render(); return; }
      item.autoAccept.pending = false;
      // A card-library printing is linked into the catalogue first, exactly as
      // a seller's own tap on it does (the server checks it is that printing).
      let chosen = candidate, linkedBySearch = false;
      if (!candidate.catalogue_id) {
        this.editBusy = true;
        try {
          const linked = await this.linkCandidate(item, candidate, false);
          chosen = linked.candidate; linkedBySearch = Boolean(linked.bySearch);
        } catch (_) {
          item.autoAccept = null; this.render(); return;
        } finally { this.editBusy = false; }
        if (!this.active() || !this.items.includes(item)) return;
      }
      Object.assign(item, {selected: chosen, searchSelected: linkedBySearch, pickedFromSearch: false, status: "matched", error: null,
        quantity: Number.isInteger(item.quantity) && item.quantity >= 1 ? item.quantity : 1});
      await this.saveAll([item]);
      // Refused by the server's own check (or any failure): it becomes an
      // ordinary scan to choose, and nothing was added.
      if (item.status === "save-error" && !(item.requests || []).some(pending => pending.result)) {
        Object.assign(item, {status: "unresolved", selected: null, requests: null, feedback: null, feedbackSaved: false,
          autoAccept: null, error: null, saveRefused: false});
        this.render();
      }
    }

    /* One tap undoes an automatic add: the copy is withdrawn (its history is
       kept) and the scan goes back to "choose the card". */
    async undoAuto(item, {reopen = false} = {}) {
      const saved = (item.requests || []).map(pending => pending.result?.inventory).filter(row => row?.id);
      if (!item.autoAccept || item.status !== "added" || !saved.length || this.saving || this.editBusy) return false;
      this.editBusy = true; this.render();
      try {
        for (const copy of saved) {
          await this.saveRequest("/api/v1/owner/inventory/" + encodeURIComponent(copy.id) + "/withdraw",
            {method: "POST", body: JSON.stringify({version: copy.version})});
        }
        Object.assign(item, {status: "unresolved", selected: null, requests: null, feedback: null, feedbackSaved: false,
          autoAccept: null, autoUndone: true, error: null, pick: null, photoDraft: null});
        this.status("Undone · choose the right card");
      } catch (error) {
        item.error = "Not undone: " + (error.message || "please try again.");
        return false;
      } finally { this.editBusy = false; this.render(); }
      if (reopen) this.openDetails(item);
      return true;
    }

    /* A version tile's picture, through our own image proxy (the publisher's site refuses cross-site loads). Fetched
       once per picture, kept across redraws; nothing shown rather than a broken image. */
    tilePicture(printing) {
      const img = node("img", "dr-scan-version-thumb"); img.alt = ""; img.hidden = true;
      const path = printing?.reference_image_path;
      if (!path || !path.startsWith("/api/v1/catalogue-browser/reference-image?") || this.missingImages.has(path)) return img;
      if (!this.images.has(path)) {
        this.images.set(path, this.requestImage(path).then(blob => {
          const url = URL.createObjectURL(blob); this.objectUrls.add(url); return url;
        }).catch(() => { this.missingImages.add(path); return null; }));
      }
      this.images.get(path).then(url => { if (url && this.active()) { img.src = url; img.hidden = false; } });
      return img;
    }

    earlyBlock(item) {
      const early = item.early, block = node("div", "dr-scan-early");
      block.dataset.early = early.outcome || "checking";
      if (item.status === "processing") {
        block.append(node("p", "dr-scan-early-checking", "No. " + early.card.number + " · Checking…"));
        if (early.queued) {
          block.append(node("p", "dr-scan-review-note", "Adding when checked…"));
        } else if (early.printings.length > 1) {
          // No version is preselected (Fable, 8 Dec): the seller taps the one in hand.
          block.append(node("p", "dr-scan-review-note", "Which version is it? Tap the one that matches your card."));
          const row = node("div", "dr-scan-version-row");
          for (const printing of early.printings) {
            const choice = button("", () => this.earlyChoose(item, printing), "dr-scan-version-choice");
            choice.append(this.tilePicture(printing));
            // 8 Dec 2026 (live check): the label is what a seller can read: the printing label, the set's name and the
            // rarity, never the library's internal set number.
            const label = earlyTileLabel(printing, early.printings);
            choice.append(node("span", "dr-scan-version-label", label));
            choice.dataset.earlyChoice = String(printing.provider_id || ""); choice.disabled = this.saving; row.append(choice);
          }
          block.append(row);
        } else {
          const add = button("Add", () => this.earlyChoose(item, early.printings[0] || null), "dr-scan-primary");
          add.dataset.earlyAdd = "true"; add.disabled = this.saving; block.append(add);
        }
        if (early.notHere) {
          block.append(node("p", "dr-scan-review-note", "Every version of No. " + early.card.number + " opens when the check finishes…"));
        } else if (!early.queued) {
          // Fable, 8 Dec: the true printing was not among the tiles on 4 of 43 replayed scans. Always a way out.
          const notHere = button("Mine isn't here", () => this.earlyNotHere(item), "dr-scan-early-not-here");
          notHere.dataset.earlyNotHere = "true"; notHere.disabled = this.saving; block.append(notHere);
        }
        return block;
      }
      if (early.outcome === "disagreed") {
        if (early.ask) block.append(node("p", "dr-scan-doubt", "Check this one: the full check suggests another card. Nothing was added."));
        if (early.unmatched) block.append(node("p", "dr-scan-review-note", "The first card shown (" + early.card.name + " · "
          + early.card.number + ") isn't in this scan's list: search for it if that is your card."));
        if (early.another) {
          const other = node("div", "dr-scan-early-another");
          other.append(node("p", "dr-scan-review-note", "Another possibility: " + name({selected: early.another})));
          const add = button("Add this one", () => this.quickAdd(item, early.another), "dr-scan-text-button");
          add.dataset.anotherAdd = "true"; add.disabled = this.saving || !this.quickAddable(item); other.append(add);
          block.append(other);
        }
      }
      return block;
    }

    /* PSA certificate look-up on a scanned slab (11 Dec 2026), from psa-scan-check.js. Graded tiles only, once the slab
       reading is in; the block is made once per run and kept on the item, so redraws move the same element and its one
       look-up is never repeated. The server decides from our own scan whether there is anything to show; otherwise the
       block stays hidden and the tile is as before. Its contents are never read here: nothing from PSA enters the
       scanner's state. */
    /* 12 Dec 2026, agreed with 24-J: static/slab-picture.js shows the grader's own photo of a verified slab, fetched
       from our own route (never the grader's address). render(ctx) is synchronous and never throws; its node says
       ready (dataset.ready, "slabpicture:ready") once the picture has loaded, and stays hidden otherwise. One node per
       place (sheet, tile), kept per slab run and certificate, so redraws reuse it. */
    slabPictureNode(item, place) {
      const module = window.DropRateSlabPicture;
      if (!graded(item) || typeof module?.render !== "function" || ["queued", "processing"].includes(item.status)) return null;
      const runId = item.slabRunId || item.run?.id;
      const provider = item.slabRecord?.provider || item.grading_company, certificate = item.slabRecord?.certificate || item.certificate_number;
      if (!runId || !provider || !certificate) return null;
      const key = [runId, provider, certificate].join(":");
      if (item.slabPicture?.key !== key) item.slabPicture = {key};
      if (!(place in item.slabPicture)) {
        try {
          item.slabPicture[place] = module.render({runId, provider, certificate, verified: item.slabRecord?.verified === true,
            session: this.options.session}) || null;
        } catch { item.slabPicture[place] = null; }
      }
      return item.slabPicture[place];
    }

    /* 21 Dec 2026: asks once how this slab is shown (drawn as a slab, and its value). When the answer arrives the
       tiles are redrawn and the open sheet's picture and price are updated in place, so nothing being typed is lost. */
    slabViewWanted(source) {
      const key = slabViewKey(source);
      if (this.slabViewOn !== true || !key || slabViews.has(key) || ["queued", "processing"].includes(source.status)) return;
      const entry = {data: null}; slabViews.set(key, entry);
      const [catalogue, company, grade] = key.split("|");
      const query = new URLSearchParams({grading_company: company, grade});
      if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(catalogue)) query.set("catalogue_id", catalogue);
      this.request("/api/v1/grading-certificates/slab-view?" + query).then(data => {
        entry.data = {illustration: data?.illustration === true, value: data?.value || null};
        if (!this.active()) return;
        this.render(); this.slabSheetRefresh();
      }).catch(() => {});       // switched off or unavailable: the scanner shows what it showed before
    }

    /* Draws the card art as a slab (slab-frame.js) when the server says so. Never a scan photo, never without a card. */
    slabDress(thumbNode, source) {
      const frame = window.DropRateSlabFrame;
      if (typeof frame?.dress !== "function" || !thumbNode || !graded(source) || !selected(source)
        || ["queued", "processing"].includes(source.status) || slabView(source)?.illustration !== true) return false;
      return frame.dress(thumbNode, {grader: source.grading_company, grade: source.grade, name: name(source)});
    }

    slabSheetRefresh() {
      const edit = this.edit; if (!edit || this.sheet.hidden) return;
      const lead = {...edit.item, ...edit, selected: edit.selected, savedGradedValue: null};
      const value = this.details.querySelector(".dr-scan-result-value");
      if (value && edit.selected) value.textContent = valueLine(lead);
      const art = this.details.querySelector('[data-slab-art="true"]');
      if (art && this.slabDress(art, lead)) {
        const caption = art.closest("figure")?.querySelector("figcaption");
        if (caption) caption.textContent = SLAB_ILLUSTRATION_CAPTION;
      }
    }

    /* The sheet's card-art figure keeps its art until the grader's photo has loaded, then shows the photo instead. */
    slabPictureInto(figure, item, place) {
      const picture = this.slabPictureNode(item, place);
      if (!picture) return;
      const art = [...figure.children];
      const show = () => { art.forEach(child => { child.hidden = true; }); picture.hidden = false; };
      figure.append(picture);
      if (picture.dataset.ready === "true") show();
      else { picture.hidden = true; picture.addEventListener("slabpicture:ready", show, {once: true}); }
    }

    psaCheckBlock(item) {
      const check = window.DropRatePsaScanCheck;
      if (!graded(item) || typeof check?.render !== "function" || ["queued", "processing"].includes(item.status)) return null;
      const runId = item.slabRunId || item.run?.id;
      if (!runId) return null;
      if (item.psaCheck && item.psaCheckRun === runId) return item.psaCheck;
      try {
        item.psaCheck = check.render({runId, request: (path, options = {}) => this.request(path, {...options,
          headers: {"Content-Type": "application/json", ...options.headers}})});
        item.psaCheckRun = runId;
      } catch { item.psaCheck = null; item.psaCheckRun = null; }
      return item.psaCheck || null;
    }

    /* Plan 27 (one-tap sell, 11 Dec 2026; interface: Plans/27-hook-interface-for-scanner-flow.md). "Sell for £X" on the
       review tile, from scan-sell.js. Only when that module is on the page and this is the seller scanner; its check
       answers OFF unless TCG_SCAN_SELL_ENABLED is on for the account, and then (and for ADD_ONLY) the tile is exactly
       as before. The check is asked once per tile and candidate, in the background: Add and the version tiles are
       drawn at once and never wait for it. The rendered block is kept on the item, so a redraw moves the same element
       and its 10 s window keeps running. Nothing here changes how the reader's answers arrive, and the scanner never
       calls Sell itself. */
    scanSellBlock(item) {
      const state = item.scanSell;
      if (state?.done || state?.going) return state.block;
      if (!this.scanSellOn()) return null;
      if (state?.tapped) return state.block;            // a version tile was tapped: that candidate's answer stands
      const candidate = selected(item), runId = item.run?.id, catalogueId = candidate?.catalogue_id;
      if (!runId || !candidate) return null;
      const key = runId + ":" + sellKey(candidate);
      if (state?.key === key) return state.block;
      if (item.scanSellCache?.[key]) { item.scanSell = item.scanSellCache[key]; return item.scanSell.block; }
      this.scanSellAsk(item, {key, candidate, versionTapped: Boolean(item.selected) && candidate !== item.suggested});
      return null;
    }

    // A chosen raw card that the scanner itself could add (no slab, book, sealed item or Korean card; nothing saving).
    sellableChosen(item) {
      return Boolean(item.selected?.catalogue_id || item.selected?.reference_selection) && !graded(item) && !book(item) && item.mode !== "SEALED"
        && !koreanBlocked(item) && !item.requests && this.editable(item) && usableRun(item);
    }

    /* 11 Dec 2026 (owner's live camera scan, run 2a3ee555): a camera scan's result is answered in the details SHEET
       (its tiles choose a version, its Add adds); the review list is not on screen, so the review hook never ran and
       no Sell was offered. The sheet now asks for the card it has chosen (edit.selected), once per card, and shows
       the block above its Add. The early sheet has no run and no catalogue card yet, so it offers nothing; once the
       answer is in, the row and this sheet do. */
    scanSellSheetBlock(item, edit) {
      const state = item.scanSell;
      if (state?.done || state?.going) return state.block;
      if (!this.scanSellOn() || book(item) || item.mode === "SEALED" || item.status === "added") return null;
      // 12 Dec 2026 (24-J, #1573): a slab is offered too, once its Add could add it (a catalogue card, a grade and a
      // certificate, no label conflict); the server answers ADD_ONLY unless slab selling is on, and verifies at Add.
      const slab = graded(edit);
      const candidate = edit.selected, runId = slab ? item.slabRunId || item.run?.id : item.run?.id, catalogueId = candidate?.catalogue_id;
      // 12 Dec 2026 (run 78d9d0ae): a library printing (no catalogue id) is asked too: the server answers it as the
      // catalogue card it is verified to, or the block says why it can't be sold. A slab still needs its card.
      if (!runId || !candidate || (slab ? !catalogueId || !this.slabSellReady(edit) : !usableRun(item))) return null;
      const key = runId + ":" + sellKey(candidate) + (slab ? ":" + [edit.grading_company, edit.certificate_number, edit.grade].join(":") : "");
      if (state?.key === key) return state.block;
      if (item.scanSellCache?.[key]) { item.scanSell = item.scanSellCache[key]; return item.scanSell.block; }
      this.scanSellAsk(item, {key, candidate, versionTapped: candidate !== item.suggested || Boolean(edit.versionTapped)});
      return null;
    }

    /* Plan 31 (13 Dec 2026): "Buyers are looking for this one" on a scanned card that is on the wanted list, from
       scan-wanted.js (only when that module is on the page). Asked once per catalogue card, in the background; the
       tile is drawn at once and redrawn only if the answer is yes. Text only: no button, no step, no confirmation,
       and any failure shows nothing. Raw single cards only (the wanted price is a raw card's price). */
    wantedNote(item, candidate) {
      const wanted = window.DropRateScanWanted;
      if (typeof wanted?.check !== "function" || !candidate || this.options.role !== "seller" || graded(item) || book(item)
        || item.mode === "SEALED") return null;
      const card = {catalogue_id: candidate.catalogue_id || null, reference_selection: candidate.reference_selection || null};
      const id = wanted.query(card);
      if (!id) return null;
      const known = this.wantedAnswers || (this.wantedAnswers = new Map());
      if (!known.has(id)) {
        known.set(id, null);
        wanted.check(card, path => this.request(path)).then(answer => {
          if (!answer) return;
          known.set(id, answer);
          if (!this.active()) return;
          if (this.view === "review") this.renderReview();
          if (this.edit && !this.sheet.hidden && !this.details.classList.contains("is-search")) this.renderDetails();
        }).catch(() => {});
        return null;
      }
      return known.get(id) ? wanted.note(known.get(id)) : null;
    }

    scanSellOn() {
      const sell = window.DropRateScanSell;
      return this.options.role === "seller" && typeof sell?.offer === "function" && typeof sell?.render === "function";
    }

    /* GOING (the 10 s window) holds Add and the version tiles; so does a version tap's check while it is out. */
    scanSellHolds(item) {
      return Boolean(item.scanSell?.going || item.scanSell?.asking);
    }

    /* Under VERSIONS a version tap asks again for that candidate (versionTapped) instead of adding; anything but SELL
       then adds it, as the tap did before. */
    async scanSellVersion(item, candidate) {
      if (!candidate?.catalogue_id || !item.run?.id || !this.scanSellOn()) { this.quickAdd(item, candidate); return; }
      const answer = await this.scanSellAsk(item, {key: item.run.id + ":" + candidate.catalogue_id, candidate,
        versionTapped: true, tapped: true});
      if (answer?.offer !== "SELL" && this.active() && this.items.includes(item)) {
        item.scanSell = null;
        this.quickAdd(item, candidate);
      }
    }

    slabSellReady(edit) {
      return Boolean(edit.selected?.catalogue_id) && !(edit.slab || edit.item.slab)?.conflicts?.length && edit.quantity === 1
        && gradeValid({...edit.item, ...edit}) && certificateValid(edit);
    }

    async scanSellAsk(item, {key, candidate, versionTapped, tapped = false}) {
      const sell = window.DropRateScanSell, runId = graded(item) && item.slabRunId ? item.slabRunId : item.run.id;
      const catalogueId = candidate.catalogue_id || null;
      const reference = catalogueId ? null : candidate.reference_selection || null;
      const state = item.scanSell = {key, candidate, answer: null, block: null, going: false, done: false,
        tapped, asking: tapped};
      (item.scanSellCache ||= {})[key] = state;            // once per card: the list and the sheet share answers
      if (tapped) this.renderReview();
      const request = (path, options = {}) => this.request(path, {...options,
        headers: {"Content-Type": "application/json", ...options.headers}});
      let answer = null;
      try { answer = await sell.offer({runId, catalogueId, versionTapped, request, reference}); } catch { answer = null; }
      if (item.scanSell !== state || !this.active() || !this.items.includes(item)) return null;
      state.answer = answer; state.asking = false;
      try {
        state.block = sell.render(answer, {runId, catalogueId, versionTapped, request, reference,
          scanStartedAt: Number.isFinite(item.capturedAt) ? item.capturedAt : null,
          add: id => this.addForSell(item, candidate, id),
          onState: value => this.onScanSell(item, state, value)}) || null;
      } catch { state.block = null; }
      if ((state.block || tapped) && this.view === "review") this.renderReview();
      if (state.block) this.scanSellRedrawSheet(item);
      return answer;
    }

    onScanSell(item, state, value) {
      if (value === "GOING") item.scanSell = state;                 // the card going on sale is the one the item keeps
      if (item.scanSell !== state) return;
      if (value === "GOING") state.going = true;
      else if (value === "UNDONE" || value === "CANCELLED") state.going = false;
      else if (["LIVE", "NOT_LIVE", "STOPPED"].includes(value)) {
        state.going = false; state.done = true;
        if (item.status !== "added") item.status = "added";       // addForSell's quick Add has already saved it
      }
      if (this.active() && this.view === "review") this.renderReview();
      this.scanSellRedrawSheet(item);
    }

    /* 12 Dec 2026 (24-J's recording review, Luffy OP10-111): Sell redraws the sheet, and the redrawn sheet is shorter
       ("Going on sale · Undo" is one line), so the saved scroll could not be restored and the sheet jumped, putting
       Undo under the thumb. The block is the same node before and after: it is kept at the same place on screen. */
    scanSellRedrawSheet(item) {
      if (!(this.active() && this.edit?.item === item && !this.sheet.hidden && !this.details.classList.contains("is-search"))) return;
      const block = item.scanSell?.block;
      const content = () => this.details.querySelector(".dr-scan-details-content");
      const offset = () => block?.isConnected && content() ? block.getBoundingClientRect().top - content().getBoundingClientRect().top : null;
      const before = offset();
      this.renderDetails();
      const after = offset();
      if (before !== null && after !== null && Math.abs(after - before) >= 1) {
        content().scrollTop += after - before;
        if (this.edit) this.edit.detailScroll = content().scrollTop;
      }
    }

    /* scan-sell.js's add(catalogueId): this tile's quick Add, awaited (quickAdd itself is unchanged), resolved from the
       intake answer the save keeps on the item. Another finish or language picked on the block's chips is the same
       card's other catalogue printing: it is added by catalogue id, as a search pick is. */
    async addForSell(item, candidate, catalogueId) {
      let chosen = candidate;
      if (catalogueId && catalogueId !== candidate?.catalogue_id) {
        chosen = (item.candidates || []).find(other => other.catalogue_id === catalogueId)
          || {...candidate, id: null, catalogue_id: catalogueId, source_kind: "CATALOGUE", candidate_snapshot: snapshot(candidate)};
      }
      if (item.status !== "added" && !chosen?.catalogue_id && chosen?.reference_selection && !this.quickAddable(item)
          && !graded(this.edit?.item === item ? this.edit : item)) {
        // A library printing with no catalogue card yet (TCG_SCAN_SELL_LIBRARY_ENABLED): its card is made the way
        // Add makes it (the same idempotent add-from-library path), then the pick is added as that card.
        chosen = (await this.linkCandidate(item, chosen, false)).candidate;
      }
      if (item.status !== "added") {
        if (graded(this.edit?.item === item ? this.edit : item)) await this.addSlabForSell(item, chosen);
        else if (this.quickAddable(item)) await this.quickAdd(item, chosen);
        else await this.addChosen(item, chosen);
      }
      const saved = (item.requests || []).map(pending => pending.result?.inventory).find(row => row?.id);
      if (item.status !== "added" || !saved || !Number.isInteger(saved.version)) {
        throw new Error(item.error || "This card was not added. Use Add instead.");
      }
      return {inventory_id: saved.id, version: saved.version};
    }

    /* A slab's Sell adds it as the sheet's Add would (confirmDetails), through the graded intake: the sheet's slab
       details, then the scanner's own save. The sheet stays open, so the block can say what happened. */
    async addSlabForSell(item, chosen) {
      const edit = this.edit?.item === item ? this.edit : null;
      if (!edit || this.saving || this.editBusy || !chosen?.catalogue_id || !this.slabSellReady({...edit, selected: chosen})) return;
      this.flushPick(item);
      await item.pickChain;
      if (!this.active() || !this.items.includes(item) || pickBlocks(item)) return;
      Object.assign(item, {selected: chosen, mode: edit.mode, quantity: 1, condition: null, status: "matched", error: null,
        searchSelected: edit.searchSelected, pickedFromSearch: edit.pickedFromSearch || false,
        grading_company: edit.grading_company, grade: edit.grade, certificate_number: edit.certificate_number,
        slab: edit.slab, savedGradedValue: null});
      await this.saveAll([item]);
    }

    /* Plan 27: a card already chosen (its pick saved, status "matched") is added through the scanner's own save, as
       its Add would: if Sell names another printing (the block's finish or language chips), that one is recorded as the
       pick first. The pick's answer is never sent twice (freeze sees it saved). */
    async addChosen(item, chosen) {
      if (this.saving || this.editBusy || item.status !== "matched" || !this.sellableChosen(item) || !chosen?.catalogue_id) return;
      if (sameReference(item.selected, chosen)) {
        // The library printing picked is the catalogue card Sell resolved it to: the same pick, now with its id.
        item.selected = chosen;
        if (this.edit?.item === item) this.edit.selected = chosen;
      } else if (chosen.catalogue_id !== item.selected?.catalogue_id) {
        const offered = (item.candidates || []).some(other => other.catalogue_id === chosen.catalogue_id);
        this.recordPick(item, chosen, {fromSearch: !offered});
      }
      this.flushPick(item);
      await item.pickChain;
      if (!this.active() || !this.items.includes(item) || item.pick?.state === "failed"
          || item.selected?.catalogue_id !== chosen.catalogue_id) return;
      await this.saveAll([item]);
    }

    async quickAdd(item, candidate, {queued = false} = {}) {
      if (this.saving || this.editBusy || !this.quickAddable(item) || !candidate) return;
      if (item.early && !queued) {
        const another = Boolean(item.early.another) && candidate === item.early.another;
        item.early.taps.push({shown_by: another ? "paid" : "free", action: another ? "another_possibility_add" : "add", before_paid: false});
        this.flushEarlyTaps(item);
      }
      this.editBusy = true;
      try {
        this.flushPick(item);
        await item.pickChain;
        if (!this.active() || !this.items.includes(item)) return;
        if (pickBlocks(item) && item.pick.candidate !== candidate) item.pick = null;
        const linked = await this.linkCandidate(item, candidate, false);
        if (!this.active() || !this.items.includes(item)) return;
        Object.assign(item, {selected: linked.candidate, searchSelected: Boolean(linked.bySearch), pickedFromSearch: false,
          status: "matched", error: null, condition: item.condition,
          quantity: Number.isInteger(item.quantity) && item.quantity >= 1 ? item.quantity : 1});
      } catch (error) {
        if (!this.active()) return;
        item.error = error.message; this.editBusy = false; this.render(); return;
      } finally { this.editBusy = false; }
      this.render();
      await this.saveAll([item]);
    }

    openDetails(item) {
      if (!this.editable(item)) return;
      if (book(item)) { this.openBookDetails(item); return; }
      this.failedImages.clear(); // the "reopen to retry" in the picture message
      this.edit = {item, mode: item.mode, selected: item.selected || item.suggested, condition: item.condition,
        quantity: item.quantity, searchSelected: item.searchSelected || false, pickedFromSearch: item.pickedFromSearch || false,
        grading_company: item.grading_company ?? "PSA", grade: item.grade || "", certificate_number: item.certificate_number || "",
        slab: item.slab, unlisted: item.unlisted ? {...item.unlisted} : null};
      this.sheet.hidden = false; this.camera.inert = true; this.review.inert = true;
      this.renderDetails();
    }

    openBookDetails(item) {
      if (!this.active() || !this.options.openBooks || !this.items.includes(item)) return;
      const epoch = this.epoch;
      this.close();
      const resume = () => { if (this.active(epoch)) this.open(null, {review: true}); };
      const opened = this.options.openBooks({scanItemId: item.id, photos: item.photo ? [item.photo] : [],
        recognition: item.bookResult || {status: "NO_MATCH", warnings: [item.error || "Read the photo again or enter the book details."]},
        onSaved: (result, copy, recognition) => {
          if (!this.active(epoch) || !this.items.includes(item)) return;
          item.savedPhotoPreview = receiptPhoto(recognition?.photoResult?.items?.find(asset => asset.side === "FRONT"));
          item.status = "added"; item.error = null; item.photo = null; item.guess = result.catalogue.name;
          const receipt = recognition || item.bookResult;
          if (copy?.new_catalogue) item.bookResult = {...receipt, fields: {...copy.new_catalogue.comic_printing, language: copy.language},
            research: {...receipt?.research, selected_candidate_id: copy.research_candidate_id || null}};
          this.render();
        }, onSaveState: pending => { if (this.active(epoch) && this.items.includes(item)) item.bookSavePending = pending; },
        onRemove: () => { if (this.active(epoch)) this.remove(item); }, onClose: resume});
      if (opened === false) resume();
    }

    closeDetails() {
      if (this.editBusy) return;
      if (this.edit?.item) this.flushPick(this.edit.item);
      this.edit = null; this.searchRevision += 1; clearTimeout(this.searchTimer);
      this.searchController?.abort();
      this.sheet.hidden = true; this.camera.inert = false; this.review.inert = false;
      this.previous = null; this.stableFrames = 0;
      (this.view === "review" ? this.find('[data-action="back"]') : this.find('[data-action="next"]')).focus();
    }

    chooseGrader(company) {
      const edit = this.edit;
      if (!edit || this.editBusy || sealed({selected: edit.selected}) || edit.item.mode === "SEALED") return;
      if (!company) {
        if (!usableRun(edit.item)) return;
        edit.mode = "RAW"; edit.quantity = edit.rawQuantity || edit.item.quantity;
      } else {
        if (!graders.includes(company)) return;
        if (!graded(edit)) edit.rawQuantity = edit.quantity;
        // Video review 4 Dec: switching PSA to ACE cleared the certificate he had typed (twice). The
        // certificate is kept; the grade (a different scale) and any look-up are redone.
        if (company !== edit.grading_company) { edit.grade = ""; edit.lookupMessage = ""; edit.slab = null; }
        edit.mode = "GRADED"; edit.grading_company = company; edit.quantity = 1;
      }
      this.renderDetails();
      this.details.querySelector('[data-grader][aria-pressed="true"]')?.focus();
    }

    graderChoices() {
      const edit = this.edit, list = node("nav", "dr-scan-graders");
      list.setAttribute("aria-label", "Grading system");
      for (const company of ["", ...graders]) {
        const choice = button(company === "BGS" ? "Beckett" : company || "Ungraded", () => this.chooseGrader(company));
        choice.dataset.grader = company;
        choice.setAttribute("aria-pressed", String(company ? graded(edit) && edit.grading_company === company : !graded(edit)));
        choice.disabled = !company && !usableRun(edit.item);
        if (choice.disabled) choice.title = "Choose Auto to scan an ungraded card";
        list.append(choice);
      }
      return list;
    }

    renderDetails() {
      const edit = this.edit; if (!edit) return;
      edit.detailScroll = this.details.querySelector('.dr-scan-details-content')?.scrollTop ?? edit.detailScroll ?? 0;
      this.details.classList.remove("is-search");
      const item = edit.item;
      this.details.replaceChildren();
      this.details.append(node("div", "dr-scan-drag-handle"));
      const heading = node("header", "dr-scan-details-header");
      const cardLike = !book(item) && !graded(edit) && !sealed({selected: edit.selected}) && item.mode !== "SEALED";
      const title = node("h2", "", cardLike ? "Is this your card?" : "Is this your item?"); title.id = "dr-scan-details-title";
      const close = button("×", () => this.closeDetails()); close.setAttribute("aria-label", "Close scan details");
      heading.append(title, close); this.details.append(heading);
      // Phone test 6 Dec 2026: the sheet a result tile opens is where sellers answer; score it here, first.
      if (cardLike && this.scoreShown(item)) this.details.append(this.scoreRow(item));
      const doubts = edit.selected && edit.selected === item.suggested && !item.selected ? suggestionDoubts(item, edit.selected) : [];
      if (doubts.length) {
        const warning = node("p", "dr-scan-doubt", "Check this one: " + doubts.join("; ") + ". The other choices are just below.");
        warning.setAttribute("role", "note"); this.details.append(warning);
      }
      const content = node("div", "dr-scan-details-content");
      const pair = node("div", "dr-scan-photo-pair");
      for (const [label, captured] of [["Your Picture", true],
        [!edit.selected ? "No verified reference artwork" : graded(edit) ? "Card art · not slab photo"
          : item.status === "matched" ? "Selected match" : "Suggested match", false]]) {
        const figure = node("figure"), art = this.thumb(item, "dr-scan-detail-thumb", edit.selected, captured);
        figure.append(art, node("figcaption", "", label)); pair.append(figure);
        // 21 Dec 2026: the chosen grader and grade draw the card as a slab (server switch; slab-frame.js), marked as
        // an illustration. The grader's own photo below still replaces it once it has loaded.
        if (!captured && graded(edit) && edit.selected) {
          const shown = {...item, ...edit, selected: edit.selected, savedGradedValue: null};
          art.dataset.slabArt = "true"; this.slabViewWanted(shown);
          if (this.slabDress(art, shown)) figure.lastChild.textContent = SLAB_ILLUSTRATION_CAPTION;
        }
        // 12 Dec 2026 (24-J, #1571): the grader's own photo of this slab takes the card art's place once it has loaded.
        if (!captured && graded(edit)) this.slabPictureInto(figure, item, "sheet");
      }
      content.append(pair);
      // Identity and value first: the answer to "is this your card?".
      const lead = {...item, ...edit, selected: edit.selected, savedGradedValue: null};
      const answer = node("div", "dr-scan-result-answer dr-scan-detail-identity");
      // With nothing chosen this is what the scan read, never a catalogue claim.
      answer.append(node("h3", "dr-scan-result-name", name(lead)));
      if (edit.selected) answer.append(node("strong", "dr-scan-result-value", valueLine(lead)),
        node("p", "dr-scan-result-identity", plainIdentity(lead)));
      const readBlock = edit.selected ? readNumberBlock(lead) : null;
      if (readBlock) answer.append(readBlock);
      content.append(answer);
      // 12 Dec 2026 (24-J's recording review, 375x812): Sell sits right under the card's name and price, above the
      // fold, not below "Save scan as", the grader chips and the version tiles.
      const wantedSheet = edit.selected ? this.wantedNote(item, edit.selected) : null;
      if (wantedSheet) content.append(wantedSheet);
      const sellBlock = this.scanSellSheetBlock(item, edit);
      if (sellBlock) content.append(sellBlock);
      const noSuggestion = !(item.candidates || []).length && !edit.selected && !book(item);
      if (noSuggestion && !graded(edit) && koreanOnly(item)) {
        const missing = node("div", "dr-scan-no-suggestion dr-scan-korean-note");
        missing.append(node("p", "", koreanKeepable(item) ? KOREAN_SEARCH_TO_KEEP : KOREAN_NO_SUGGESTION)); content.append(missing);
      } else if (noSuggestion && !graded(edit)) {
        const missing = node("div", "dr-scan-no-suggestion");
        missing.append(node("p", "", NO_SUGGESTION_MESSAGE));
        const find = button("Search for it", () => this.openSearch(), "dr-scan-primary-outline");
        find.dataset.scanSearch = "true"; missing.append(find); content.append(missing);
      }
      // "Not this card": the closest three, then search. Shown at once when
      // nothing is chosen yet.
      // Test 6 Dec 2026 (21:17): versions of one number are shown at once, not behind "Not this card".
      const sheetVersions = versionChoices(item);
      const showChoices = !edit.selected || edit.showAlternatives || sheetVersions.length > 1;
      if (edit.selected && !edit.showAlternatives) {
        const other = button("Not this card", () => { edit.showAlternatives = true; this.renderDetails(); }, "dr-scan-not-this");
        other.dataset.notThisCard = "true"; content.append(other);
      }
      const choices = node("section", "dr-scan-choices"); choices.hidden = !showChoices;
      // Video review 6 Dec (evening): the same question as the save list when versions of one number are offered.
      const choicesHeading = node("p", "dr-scan-results-label", sheetVersions.length > 1
        ? "Which version is it? Check the artwork" : "Closest matches · check the artwork");
      choices.append(choicesHeading);
      // Test 6 Dec 2026 (21:17): sellers answer here, so the version question is counted here too.
      if (sheetVersions.length > 1 && showChoices) this.sendVersionChoice(item, sheetVersions.length, null);
      content.append(choices);
      const photoDraft = this.scanPhoto(item);
      if (photoDraft) {
        content.append(window.DropRateScanPhotos.choice(photoDraft, {disabled: this.editBusy}));
        content.append(node("p", "dr-scan-photo-note", "Adding confirms you can use this photo for selling. It will be saved to this physical copy for review."));
      }
      const matches = node("div", "dr-scan-alternatives");
      const search = button("⌕", () => this.openSearch(), "dr-scan-search-tile");
      search.setAttribute("aria-label", "Search manually for the correct card");
      search.append(node("small", "", "Search for it")); matches.append(search);
      const allCandidates = item.candidates || [];
      const bestScore = Number(allCandidates[0]?.score || 0);
      // A doubtful first suggestion always shows the next choices, however their scores compare.
      const doubtful = Boolean(suggestionDoubts(item, item.suggested).length) && !item.selected;
      const closest = allCandidates.filter(candidate => candidate === edit.selected || doubtful
        || Number(candidate.score || 0) >= bestScore - 0.10).slice(0, 3);
      // 12 Dec 2026: every version of the number is shown, not only the closest three.
      const shortlist = [...new Set([...(sheetVersions.length > 1 ? sheetVersions : []), ...closest])];
      const listed = edit.showAllCandidates ? allCandidates : shortlist;
      const tiles = tileLabels(listed, candidate => meta({selected: candidate}), candidate => name({selected: candidate}));
      const shownTiles = listed.filter(candidate => candidate === edit.selected || !tiles.hidden.has(candidate));
      // The same question as the save list whenever two tiles carry one number (step 7).
      const numbers = shownTiles.map(printingNumber).filter(Boolean);
      if (new Set(numbers).size < numbers.length) choicesHeading.textContent = "Which version is it? Check the artwork";
      for (const candidate of shownTiles) {
        const choice = button("", () => {
          const versionIndex = sheetVersions.indexOf(candidate);
          if (sheetVersions.length > 1 && versionIndex >= 0)
            this.sendVersionChoice(item, sheetVersions.length, versionIndex + 1, versionLabel(candidate));
          edit.selected = candidate; edit.searchSelected = false; edit.pickedFromSearch = false;
          if (sheetVersions.length > 1 && versionIndex >= 0) edit.versionTapped = true;      // Plan 27: a version tap
          this.renderDetails();
          // Video review 6 Dec 2026: flipping between versions wrote one answer per tap (5 for one
          // scan). A tap here waits briefly; the last choice is saved once (at the latest on Add or close).
          this.recordPick(item, candidate, {fromSearch: false, settle: true});
        }, "dr-scan-alternative");
        choice.setAttribute("aria-label", name({selected: candidate}) + " · " + tiles.labels.get(candidate));
        choice.setAttribute("aria-pressed", String(edit.selected === candidate));
        if (this.scanSellHolds(item)) choice.disabled = true;           // Plan 27: held in the 10 s window
        choice.append(this.thumb(item, "dr-scan-alternative-thumb", candidate),
          node("small", "dr-scan-candidate-meta", tiles.labels.get(candidate)));
        // Never the outside service's name: just that it is a suggestion to check.
        if (candidate.assistLabel) choice.append(node("small", "dr-scan-candidate-assist", "Suggested · check it"));
        matches.append(choice);
      }
      choices.append(matches);
      if (allCandidates.length > shortlist.length) choices.append(button(edit.showAllCandidates ? "Show closest matches" : "Show other suggestions", () => {
        edit.showAllCandidates = !edit.showAllCandidates; this.renderDetails();
      }));
      if (item.photo && this.editable(item) && !mobileScannerOnly()) {
        const replacement = node("input"); replacement.type = "file"; replacement.hidden = true;
        replacement.accept = "image/jpeg,image/png,image/webp"; replacement.setAttribute("capture", "environment");
        replacement.addEventListener("change", event => this.upload(event, item));
        const retake = button("Replace photo of this item", () => replacement.click());
        retake.disabled = this.atCapacity(); content.append(retake, replacement);
      }
      const isGraded = graded(edit);
      const candidateItem = {...item, ...edit, selected: edit.selected, savedGradedValue: null};
      const marketValue = valueOf(candidateItem);
      const info = node("div", "dr-scan-detail-chips");
      const printingLanguage = snapshot(edit.selected).language || item.run?.ai_observation?.language;
      if (printingLanguage && !["English", "Unknown"].includes(printingLanguage)) {
        info.append(node("span", "dr-scan-language-chip", printingLanguage + " printing"));
      }
      content.append(info);
      // Video review 4 Dec: an estimate was shown above and "no value" below it (Kyros, Basil Hawkins,
      // Rebecca, Uta, Kaio-Ken). The note is only for a card with no value shown at all, in the same words.
      const estimateShown = (!isGraded && edit.selected?.shared_price && window.DropRateReferenceValue
        && priceText(candidateItem) !== "Value unavailable") || Boolean(figureOf(candidateItem));
      if (marketValue == null && !estimateShown && !priceWithheld(candidateItem)
          && (isGraded || (edit.selected && !edit.selected.value_note))) content.append(node("p", "dr-scan-review-note", isGraded
        ? "There is no value for this grade yet. You can still add the slab."
        : "No value yet for this exact card. You can still add it; a different printing, language or grade is never used instead."));
      if (snapshot(edit.selected).image_source === "SCRYFALL") content.append(node("p", "dr-scan-review-note",
        "Card image: Scryfall (scryfall.com). Reference picture only, not a photo of your card."));
      if (item.storageNotice) content.append(node("p", "dr-scan-review-note dr-scan-storage-notice", item.storageNotice));
      if (item.quickNote) content.append(node("p", "dr-scan-item-error dr-scan-quick-note", item.quickNote));
      if (item.error) content.append(node("p", "dr-scan-item-error", item.error));
      const pickHost = node("div", "dr-scan-pick-notice"); content.append(pickHost); this.pickNotice(pickHost, item);
      if (!usableRun(item) && !isGraded) {
        // The one place a second AI reading of the same photo is paid for.
        const retry = button("Retry this photo", () => { this.closeDetails(); this.recognise(item.photo, item, {force: true}); });
        retry.disabled = this.atCapacity(); content.append(retry);
      }
      const isSealed = sealed(candidateItem);
      content.append(isSealed ? node("span", "dr-scan-type-chip", "Sealed product") : this.graderChoices());
      // A slab's grade and certificate are checked against its label, so they
      // stay in view. A raw card's details are filled in: optional to edit.
      const optional = node("details", "dr-scan-optional"); optional.open = isGraded || Boolean(edit.detailsOpen);
      optional.addEventListener("toggle", () => { edit.detailsOpen = optional.open; });
      optional.append(node("summary", "", isGraded ? "Grading details" : isSealed ? "Quantity"
        : "Edit details · " + [edit.condition || "Condition not recorded", snapshot(edit.selected).language || scanLanguage(item),
          shownVariant(snapshot(edit.selected)), (edit.quantity || 1) + (edit.quantity === 1 ? " copy" : " copies")].filter(Boolean).join(" · ")));
      const fields = node("div", "dr-scan-detail-fields");
      const conditionLabel = node("label", "", isGraded ? "Grade" : "Condition");
      const condition = node("select"); condition.setAttribute("aria-label", isGraded ? "Grade" : "Condition");
      (isSealed ? ["Sealed"] : isGraded ? ["Choose grade", ...gradeOptions(edit.grading_company)] : ["Not recorded", ...conditions]).forEach((value, index) => {
        const label = isGraded && value === "10" ? (edit.grading_company === "BGS" ? "Pristine · 10" : "10") : value;
        const option = node("option", "", label); option.value = !isSealed && index === 0 ? "" : value; condition.append(option);
      });
      condition.value = isSealed ? "Sealed" : isGraded ? edit.grade : edit.condition;
      condition.disabled = isSealed;
      condition.addEventListener("change", () => { edit[isGraded ? "grade" : "condition"] = condition.value; this.updateDetailsSave(); });
      conditionLabel.append(condition);
      const finishOptions = storageCandidate(edit.selected) && !edit.selected.catalogue_id ? storageFinishes(edit.selected) : [];
      const variant = node("label", "", finishOptions.length ? "Finish" : "Variant");
      if (finishOptions.length) {
        const finish = node("select"); finish.setAttribute("aria-label", "Finish"); finish.dataset.storageFinish = "true";
        [["", "Choose finish"], ...finishOptions.map(option => [option.reference_key, option.value || "Standard"])].forEach(([value, shown]) => {
          const option = node("option", "", shown); option.value = value; finish.append(option);
        });
        finish.value = storageOption(edit)?.reference_key || "";
        finish.addEventListener("change", () => { edit.storageFinishKey = finish.value || null; this.updateDetailsSave(); });
        variant.append(finish);
      } else variant.append(node("span", "dr-scan-readonly-field", shownVariant(snapshot(edit.selected)) || snapshot(edit.selected).art_treatment || snapshot(edit.selected).sealed_product_type || "—"));
      const quantityLabel = node("label", "", "Quantity");
      const quantity = node("input"); quantity.type = "number"; quantity.min = "1"; quantity.max = "50"; quantity.step = "1";
      quantity.value = edit.quantity; quantity.inputMode = "numeric"; quantity.setAttribute("aria-label", "Quantity");
      quantity.disabled = isGraded;
      quantity.addEventListener("input", () => { edit.quantity = Number(quantity.value); this.updateDetailsSave(); });
      quantityLabel.append(quantity);
      if (finishOptions.length) {
        // A finish a photo cannot show is the one question left: in view.
        fields.append(conditionLabel, quantityLabel); optional.append(fields);
        content.append(variant, optional);
      } else { fields.append(conditionLabel, variant, quantityLabel); optional.append(fields); content.append(optional); }
      if (isGraded) {
        const certificateLabel = node("label", "", "Certificate number"), certificate = node("input");
        certificate.value = edit.certificate_number; certificate.maxLength = edit.grading_company === "TAG" ? 8 : 14;
        certificate.inputMode = edit.grading_company === "TAG" ? "text" : "numeric";
        certificate.autocomplete = "off"; certificate.setAttribute("aria-label", "Certificate number");
        certificate.addEventListener("input", () => { edit.certificate_number = certificate.value.trim().toUpperCase(); this.updateDetailsSave(); });
        certificateLabel.append(certificate); fields.append(certificateLabel);
        const unconfigured = (edit.slab || item.slab)?.provider_error === "PROVIDER_NOT_CONFIGURED"
          && edit.grading_company === (edit.slab || item.slab)?.normalized_provider;
        if (!unconfigured) content.append(button("Lookup certificate", () => this.lookupSlab()));
        else content.append(node("p", "dr-scan-review-note", "Automatic certificate lookup is not configured. Check the official record and confirm the label manually."));
        const verification = (edit.slab || item.slab)?.verification_url;
        // Only server-generated supported official URLs; never a scanned arbitrary link.
        if (verification && /^https:\/\/(?:www\.)?(?:psacard\.com|acegrading\.com|cgccards\.com|taggrading\.com)\//.test(verification)
            && edit.grading_company === (edit.slab || item.slab)?.normalized_provider
            && edit.certificate_number === (edit.slab || item.slab)?.normalized_certificate) {
          const link = node("a", "dr-scan-text-button", "Open official certificate record");
          link.href = verification; link.target = "_blank"; link.rel = "noopener noreferrer"; content.append(link);
        }
        content.append(node("p", "dr-scan-review-note", edit.lookupMessage || "Confirm every certificate digit against the slab. A read label is not a verified certificate. One certificate adds one slab; Drop Rate review still applies."));
        if (item.photo && item.mode === "GRADED") content.append(button("Read slab photo again", () => { this.closeDetails(); this.recognise(item.photo, item); }));
        if (!edit.selected) this.renderUnlistedSlab(content, edit, item);
      }
      if (edit.selected && !edit.selected.catalogue_id) content.append(node("p", "dr-scan-review-note",
        isSealed ? "This sealed product needs Drop Rate identity review before inventory." : "Check that the artwork, edition and language match your card."));
      content.append(node("p", "dr-scan-detail-message"));
      this.details.append(content);
      const footer = node("footer", "dr-scan-details-footer");
      const remove = button("⌫", () => this.remove(item), "dr-scan-delete"); remove.setAttribute("aria-label", "Remove this scan");
      remove.innerHTML = icons.trash;
      // 7 Dec 2026 (video review): never "Add confirms" beside an Add that cannot add.
      if (!koreanBlocked(item)) content.append(node("p", "dr-scan-review-note", koreanKeepable(item)
        ? "Add keeps this card in your collection as Korean. It can't be sold on Drop Rate yet."
        : "Add confirms this is your item. You can set up selling later."));
      const save = button("Add to collection", () => this.confirmDetails(), "dr-scan-primary"); save.dataset.detailsSave = "true";
      footer.append(remove, save); this.details.append(footer); this.updateDetailsSave();
      content.scrollTop = edit.detailScroll;
      close.focus();
    }

    loadUnlistedGames() {
      if (unlistedGames.length || this.unlistedGamesRequest) return;
      this.unlistedGamesRequest = this.request("/api/v1/recognition/status").then(data => {
        unlistedGames = Array.isArray(data?.manual_entry_games)
          ? data.manual_entry_games.filter(game => typeof game === "string" && game) : [];
        if (!this.active() || !this.edit?.unlisted || !unlistedGames.length) return;
        this.edit.detailScroll = this.details.querySelector(".dr-scan-details-content")?.scrollTop ?? this.edit.detailScroll ?? 0;
        this.renderDetails();
      }).catch(() => { /* The form says the list is unavailable; reopening retries. */ })
        .finally(() => { this.unlistedGamesRequest = null; });
    }

    renderUnlistedSlab(content, edit, item) {
      this.loadUnlistedGames();
      const box = node("section", "dr-scan-unlisted");
      box.append(node("h4", "", "Not in the catalogue yet?"));
      if (!edit.unlisted) {
        box.append(node("p", "dr-scan-review-note", "You can still add this slab from what its label says. Drop Rate links the exact card later."));
        box.append(button("Add from the slab label", () => {
          const label = item.label || {};
          edit.unlisted = {name: (label.card_name || "").trim(), set_name: (label.set_name || "").trim(),
            card_number: (label.card_number || "").trim(), game: "",
            language: scanLanguages.includes(label.language) ? label.language : ""};
          edit.detailScroll = content.scrollTop; this.renderDetails();
        }));
        content.append(box); return;
      }
      box.append(node("p", "dr-scan-review-note", "Copy these from the slab label. Check each one before adding."));
      const fields = node("div", "dr-scan-detail-fields");
      const text = (label, key, max) => {
        const wrap = node("label", "", label), input = node("input");
        input.type = "text"; input.maxLength = max; input.value = edit.unlisted[key] || ""; input.autocomplete = "off";
        input.setAttribute("aria-label", label);
        input.addEventListener("input", () => { edit.unlisted[key] = input.value; this.updateDetailsSave(); });
        wrap.append(input); fields.append(wrap);
      };
      const choice = (label, key, values, blank) => {
        const wrap = node("label", "", label), select = node("select"); select.setAttribute("aria-label", label);
        [["", blank], ...values.map(value => [value, value])].forEach(([value, shown]) => {
          const option = node("option", "", shown); option.value = value; select.append(option);
        });
        select.value = edit.unlisted[key] || "";
        select.addEventListener("change", () => { edit.unlisted[key] = select.value; this.updateDetailsSave(); });
        wrap.append(select); fields.append(wrap);
      };
      text("Card name", "name", 300); text("Set", "set_name", 200); text("Card number", "card_number", 80);
      choice("Game", "game", unlistedGames, unlistedGames.length ? "Choose game" : "Loading games…");
      choice("Language", "language", scanLanguages, "Choose language");
      box.append(fields, button("Cancel · choose from the catalogue instead", () => {
        edit.unlisted = null; edit.detailScroll = content.scrollTop; this.renderDetails();
      }, "dr-scan-text-button"));
      content.append(box);
    }

    updateDetailsSave() {
      const edit = this.edit; if (!edit) return;
      if (graded(edit)) {
        const fromLabel = !edit.selected && edit.unlisted;
        const canLink = fromLabel ? unlistedReady(edit.unlisted) : edit.selected?.catalogue_id || edit.selected?.browser_key
          || (usableRun(edit.item) && edit.selected?.reference_selection)
          || (usableRun(edit.item) && storageOption(edit));
        this.details.querySelector('[data-details-save]').disabled = this.editBusy || !canLink
          || !gradeValid({...edit.item, ...edit}) || edit.quantity !== 1;
        this.details.querySelector('.dr-scan-detail-message').textContent = (edit.slab || edit.item.slab)?.conflicts?.length
          ? "The certificate and label disagree. Resolve this before adding the slab."
          : !graders.includes(edit.grading_company) ? "Choose the grading company printed on the slab."
          : !canLink ? (fromLabel ? "Fill in the card's name, set, number, game and language from the label."
            : storageNeedsFinish(edit) ? "Choose the finish of this card. A photo cannot show it."
            : "Choose the exact card or search for its printing.")
          : !gradeOptions(edit.grading_company).includes(edit.grade) ? "Choose the grade printed on the slab."
          : !certificateValid(edit) ? "Enter a valid certificate number for " + edit.grading_company + "." : "";
        return;
      }
      const isSealed = sealed({...edit.item, selected: edit.selected});
      const allowedSealed = !isSealed || (edit.item.run?.decision === "EXACT_CANDIDATE"
        && edit.selected?.catalogue_id === edit.item.run?.top_catalogue_id);
      const needsFinish = storageNeedsFinish(edit);
      const valid = (usableRun(edit.item) || searchPickOnFailed(edit.item, edit.searchSelected)) && edit.selected && allowedSealed && !needsFinish
        && Number.isInteger(edit.quantity) && edit.quantity >= 1 && edit.quantity <= 50;
      const missingCondition = !isSealed && !conditions.includes(edit.condition);
      const save = this.details.querySelector("[data-details-save]");
      // A choice still being saved does not lock the button: Add waits for it
      // (confirmDetails). A choice that failed to save does, until Retry works.
      const waitingForPick = pickBlocks(edit.item) && edit.item.pick.state === "failed";
      const korean = koreanBlocked(edit.item);
      const sell = edit.item.scanSell;
      save.disabled = this.editBusy || !valid || waitingForPick || korean || this.scanSellHolds(edit.item)
        || Boolean(sell?.done && edit.item.status === "added");
      save.hidden = korean;                 // 7 Dec 2026: the reason is shown instead of a dead Add
      save.textContent = "Add to collection";
      this.details.querySelector(".dr-scan-detail-message").textContent = korean ? KOREAN_NOT_FOR_SALE
        : !usableRun(edit.item) && !searchPickOnFailed(edit.item, edit.searchSelected)
        ? "Recognition could not complete. Retry this photo, or search for the card." : !allowedSealed ? "This sealed product needs identity review."
        : waitingForPick ? "Your choice is not saved yet. Retry it before adding."
        : !edit.selected ? "Choose a match or search for the correct card."
        : needsFinish ? "Choose the finish of your card. A photo cannot show it, so it is never guessed."
        : !valid ? "Quantity must be a whole number from 1 to 50."
        : missingCondition ? "Condition is not recorded. You can add it later when listing for sale." : "";
    }

    async confirmDetails() {
      const edit = this.edit; if (!edit || this.editBusy || this.details.querySelector("[data-details-save]").disabled) return;
      this.editBusy = true;
      this.details.querySelectorAll("button, input, select").forEach(control => { control.disabled = true; });
      try {
        // A choice made a moment ago may still be settling or saving: save it now and wait for it.
        this.flushPick(edit.item);
        await edit.item.pickChain;
        if (!this.active()) return;
        if (pickBlocks(edit.item)) throw new Error("Your choice is not saved yet. Retry it before adding.");
        if (graded(edit) && !edit.selected && unlistedReady(edit.unlisted)) {
          // No catalogue entry: save the slab from its label (plan 18 WP-C).
          Object.assign(edit.item, {selected: null, suggested: null, unlisted: {...edit.unlisted}, mode: edit.mode, quantity: 1,
            condition: null, status: "matched", error: null, grading_company: edit.grading_company, grade: edit.grade,
            certificate_number: edit.certificate_number, slab: edit.slab, savedGradedValue: null});
          this.editBusy = false; this.closeDetails(); this.render();
          await this.saveAll([edit.item]);
          return;
        }
        if (!edit.selected.catalogue_id && storageCandidate(edit.selected)) {
          // Storage-catalogue printing: the server re-reads the approved
          // source file for exactly the chosen finish before linking it.
          const option = storageOption(edit);
          if (!option?.reference_key) throw new Error("Choose the finish of this card before adding it.");
          const data = await this.request("/api/v1/catalogue-browser/select", {method: "POST",
            body: JSON.stringify({key: option.reference_key, confirmed: true})});
          if (!data.catalogue_id) throw new Error("This printing could not be confirmed. Please retry.");
          edit.selected = {...edit.selected, catalogue_id: data.catalogue_id,
            candidate_snapshot: {...snapshot(edit.selected), variant: option.value || snapshot(edit.selected).variant || null,
              needs_choice: [], reference_key: option.reference_key}};
          edit.searchSelected = true;
        } else if (!edit.selected.catalogue_id) {
          const linked = await this.linkCandidate(edit.item, edit.selected, graded(edit));
          edit.selected = linked.candidate;
          if (linked.bySearch) edit.searchSelected = true;
        }
        if (!this.active()) return;
        Object.assign(edit.item, {selected: edit.selected, mode: edit.mode, quantity: edit.quantity, condition: graded(edit) ? null : edit.condition,
          searchSelected: edit.searchSelected, pickedFromSearch: edit.pickedFromSearch || false, status: "matched", error: null,
          grading_company: graded(edit) ? edit.grading_company : null, grade: graded(edit) ? edit.grade : null,
          certificate_number: graded(edit) ? edit.certificate_number : null, slab: edit.slab, savedGradedValue: null});
        this.editBusy = false; this.closeDetails(); this.render();
        await this.saveAll([edit.item]);
      } catch (error) {
        if (!this.active()) return;
        this.editBusy = false; this.renderDetails();
        this.details.querySelector(".dr-scan-detail-message").textContent = error.message;
      } finally { this.editBusy = false; }
    }

    remove(item) {
      if (!this.active() || !this.removable(item)) return;
      this.recordRemoval(item);
      if (this.items.includes(item)) this.removed = (this.removed || 0) + 1;
      this.items = this.items.filter(row => row !== item);
      item.researchController?.abort();
      this.bookResearchQueue = this.bookResearchQueue.filter(job => job.item !== item);
      this.recognitionQueue = this.recognitionQueue.filter(job => {
        if (job.item !== item) return true;
        job.resolve(); return false;
      });
      if (item.recognitionController) {
        const controller = item.recognitionController; controller.abort(); this.releaseRecognition(item, controller);
      }
      item.photo = null;
      this.closeDetails(); this.render(); this.renderWaiting();
      this.status("Scan removed");
    }

    searchCandidate(row) {
      const reference = row.source_kind === "REFERENCE" || row.requires_materialization;
      return {...row, id: null, catalogue_id: row.catalogue_id || row.id || null,
        image_url: row.display_image_url || row.image_url, candidate_snapshot: {...row}, browser_key: row.key,
        ...(reference ? {reference_selection: {provider: row.provider, system_code: row.system_code,
          language: row.language, provider_id: row.provider_id}} : {})};
    }

    openSearch() {
      if (!this.edit || this.editBusy) return;
      this.searchRevision += 1; this.searchController?.abort(); clearTimeout(this.searchTimer);
      const edit = this.edit;
      edit.detailScroll = this.details.querySelector('.dr-scan-details-content')?.scrollTop ?? edit.detailScroll ?? 0;
      // A slab with no label suggestion opens Search pre-filled with the label's number/name.
      const seed = edit.item.candidates?.length ? ""
        : graded(edit.item) ? String(edit.item.searchSeed || "").replace(/^#\s*/, "").slice(0, 160)
        // 24-G: a card with no suggestion opens Search with what the scan read.
        : scanSearchSeed(edit.item);
      edit.searchState ||= {query: seed, system: "", language: "", sort: "newest", rows: [], cache: new Map()};
      const state = edit.searchState;
      this.details.replaceChildren(); this.details.classList.add("is-search");
      const header = node("header", "dr-scan-details-header");
      const title = node("h2", "", "Search"); title.id = "dr-scan-details-title";
      header.append(title, button("Back", () => { this.searchRevision += 1; this.searchController?.abort(); clearTimeout(this.searchTimer); this.renderDetails(); }));
      const bar = node("div", "dr-scan-searchbar"), input = node("input", "dr-scan-search-input");
      input.type = "search"; input.placeholder = "Search by card name or number"; input.value = state.query;
      input.setAttribute("aria-label", "Search card name or number"); input.maxLength = 160;
      const refresh = (immediate = false) => {
        clearTimeout(this.searchTimer); this.searchRevision += 1; this.searchController?.abort();
        state.query = input.value.trim(); state.rows = [];
        const revision = this.searchRevision;
        this.searchFilters();
        this.details.querySelector(".dr-scan-search-results").replaceChildren();
        if (!state.query && !state.system) {
          this.details.querySelector(".dr-scan-search-message").textContent = "Quick Filters · browse every card, including cards you don’t own";
          return;
        }
        const hint = searchHint(state.query);
        if (hint) {
          // Too incomplete to search: say what to type; send nothing.
          this.details.querySelector(".dr-scan-search-message").textContent = hint;
          return;
        }
        this.details.querySelector(".dr-scan-search-message").textContent = "Searching…";
        if (immediate) this.search(state.query, revision);
        else this.searchTimer = setTimeout(() => this.search(state.query, revision), SEARCH_DEBOUNCE_MS);
      };
      input.addEventListener("input", () => refresh());
      input.addEventListener("keydown", event => { if (event.key === "Enter") { event.preventDefault(); refresh(true); input.blur(); } });
      const clear = button("×", () => { input.value = ""; refresh(true); input.focus(); }); clear.setAttribute("aria-label", "Clear search");
      bar.append(input, clear);
      const scroll = node("div", "dr-scan-search-scroll");
      scroll.append(node("div", "dr-scan-search-filters"), node("p", "dr-scan-search-message"), node("div", "dr-scan-search-games"), node("div", "dr-scan-search-results"));
      scroll.querySelector(".dr-scan-search-results").addEventListener("pointerdown", () => {
        const drawn = this.edit?.searchState?.drawnAt || 0;
        this.searchTouchTooSoon = Date.now() - drawn < SEARCH_SETTLE_MS ? Date.now() : 0;
      }, true);
      this.details.append(header, bar, scroll);
      this.refreshSearch = refresh;
      this.searchFilters(); refresh(true); input.focus();
      if (!this.searchGames) {
        this.request("/api/v1/catalogue-browser/games").then(data => {
          if (!this.active()) return;
          this.searchGames = data.items || [];
          if (this.edit === edit && this.details.classList.contains("is-search")) this.searchFilters();
        }).catch(() => { /* Name/number search remains usable when quick filters are unavailable. */ });
      }
    }

    searchFilters() {
      const edit = this.edit, state = edit?.searchState;
      if (!state || !this.details.classList.contains("is-search")) return;
      const filters = this.details.querySelector(".dr-scan-search-filters"); filters.replaceChildren();
      const rank = game => ({POKEMON_TCG: 0, ONE_PIECE_CARD_GAME: 1}[game.system_code] ?? 2);
      const games = [...(this.searchGames || [])].sort((a, b) => rank(a) - rank(b) || a.game.localeCompare(b.game));
      const select = (label, values, value, onChange) => {
        const wrap = node("label", "", label), control = node("select"); control.setAttribute("aria-label", label);
        values.forEach(([id, text]) => { const option = node("option", "", text); option.value = id; control.append(option); });
        control.value = value; control.addEventListener("change", () => { onChange(control.value); this.refreshSearch(true); });
        wrap.append(control); filters.append(wrap);
      };
      select("Game", [["", "All games"], ...games.map(game => [game.system_code, game.game])], state.system, value => { state.system = value; state.language = ""; });
      const languages = [...new Set(games.filter(game => !state.system || game.system_code === state.system).flatMap(game => game.languages || []))].sort();
      select("Language", [["", "All languages"], ...languages.map(language => [language, language])], state.language, value => { state.language = value; });
      select("Sort", [["newest", "Newest first"], ["name", "Name A–Z"], ["number", "Card number"]], state.sort, value => { state.sort = value; });
      if (state.system || state.language) filters.append(button("Clear filters", () => { state.system = ""; state.language = ""; this.refreshSearch(true); }));
      const quick = this.details.querySelector(".dr-scan-search-games"); quick.replaceChildren(); quick.hidden = Boolean(state.query || state.system);
      for (const game of games) {
        const tile = button("", () => { state.system = game.system_code; state.language = ""; this.refreshSearch(true); }, "dr-scan-game");
        tile.setAttribute("aria-label", "Browse " + game.game);
        tile.append(node("span", "", game.game));
        const art = window.DropRateTitleArt?.game(game.system_code);
        if (art) {
          const logo = node("img"); logo.alt = ""; logo.src = art.url || "/assets/title-art/" + art.file;
          logo.addEventListener("load", () => tile.classList.add("has-logo")); logo.addEventListener("error", () => logo.remove()); tile.append(logo);
        }
        quick.append(tile);
      }
    }

    async search(query, revision, more = false) {
      const edit = this.edit, state = edit?.searchState;
      if (!edit || !state || (!graded(edit) && !correctable(edit.item))) {
        const message = this.details.querySelector(".dr-scan-search-message");
        if (message) message.textContent = "This photo did not reach Drop Rate. Retry it, then search.";
        return;
      }
      this.searchController?.abort();
      const controller = new AbortController(); this.searchController = controller; this.controllers.add(controller);
      const params = new URLSearchParams({q: query, limit: "30", offset: String(more ? state.rows.length : 0),
        product_type: "CARD", owned: "all", sort: state.sort});
      if (state.system) params.set("system_code", state.system);
      if (state.language) params.set("language", state.language);
      const results = this.details.querySelector(".dr-scan-search-results");
      if (!more) {
        results.replaceChildren();
        for (let index = 0; index < 4; index += 1) results.append(node("div", "dr-scan-search-skeleton"));
      }
      const message = this.details.querySelector(".dr-scan-search-message"); message.textContent = "Searching…";
      // Never leave "Searching…" up for ever: give up after a few seconds and offer Retry.
      let timedOut = false;
      const timer = setTimeout(() => { timedOut = true; controller.abort(); }, SEARCH_TIMEOUT_MS);
      // Video review 4 Dec: a name search ("Luffy") showed "Searching…" and empty
      // boxes for three seconds, and he gave up. Say that it is still working.
      const slow = setTimeout(() => { if (message.textContent === "Searching…") message.textContent = looksLikeNumber(query) ? SEARCH_STILL_NUMBER : SEARCH_STILL; }, SEARCH_STILL_MS);
      const failed = text => {
        message.textContent = text;
        results.querySelectorAll(".dr-scan-search-skeleton").forEach(element => element.remove());
        results.querySelectorAll("button").forEach(element => { element.disabled = false; });
        if (!results.querySelector(".dr-scan-search-retry")) {
          results.append(button("Try again", () => this.search(query, revision, more), "dr-scan-search-more dr-scan-search-retry"));
        }
      };
      try {
        edit.item.searched = true;
        const cached = state.cache.get(params.toString());
        const data = cached && Date.now() - cached.time < 60000 ? cached.data
          : await this.request("/api/v1/catalogue-browser/products?" + params, {signal: controller.signal});
        if (!this.active() || this.edit !== edit || revision !== this.searchRevision) return;
        if (state.cache.size >= 20) state.cache.delete(state.cache.keys().next().value);
        state.cache.set(params.toString(), {data, time: Date.now()});
        const rows = (data.items || []).filter(row => row.product_type !== "SEALED");
        state.rows = more ? state.rows.concat(rows) : rows;
        results.replaceChildren();
        message.textContent = state.rows.length ? matchesText(state.rows.length) + " · compare artwork, number and language"
          : data.search_hint || "No results. Try the exact card number or clear filters.";
        for (const row of state.rows) {
          const candidate = this.searchCandidate(row), choice = button("", () => {
            // A touch that began as the list changed under it: ignored, the seller taps again.
            if (this.searchTouchTooSoon && Date.now() - this.searchTouchTooSoon < 1500) { this.searchTouchTooSoon = 0; return; }
            this.chooseSearch(row);
          }, "dr-scan-search-result");
          choice.append(this.thumb({selected: candidate}, "dr-scan-search-art", candidate));
          const copy = node("span"); copy.append(node("strong", "", row.name), node("small", "", meta({selected: candidate})),
            node("small", "", graded(edit) ? "Choose grader in details" : priceText({selected: candidate})));
          choice.append(copy); results.append(choice);
        }
        state.drawnAt = Date.now();
        if (data.has_more) {
          const load = button("Load more", () => { load.disabled = true; this.search(query, revision, true); }, "dr-scan-search-more");
          results.append(load);
        }
      } catch (error) {
        const current = this.active() && this.edit === edit && revision === this.searchRevision
          && this.searchController === controller;
        // Our own newer search or Back changes the revision (not current). Any other
        // abort, by the browser or the network, must not leave "Searching…" up.
        if (timedOut && current) failed(SEARCH_SLOW);
        else if (current) failed(error.name === "AbortError" ? SEARCH_SLOW : error.message || SEARCH_SLOW);
      } finally { clearTimeout(timer); clearTimeout(slow); this.controllers.delete(controller); }
    }

    async chooseSearch(row) {
      const edit = this.edit; if (!edit || this.editBusy) return;
      const candidate = this.searchCandidate(row);
      if (!candidate.catalogue_id && !candidate.reference_selection) return;
      // The choice is saved at once (recordPick); adding to the collection
      // still waits for the explicit Add.
      edit.selected = candidate; edit.searchSelected = true; edit.pickedFromSearch = true;
      this.searchRevision += 1; this.searchController?.abort(); clearTimeout(this.searchTimer);
      document.activeElement?.blur(); this.renderDetails();
      this.recordPick(edit.item, candidate, {fromSearch: true});
    }

    /* Package 24-B. Saves the seller's choice for a scan the moment it is
       made, so an answer is kept even if the card is never added. One request
       at a time per scan, in the order chosen: the last choice wins (the
       server supersedes the earlier one, and the same choice twice is one row). */
    recordPick(item, candidate, {fromSearch = false, settle = false} = {}) {
      if (!this.active() || !this.items.includes(item) || item.requests || book(item) || !candidate) return null;
      const runId = pickRunId(item);
      if (!runId) return null;
      clearTimeout(item.pickTimer); item.pickTimer = null;
      // A printing whose finish must still be chosen cannot be named yet: it
      // is recorded when Add confirms the finish, as before.
      if (!candidate.catalogue_id && storageCandidate(candidate)) { item.pick = null; this.renderPickState(item); return null; }
      const pick = item.pick = {candidate, fromSearch, runId, state: settle ? "pending" : "saving", error: null, savedKey: null};
      this.renderPickState(item);
      if (settle) { item.pickTimer = setTimeout(() => this.flushPick(item), PICK_SETTLE_MS); return null; }
      return this.sendPick(item, pick);
    }

    sendPick(item, pick) {
      const epoch = this.epoch;
      const turn = (item.pickChain || Promise.resolve()).then(() => this.savePick(item, pick, epoch));
      item.pickChain = turn.catch(() => {});
      return turn;
    }

    // Saves a choice still settling (one answer for a run of taps). Returns the pick chain.
    flushPick(item) {
      clearTimeout(item?.pickTimer); if (item) item.pickTimer = null;
      const pick = item?.pick;
      if (pick?.state === "pending" && this.active() && this.items.includes(item)) {
        pick.state = "saving"; this.renderPickState(item); this.sendPick(item, pick);
      }
      return item?.pickChain;
    }

    async savePick(item, pick, epoch) {
      const current = () => this.active(epoch) && this.items.includes(item) && item.pick === pick;
      if (!current()) return;
      const draft = this.edit?.item === item ? this.edit : null;
      try {
        const linked = await this.linkCandidate(item, pick.candidate, graded(draft || item));
        if (!current()) return;
        const searchSelected = pick.fromSearch || linked.bySearch;
        const body = pickBody(item, linked.candidate, searchSelected, pick.fromSearch);
        await this.saveRequest("/api/v1/recognition/runs/" + pick.runId + "/feedback", {method: "POST", body: JSON.stringify(body)});
        if (!current()) return;
        pick.state = "saved"; pick.savedKey = pickKey(body); pick.candidate = linked.candidate;
        const edit = this.edit?.item === item ? this.edit : null;
        if (edit && (edit.selected === linked.original || edit.selected === linked.candidate)) {
          edit.selected = linked.candidate; edit.searchSelected = searchSelected; edit.pickedFromSearch = pick.fromSearch;
        }
        Object.assign(item, {selected: linked.candidate, searchSelected, pickedFromSearch: pick.fromSearch});
        // A card the seller chose is ready to add; a slab still needs its grade and certificate.
        if (!graded(item) && item.status === "unresolved") { item.status = "matched"; item.error = null; }
      } catch (error) {
        if (!current()) return;
        pick.state = "failed";
        pick.error = "Couldn't save your choice: " + String(error?.message || "the server did not answer").replace(/[.\s]+$/, "") + ".";
      }
      this.renderPickState(item);
    }

    retryPick(item) {
      const pick = item.pick;
      if (!pick || pick.state !== "failed") return null;
      return this.recordPick(item, pick.candidate, {fromSearch: pick.fromSearch});
    }

    /* Gives a suggestion that is not a catalogue card yet its catalogue id
       (the same server calls Add always made). bySearch: the server records
       such a printing as a search choice. */
    async linkCandidate(item, candidate, isGraded) {
      if (candidate.catalogue_id) return {candidate, original: candidate, bySearch: false};
      if (isGraded && !usableRun(item) && candidate.browser_key) {
        const data = await this.request("/api/v1/catalogue-browser/select", {method: "POST",
          body: JSON.stringify({key: candidate.browser_key, confirmed: true})});
        if (!data.catalogue_id) throw new Error("This printing could not be confirmed. Please retry.");
        return {candidate: {...candidate, catalogue_id: data.catalogue_id}, original: candidate, bySearch: false};
      }
      if (candidate.reference_selection) {
        const data = await this.request("/api/v1/recognition/runs/" + item.run.id + "/references/select", {
          method: "POST", body: JSON.stringify(candidate.reference_selection),
        });
        if (!data.catalogue_id) throw new Error("This reference could not be confirmed. Please retry.");
        return {candidate: {...candidate, catalogue_id: data.catalogue_id,
          candidate_snapshot: {...snapshot(candidate), ...data.selected}}, original: candidate, bySearch: true};
      }
      const data = await this.request("/api/v1/recognition/runs/" + item.run.id + "/candidates/" + candidate.id + "/materialize", {method: "POST"});
      const made = (data.candidates || []).find(row => row.id === candidate.id);
      if (!made?.catalogue_id) throw new Error("This printing still needs Drop Rate review. Choose a catalogue match or search manually.");
      item.candidates = data.candidates; item.run = data.run || item.run;
      return {candidate: made, original: candidate, bySearch: false};
    }

    /* Shows whether the choice is saved, without redrawing the sheet the seller is using. */
    renderPickState(item) {
      if (!this.active()) return;
      if (this.edit?.item === item && !this.sheet.hidden && !this.details.classList.contains("is-search")
          && this.details.querySelector("[data-details-save]")) {
        this.pickNotice(this.details.querySelector(".dr-scan-pick-notice"), item);
        this.updateDetailsSave();
      }
      this.render();
    }

    pickNotice(host, item) {
      if (!host) return;
      host.replaceChildren();
      const pick = item.pick;
      if (pick?.state === "saving") host.append(node("p", "dr-scan-photo-note dr-scan-pick-saving", "Saving your choice…"));
      if (pick?.state !== "failed") return;
      host.append(node("p", "dr-scan-item-error dr-scan-pick-error", pick.error));
      const retry = button("Retry", () => this.retryPick(item), "dr-scan-text-button dr-scan-pick-retry");
      retry.setAttribute("aria-label", "Retry saving your choice for " + name({...item, selected: pick.candidate}));
      host.append(retry);
    }

    /* "None of these" is an answer. A scan removed with nothing chosen is
       recorded as that; a scan whose choice is already saved keeps the choice
       and is only taken off the waiting list. A scan the scanner had matched
       by itself and the seller never touched records nothing. Never blocks. */
    recordRemoval(item) {
      if (item.status === "added" || item.requests || book(item) || !this.active()) return;
      const runId = pickRunId(item);
      if (!runId) return;
      let call = null;
      if (item.pick?.state === "saved") call = this.request("/api/v1/recognition/runs/" + runId + "/discard", {method: "POST"});
      else if (!item.pick && !item.selected) call = this.request("/api/v1/recognition/runs/" + runId + "/feedback", {method: "POST",
        body: JSON.stringify({outcome: "REJECTED_ALL", selected_catalogue_id: null,
          notes: item.searched ? "none of these: scan removed after searching" : "none of these: scan removed"})});
      call?.catch(() => { /* Removing a scan never waits for, or fails on, this record. */ });
    }

    /* Scans picked earlier (any session, any device) but never added. The
       list always comes from the server; nothing is added without Add. */
    waitingHosts() {
      if (!this.waitingBoxes) {
        const camera = node("section", "dr-scan-waiting dr-scan-waiting-camera"), review = node("section", "dr-scan-waiting dr-scan-waiting-review");
        camera.hidden = true; review.hidden = true;
        this.find(".dr-scan-modes").after(camera);
        this.find(".dr-scan-review-list").before(review);
        this.waitingBoxes = [camera, review];
      }
      return this.waitingBoxes;
    }

    waitingRows() {
      const here = new Set(this.items.map(item => pickRunId(item)).filter(Boolean));
      return (this.waiting?.items || []).filter(row => !here.has(row.run_id));
    }

    async loadWaiting() {
      const epoch = this.epoch;
      this.waiting ||= {items: [], canDiscard: false, busy: false, confirmDiscard: false, message: ""};
      try {
        const data = await this.request("/api/v1/recognition/waiting");
        if (!this.active(epoch)) return;
        this.waiting.items = Array.isArray(data?.items) ? data.items.filter(row => row?.run_id && row.catalogue?.id && row.feedback_id) : [];
        this.waiting.canDiscard = data?.can_discard === true;
      } catch (_) { /* The scanner works without the list; opening it again retries. */ }
      if (this.active(epoch)) this.renderWaiting();
    }

    renderWaiting() {
      const state = this.waiting;
      if (!state) return;
      const rows = this.waitingRows();
      for (const host of this.waitingHosts()) {
        host.replaceChildren();
        // In the camera the line sits where this session's scans appear, so it gives way to them.
        host.hidden = (!rows.length && !state.message) || (host.classList.contains("dr-scan-waiting-camera") && this.items.length > 0);
        if (host.hidden) continue;
        if (rows.length) {
          host.append(node("strong", "dr-scan-waiting-count", waitingText(rows.length)));
          const names = rows.slice(0, 3).map(row => row.catalogue.name).filter(Boolean).join(", ");
          host.append(node("span", "dr-scan-waiting-names", names + (rows.length > 3 ? " and " + (rows.length - 3) + " more" : "")));
          const actions = node("div", "dr-scan-waiting-actions");
          if (state.confirmDiscard) {
            const yes = button("Discard " + (rows.length === 1 ? "it" : "all " + rows.length), () => this.discardWaiting(), "dr-scan-waiting-discard-yes");
            const keep = button("Keep", () => { state.confirmDiscard = false; this.renderWaiting(); }, "dr-scan-waiting-keep");
            yes.disabled = keep.disabled = state.busy; actions.append(yes, keep);
          } else {
            const add = button(state.busy ? "Adding…" : "Add all", () => this.addWaiting(), "dr-scan-waiting-add");
            add.disabled = state.busy || this.saving; actions.append(add);
            if (state.canDiscard) {
              const discard = button("Discard", () => { state.confirmDiscard = true; state.message = ""; this.renderWaiting(); }, "dr-scan-waiting-discard");
              discard.disabled = state.busy || this.saving; actions.append(discard);
            }
          }
          host.append(actions);
        }
        if (state.message) { const note = node("p", "dr-scan-waiting-message", state.message); note.setAttribute("role", "status"); host.append(note); }
      }
    }

    async addWaiting() {
      const state = this.waiting;
      if (!state || state.busy || this.saving || !this.active()) return;
      const epoch = this.epoch;
      state.busy = true; state.message = ""; state.confirmDiscard = false; this.renderWaiting();
      let added = 0, failed = 0, reason = "";
      try {
        // Read the list again first: another tab or phone may have added some.
        await this.loadWaiting();
        if (!this.active(epoch)) return;
        const seller = this.options.role === "seller";
        for (const row of this.waitingRows()) {
          const physical = {condition: null, seal_status: null, grading_company: null, grade: null, certificate_number: null,
            language: row.catalogue.language || null};
          const payload = seller ? {...physical, recognition_run_id: row.run_id, selected_catalogue_id: row.catalogue.id}
            : {...physical, catalogue_id: row.catalogue.id, identity_confirmed: false,
              notes: "Recognition run " + row.run_id + " · confirmed in scanner review"};
          try {
            // The saved choice's own id is the request key, so the same
            // waiting card can never be added twice from this list.
            const data = await this.saveRequest(seller ? "/api/v1/owner/recognition-intake" : "/api/v1/inventory/intake", {
              method: "POST", headers: {"Idempotency-Key": row.feedback_id}, body: JSON.stringify(payload)});
            if (!this.active(epoch)) return;
            if (!data.inventory?.inventory_code) throw new Error("Save confirmation was incomplete.");
            added += 1;
          } catch (error) {
            if (!this.active(epoch)) return;
            failed += 1; reason ||= error.message || "the save failed";
          }
        }
        state.message = added + " added to your collection." + (failed ? " " + failed + " not added: " + String(reason).replace(/[.\s]+$/, "") + "." : "");
      } finally {
        if (this.active(epoch)) { state.busy = false; await this.loadWaiting(); }
      }
      if (!this.active(epoch) || !added) return;
      try { await this.options.afterSave(); } catch (_) { /* The collection refreshes on its next load. */ }
    }

    async discardWaiting() {
      const state = this.waiting;
      if (!state || state.busy || !this.active()) return;
      const epoch = this.epoch;
      state.busy = true; state.message = ""; this.renderWaiting();
      let discarded = 0, failed = 0;
      try {
        for (const row of this.waitingRows()) {
          try { await this.request("/api/v1/recognition/runs/" + row.run_id + "/discard", {method: "POST"}); discarded += 1; }
          catch (_) { if (!this.active(epoch)) return; failed += 1; }
        }
        state.message = discarded + " discarded. Nothing was added." + (failed ? " " + failed + " could not be discarded; try again." : "");
      } finally {
        if (this.active(epoch)) { state.busy = false; state.confirmDiscard = false; await this.loadWaiting(); }
      }
    }

    freeze(item) {
      if (book(item)) throw new Error("Review and save books through book intake.");
      if (item.requests) return;
      const isSealed = sealed(item), card = snapshot(item.selected);
      if (graded(item) && !item.selected && item.unlisted) {
        const entry = item.unlisted;
        item.feedbackSaved = true; item.unlistedSave = true;
        item.requests = [{key: crypto.randomUUID(), body: JSON.stringify({category: "GRADED_CARD",
          new_catalogue: {product_type: "CARD", game: entry.game, name: entry.name.trim(), set_name: entry.set_name.trim(),
            card_number: entry.card_number.trim(), language: entry.language},
          grading_company: item.grading_company, grade: item.grade, certificate_number: item.certificate_number,
          language: entry.language}), result: null}];
        return;
      }
      if (graded(item)) {
        // A slab's answer is recorded when its scan has a row (package 24-B);
        // it never holds the slab back (feedbackOptional).
        const runId = pickRunId(item);
        const answer = runId ? pickBody(item, item.selected, item.searchSelected, item.pickedFromSearch || false) : null;
        item.feedback = answer ? JSON.stringify(answer) : null; item.feedbackRunId = runId; item.feedbackOptional = true;
        item.feedbackSaved = !answer || pickSaved(item, answer);
        item.requests = [{key: crypto.randomUUID(), body: JSON.stringify({selected_catalogue_id: item.selected.catalogue_id,
          grading_company: item.grading_company, grade: item.grade, certificate_number: item.certificate_number,
          language: card.language || null}), result: null}];
        return;
      }
      // A reference printing picked from the scan's own suggestions is still
      // recorded as CORRECTED_BY_SEARCH (the only outcome the server accepts
      // for it); the note says where it came from so accuracy can be measured.
      // A choice already saved when it was made (recordPick) is not sent again.
      const answer = pickBody(item, item.selected, item.searchSelected, item.pickedFromSearch || false);
      item.feedback = JSON.stringify(answer); item.feedbackRunId = item.run.id; item.feedbackOptional = false;
      item.feedbackSaved = pickSaved(item, answer);
      const physical = {condition: isSealed ? null : item.condition || null, seal_status: isSealed ? "SEALED" : null,
        grading_company: null, grade: null, certificate_number: null, language: card.language || scanLanguage(item)};
      const payload = this.options.role === "seller"
        ? {...physical, recognition_run_id: item.run.id, selected_catalogue_id: item.selected.catalogue_id}
        : {...physical, catalogue_id: item.selected.catalogue_id, identity_confirmed: false,
          notes: "Recognition run " + item.run.id + " · confirmed in scanner review"};
      item.requests = Array.from({length: item.quantity}, () => ({key: crypto.randomUUID(), body: JSON.stringify(payload), result: null}));
    }

    async saveAll(onlyItems = null) {
      if (this.saving || !this.active() || !this.items.length) return;
      if (this.items.every(item => item.status === "added")) { this.close(); this.options.viewInventory(); return; }
      // Choices still settling are saved first, so they are added with the rest.
      const settling = this.items.filter(item => item.pick?.state === "pending");
      if (settling.length) await Promise.all(settling.map(item => this.flushPick(item)));
      if (this.saving || !this.active()) return;
      const targets = (onlyItems || this.items).filter(item => this.items.includes(item)
        && item.status !== "added" && this.ready(item));
      if (!targets.length) {
        const nextBook = (onlyItems || this.items).find(item => book(item) && this.editable(item));
        if (nextBook) this.openDetails(nextBook);
        return;
      }
      this.saving = true; targets.forEach(item => this.freeze(item)); this.renderReview();
      const epoch = this.epoch;
      const message = this.find(".dr-scan-save-message");
      let added = 0, failed = 0;
      const withPhotos = [];
      for (const item of targets) {
        if (!this.active(epoch)) return;
        if (item.status === "added") continue;
        try {
          message.textContent = "Adding " + name(item) + "…";
          if (!item.feedbackSaved) {
            try { await this.saveRequest("/api/v1/recognition/runs/" + (item.feedbackRunId || item.run.id) + "/feedback", {method: "POST", body: item.feedback}); }
            catch (error) { if (!item.feedbackOptional) throw error; }
            item.feedbackSaved = true;
          }
          for (const pending of item.requests) {
            if (pending.result) continue;
            const data = await this.saveRequest(item.unlistedSave
              ? (this.options.role === "seller" ? "/api/v1/owner/collectibles/intake" : "/api/v1/inventory/collectibles/intake")
              : graded(item) ? (this.options.role === "seller" ? "/api/v1/owner/graded-certificate-intake" : "/api/v1/inventory/graded-intake")
              : this.options.role === "seller" ? "/api/v1/owner/recognition-intake" : "/api/v1/inventory/intake", {
              method: "POST", headers: {"Idempotency-Key": pending.key}, body: pending.body,
            });
            if (!this.active(epoch)) return;
            if (!data.inventory?.inventory_code) throw new Error("Save confirmation was incomplete. Retry to check this same request.");
            pending.result = data; added += 1;
            // 7 Dec 2026 (#1464): a card added in finish "Unknown" gets a one-tap finish question.
            const savedCard = data.catalogue || {};
            item.finishPick = String(savedCard.variant || "").trim() === "Unknown" && data.inventory?.id
              ? {inventory_id: data.inventory.id, variant: "Unknown", game: savedCard.game} : null;
            if (graded(item)) item.savedGradedValue = data.valuation?.market_value_minor ?? data.inventory.market_value_minor ?? null;
          }
          item.status = "added"; item.error = null;
          // Inventory has committed: the item is Added now. Its photo uploads
          // afterwards in the background with its own status and retry, and
          // can never turn into another inventory-intake request.
          if (this.scanPhoto(item) && window.DropRateScanPhotos) { item.photoUploading = true; withPhotos.push(item); }
          else item.photo = null;
        } catch (error) {
          if (!this.active(epoch)) return;
          item.status = "save-error"; failed += 1;
          item.saveRefused = refusedSave(error) && !(item.requests || []).some(pending => pending.result);
          item.error = "Not added: " + (error.message || "the save failed.")
            + (item.saveRefused ? " Remove this scan, or search for the right card." : "");
        }
        this.renderReview();
      }
      if (!this.active(epoch)) return;
      this.saving = false; this.render();
      for (const waiting of this.items.filter(row => row.autoAccept?.pending)) setTimeout(() => this.autoAdd(waiting), 0);
      message.textContent = failed ? added + " added · " + failed + " not added: the reason is shown on " + (failed === 1 ? "that item" : "each item")
          + ". Retry the remaining saves, or remove a scan you don't want; their details are locked to prevent duplicate copies."
        : added + " added to your collection. Listing for sale is a separate action.";
      if (withPhotos.length) message.textContent += withPhotos.length === 1 ? " Its photo is uploading." : " Their photos are uploading.";
      if (this.items.some(item => !item.requests && !this.ready(item))) message.textContent += " Uncertain matches remain for confirmation.";
      this.status(message.textContent);
      const photoWork = this.uploadPhotos(withPhotos, epoch);
      this.renderWaiting();
      try { await this.options.afterSave(); }
      catch (_) { if (this.active(epoch)) message.textContent += " Refresh your collection to see the latest totals."; }
      await photoWork;
    }

    /* One save request with a time limit and a plain message when it runs out. */
    async saveRequest(path, options) {
      const limit = timeoutSignal(SAVE_TIMEOUT_MS);
      try { return await this.request(path, {...options, signal: limit.signal}); }
      catch (error) { throw error.name === "AbortError" && this.active() ? new Error(SAVE_SLOW) : error; }
      finally { limit.done(); }
    }

    /* Photos for items that are already saved. Never blocks the Add button. */
    async uploadPhotos(items, epoch) {
      for (const item of items) {
        if (!this.active(epoch)) return;
        try { await this.saveScanPhoto(item, epoch); }
        catch (error) {
          if (!this.active(epoch)) return;
          item.photoPending = true; item.photoError = error.message;
        }
        item.photoUploading = false;
        if (!item.photoPending) item.photo = null;
        if (this.active(epoch)) this.render();
      }
      if (!items.length || !this.active(epoch)) return;
      const message = this.find(".dr-scan-save-message");
      const pending = this.items.filter(item => item.photoPending).length;
      const note = pending
        ? `${pending} ${pending === 1 ? "photo needs" : "photos need"} retrying; the items are already saved.`
        : items.length === 1 ? "Photo saved for review." : "Photos saved for review.";
      message.textContent = message.textContent.replace(/ (Its photo is|Their photos are) uploading\./, "") + " " + note;
      this.status(note);
    }
  }

  return {Scanner, researchBook, analyzeCardPresence, assessCardPhoto, findCardCorners, cardGeometry, warpCard,
    prepareCardShot, captureQualityRecord, numberTextHeight, videoScaleOf, PHOTO_CHECKS, PHOTO_HINTS, photoHint,
    fineDetailScore, detailRects, cardDetail, pickBestShot, CAPTURE, applyCaptureSettings, sameView, deviceClass, describeCamera,
    laplacianVariance, gateCue, gateSettings, GATE_CUES, lensClass, readEventStream, earlySameCard, earlyTileLabel, versionLabels, tileLabels,
    isMobile: () => window.matchMedia("(max-width: 900px)").matches};
})();

