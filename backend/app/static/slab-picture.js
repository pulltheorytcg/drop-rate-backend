/* 12 Dec 2026: the grader's own photo of a verified slab on the scanner's slab result (PSA or ACE).
   The scanner (scanner-flow.js) calls, for a graded scan with a certificate:
     const node = DropRateSlabPicture.render({runId, provider, certificate, verified, session});
   - session(): {access_token}. The picture comes only from Drop Rate's own address
     (GET /api/v1/grading-certificates/official-picture, backend slab_official_picture.py), never from the grader's
     host: the app's image policy does not allow it, and nothing is stored (PSA within its 60-day rule).
   - Synchronous, never throws. null when there is nothing to ask for (not verified, another grader, no certificate).
   - The node stays hidden until the picture has loaded; then node.dataset.ready = "true" and a "slabpicture:ready"
     event fires on it, so the scanner keeps its card art until then (and for good, if the picture is unavailable:
     the route answers 404 while switched off). */
"use strict";
(function () {
  const ROUTE = "/api/v1/grading-certificates/official-picture";
  const GRADERS = ["PSA", "ACE"];

  function render(ctx) {
    try {
      const provider = String(ctx?.provider || "").trim().toUpperCase();
      const certificate = String(ctx?.certificate || "").trim();
      if (ctx?.verified !== true || !GRADERS.includes(provider) || !/^[A-Za-z0-9-]{3,20}$/.test(certificate)) return null;
      const box = document.createElement("figure");
      box.className = "dr-slab-picture";
      box.hidden = true;
      const img = document.createElement("img");
      img.alt = `${provider}'s photo of this slab`;
      img.decoding = "async";
      const caption = document.createElement("figcaption");
      caption.textContent = `${provider}'s photo of this slab`;
      box.append(img, caption);
      const path = `${ROUTE}?provider=${encodeURIComponent(provider)}&certificate=${encodeURIComponent(certificate)}&side=FRONT`;
      (async () => {
        try {
          const token = ctx.session?.()?.access_token;
          if (!token) return;
          const response = await fetch(path, {headers: {Authorization: `Bearer ${token}`}, cache: "no-store"});
          if (!response.ok) return;
          const blob = await response.blob();
          if (!/^image\/(png|jpeg|webp)$/.test(blob.type) || blob.size > 12 * 1024 * 1024) return;
          const url = URL.createObjectURL(blob);
          img.addEventListener("load", () => {
            box.hidden = false;
            box.dataset.ready = "true";
            box.dispatchEvent(new Event("slabpicture:ready", {bubbles: true}));
          }, {once: true});
          img.addEventListener("error", () => URL.revokeObjectURL(url), {once: true});
          img.src = url;
        } catch (_) { /* optional: the scanner keeps its card art */ }
      })();
      return box;
    } catch (_) {
      return null;
    }
  }

  window.DropRateSlabPicture = Object.freeze({render, ROUTE});
})();
