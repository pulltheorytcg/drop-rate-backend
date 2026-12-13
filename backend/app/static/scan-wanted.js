/* Plan 31 (13 Dec 2026): the scan-time wanted note, "Buyers are looking for this one · going price £X".
   The scanner (scanner-flow.js) uses this module only when it is on the page:
     const answer = await DropRateScanWanted.check(catalogueId, request);   // null unless the card is wanted
     const line = DropRateScanWanted.note(answer);                          // a <p>, or null
   One question per catalogue card per page (answers are kept), text only, never a button or a step, and
   any failure answers null so the scanner shows exactly what it showed before. */
"use strict";
(function () {
  const answers = new Map();
  function check(catalogueId, request) {
    if (!catalogueId || typeof request !== "function") return Promise.resolve(null);
    if (!answers.has(catalogueId)) {
      answers.set(catalogueId, Promise.resolve()
        .then(() => request("/api/v1/wanted/check?catalogue_id=" + encodeURIComponent(catalogueId)))
        .then(answer => (answer && answer.wanted === true ? answer : null))
        .catch(() => null));
    }
    return answers.get(catalogueId);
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
  window.DropRateScanWanted = Object.freeze({check, note});
})();
