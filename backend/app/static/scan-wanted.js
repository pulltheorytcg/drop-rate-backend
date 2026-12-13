/* Plan 31 (13 Dec 2026): the scan-time wanted note, "Buyers are looking for this one · going price £X".
   The scanner (scanner-flow.js) uses this module only when it is on the page:
     const answer = await DropRateScanWanted.check(card, request);   // card: catalogue_id and/or reference_selection
     const line = DropRateScanWanted.note(answer);                          // a <p>, or null
   One question per catalogue card per page (answers are kept), text only, never a button or a step, and
   any failure answers null so the scanner shows exactly what it showed before. */
"use strict";
(function () {
  const answers = new Map();
  // The question for a scan candidate: its catalogue card and/or the exact library printing it names.
  function query(card) {
    const params = new URLSearchParams();
    if (card && card.catalogue_id) params.set("catalogue_id", card.catalogue_id);
    const ref = card && card.reference_selection;
    if (ref && ref.system_code && ref.language && ref.provider_id) {
      params.set("system_code", ref.system_code);
      params.set("language", ref.language);
      params.set("provider_id", ref.provider_id);
    }
    return params.toString();
  }
  function check(card, request) {
    const key = query(card);
    if (!key || typeof request !== "function") return Promise.resolve(null);
    if (!answers.has(key)) {
      answers.set(key, Promise.resolve()
        .then(() => request("/api/v1/wanted/check?" + key))
        .then(answer => (answer && answer.wanted === true ? answer : null))
        .catch(() => null));
    }
    return answers.get(key);
  }
  function note(answer) {
    if (!answer || answer.wanted !== true) return null;
    const price = Number.isInteger(answer.price_minor) && answer.price_minor > 0
      ? " · going price £" + (answer.price_minor / 100).toFixed(2) : "";
    const line = document.createElement("p");
    line.className = "dr-scan-wanted-note";
    line.dataset.scanWanted = "true";
    line.textContent = (answer.note || "Buyers are looking for this one") + price;
    return line;
  }
  window.DropRateScanWanted = Object.freeze({check, note, query});
})();
