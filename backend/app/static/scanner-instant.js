/* Package 24-D: the instant guess on the scan strip.

   The server compares the photo with the stored reference pictures and, when
   one card stands clearly ahead, names it in well under a second. This module
   decides how that guess is worded and shown. It is always provisional:
   "Looks like <card> · checking…" with the reference picture marked
   "Checking", on a tile that cannot be opened. Nothing is selected, priced or
   added from it. The full reading then confirms it (the same card simply
   becomes the result) or replaces it.

   scanner-flow.js works without this file (it then shows the older
   "Quick guess" wording and no picture). */
window.DropRateScanInstant = (() => {
  const snapshot = quick => quick?.candidate_snapshot || {};
  const text = value => String(value == null ? "" : value).trim();
  // "058/102" and "58" are the same collector number; "OP01-016" stays as it is.
  const numberKey = value => text(value).split("/")[0].toUpperCase().replace(/\s+/g, "").replace(/^0+(?=\d)/, "");
  const nameKey = value => text(value).normalize("NFKC").replace(/[\s・·.\-]/gu, "").toLowerCase();

  /* A guess the strip may show: marked as still being checked by the server
     and naming a card. Anything else is ignored. */
  const usable = quick => Boolean(quick && quick.confirmed === false && quick.state === "QUICK_MATCH_CHECKING"
    && (text(snapshot(quick).name) || text(snapshot(quick).card_number)));

  const cardName = quick => [text(snapshot(quick).name), text(snapshot(quick).card_number)].filter(Boolean).join(" · ")
    || "a catalogue card";
  const label = quick => "Looks like " + cardName(quick) + " · checking…";

  const picture = quick => {
    const url = text(quick?.image_url || snapshot(quick).image_url);
    return /^https:\/\//i.test(url) ? url : "";
  };

  /* Was the guess the card the full reading lists first? The same catalogue
     row, the same reference row, or the same game and collector number (the
     guess names a card; its exact printing is the full reading's job). */
  const same = (quick, top) => {
    if (!quick || !top) return false;
    const card = top.candidate_snapshot || {};
    if (quick.catalogue_id && top.catalogue_id) return quick.catalogue_id === top.catalogue_id;
    const reference = quick.reference || {};
    if (reference.provider_id && top.provider_id && reference.provider_id === top.provider_id
        && text(reference.provider).toLowerCase() === text(top.provider).toLowerCase()) return true;
    const guessed = numberKey(snapshot(quick).card_number), found = numberKey(card.card_number || card.base_card_id);
    if (guessed && found) {
      const games = [text(snapshot(quick).game), text(card.game)];
      return guessed === found && (!games[0] || !games[1] || games[0] === games[1]);
    }
    return !guessed && !found && Boolean(nameKey(snapshot(quick).name)) && nameKey(snapshot(quick).name) === nameKey(card.name);
  };

  /* Puts the reference picture of the guess on a tile that is still being
     read, labelled "Checking"; if it cannot load, the seller's own photo
     comes back. Returns false when there is no picture to show. */
  const showPicture = (image, captionNode, quick, scannedPhoto) => {
    const url = picture(quick);
    if (!url) return false;
    image.referrerPolicy = "no-referrer";
    image.alt = "Reference picture of " + cardName(quick) + " · still checking";
    image.title = "Not confirmed yet";
    image.addEventListener("error", () => {
      const photo = typeof scannedPhoto === "function" ? scannedPhoto() : null;
      if (photo) { image.title = "Scanned photo, not verified catalogue artwork"; image.src = photo; if (captionNode) captionNode.textContent = "Scan photo"; }
      else { image.hidden = true; if (captionNode) captionNode.hidden = true; }
    }, {once: true});
    image.hidden = false; image.src = url;
    if (captionNode) { captionNode.textContent = "Checking"; captionNode.hidden = false; }
    return true;
  };

  return {usable, label, cardName, picture, same, showPicture, numberKey};
})();
