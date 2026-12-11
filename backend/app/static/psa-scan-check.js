/* PSA certificate look-up on a scanned slab (11 Dec 2026). Behind TCG_PSA_SCAN_CHECK_ENABLED (default off).

   The scanner calls, once per scanned slab tile (graded mode, after the reader's answer):
     const block = DropRatePsaScanCheck.render({runId, request});
     tile.append(block);
   - runId: the scan's recognition run (item.run.id).
   - request(url, options): the page's API call (JSON; throws an Error with .status, .detail and the message).

   The server decides everything from our own scan: only a slab the scan read as PSA, with a 7 to 10 digit
   certificate number, is looked up. The block then shows the fields PSA returns for that certificate, a link to
   PSA's own certificate page and a plain note; or "PSA check unavailable today, try tomorrow." when the day's
   25 calls are used up; or that PSA has no such certificate. For anything else (switched off, not a PSA slab,
   no number read) the block stays empty and hidden, so the tile is exactly as before.
   Nothing from PSA is kept on the page or passed to the scanner. Text only, never HTML. */
"use strict";
(function () {
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  };
  const safeLink = url => (typeof url === "string" && url.startsWith("https://www.psacard.com/cert/") ? url : null);

  function show(box, data) {
    box.replaceChildren();
    const status = data?.status;
    if (status === "OK") {
      box.append(el("p", "dr-psa-check-title", "PSA certificate"));
      const list = el("dl", "dr-psa-check-fields");
      for (const field of Array.isArray(data.fields) ? data.fields : []) {
        list.append(el("dt", null, String(field.label || "")), el("dd", null, String(field.value || "")));
      }
      box.append(list);
      box.append(el("p", "dr-psa-check-note", "Check these against your slab."));
    } else if (status === "LIMIT" || status === "NOT_FOUND" || status === "UNAVAILABLE") {
      box.append(el("p", "dr-psa-check-message", String(data.message || "PSA check unavailable.")));
    } else {
      box.hidden = true;            // switched off, not a PSA slab, no number read: the tile is as before
      return;
    }
    const page = safeLink(data.cert_page_url);
    if (page) {
      const link = el("a", "dr-psa-check-link", "See PSA's record");
      link.href = page; link.target = "_blank"; link.rel = "noopener noreferrer";
      box.append(link);
    }
    box.hidden = false;
  }

  function render({runId, request}) {
    const box = el("div", "dr-psa-check");
    box.hidden = true;
    box.setAttribute("role", "status");
    box.setAttribute("aria-label", "PSA certificate check");
    if (!runId || typeof request !== "function") return box;
    Promise.resolve()
      .then(() => request("/api/v1/grader-check/psa/scan", {method: "POST", body: JSON.stringify({run_id: runId})}))
      .then(data => show(box, data))
      .catch(error => {
        // The page's request throws on a refusal with .status, .detail and the answer's message. The look-up's
        // own answers carry a message and no detail (429 LIMIT, 404 NOT_FOUND, 503 UNAVAILABLE); "switched off"
        // and "not set up" carry a detail and stay hidden.
        const outcome = {429: "LIMIT", 404: "NOT_FOUND", 503: "UNAVAILABLE"}[error?.status];
        if (outcome && error.detail == null && error.message) show(box, {status: outcome, message: error.message});
        else box.hidden = true;
      });
    return box;
  }

  window.DropRatePsaScanCheck = Object.freeze({render});
})();
