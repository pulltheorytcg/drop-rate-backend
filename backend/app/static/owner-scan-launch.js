"use strict";

/* The seller hub's Scan screen. There is one scanner, the full-screen flow in
   scanner-flow.js, on a phone and on a computer; this file only opens and
   closes it. A computer with no camera chooses a photo inside that scanner.
   (The older desktop upload-and-confirm panel was removed on 14 Dec 2026; the
   launcher it shared a file with moved here.) */
state.ownerRecognition = {status: null};

function ownerScanMessage(text = "", kind = "") {
  const node = byId("owner-scan-message");
  if (!node) return;
  node.textContent = text;
  node.className = `owner-card-message${kind ? ` ${kind}` : ""}`;
}

function ownerSharedScanner() {
  if (!window.dropRateScanner || !window.dropRateScanner.active()) {
      window.dropRateScanner?.destroy();
      window.dropRateScanner = new window.DropRateScanner.Scanner({
        role: "seller", session: () => state.session,
        // Scanner owns account-bound refresh; do not retry a stale request using a new login.
        request: (path, options) => apiRequest(path, options, false),
        // 8 Dec 2026: apiRequest can read an event-stream answer (the early sheet, founder and test accounts).
        streams: typeof apiRequest === "function" && apiRequest.supportsStreams === true,
        // Task 17c: how many photos to read at once, and whether to show a quick match.
        scanSettings: () => apiRequest("/api/v1/recognition/status", {}, false),
        // 8 Dec 2026: founders see a marker when those settings fail to load (the scanner then runs on defaults).
        founder: () => Boolean(window.DropRateQuickSell?.isFounder?.()),
        // Plan 17 WP-E: one refresh at a time for the whole page. A second
        // refresh of the same token (scanner + portal) revokes the session.
        refreshSession: async token => {
          const refreshed = await window.PullTheoryHubSession.refresh(() => authRequest("/token?grant_type=refresh_token", {
            method: "POST", body: JSON.stringify({refresh_token: token}),
          }));
          return refreshed?.access_token ? refreshed : state.session;
        },
        saveSession: session => saveSession(session),
        // 24-G: the card just added is first in the collection and on Home.
        afterSave: () => Promise.all([loadOwnerOverview(),
          window.DropRateCollection?.showNewestAfterAdd ? window.DropRateCollection.showNewestAfterAdd() : loadOwnerInventory()]),
        viewInventory: () => activateOwnerView("inventory"),
        openBooks: options => window.DropRateBooks?.open(options) ?? false,
        onClose: () => {
          // On a phone, closing the scanner goes Home; on a computer the Scan
          // screen and its Open scanner button stay.
          // Do not redirect if another tab already closed this scanner.
          if (window.matchMedia?.("(max-width: 900px)")?.matches
              && !byId("owner-view-scan")?.classList.contains("hidden")) {
            activateOwnerView("overview", true);
          }
        },
      });
    }
  return window.dropRateScanner;
}

async function ownerScanStartCamera() {
  if (!window.DropRateScanner) {
    throw new Error("The scanner is temporarily unavailable. Reload the page and try again.");
  }
  ownerSharedScanner();
  // A tab click always opens the LIVE view even when previous scans still
  // await review. They stay safely queued for Next / Review, not discarded.
  await window.dropRateScanner.open(window.dropRateScanner.mode, {preferCamera: true});
}

// This entry point is called *synchronously from the Scan navigation click*.
// Do not await recognition status, fetch config, or an animation before calling
// ownerScanStartCamera: browsers require a user gesture for camera permission.
function ownerRecognitionLaunchCamera() {
  if (!state.session?.access_token || byId("owner-view-scan")?.classList.contains("hidden")) return;
  if (window.dropRateScanner?.dialog?.open) return;
  void ownerScanStartCamera().catch(error => {
    const reason = error?.name === "NotAllowedError"
      ? (window.matchMedia?.("(max-width: 900px)")?.matches
          ? "Allow camera access in your browser settings, then reopen Scan."
          : "Allow camera access in your browser, or open the scanner and choose a photo.")
      : error?.message || "Camera unavailable. Try opening Scan again.";
    if (!byId("owner-view-scan")?.classList.contains("hidden")) {
      ownerScanMessage(reason, "error");
      window.dropRateScanner?.status?.(reason);
    }
  });
}
window.ownerRecognitionLaunchCamera = ownerRecognitionLaunchCamera;
byId("owner-mobile-open-scanner")?.addEventListener("click", ownerRecognitionLaunchCamera);

function ownerRecognitionLeave() {
  // Invalidate pending camera permission grants, even on browser Back/hash
  // navigation. Keep queued recognised cards intact until the user saves them.
  const scanner = window.dropRateScanner;
  if (!scanner) return;
  scanner.stopCamera();
  if (scanner.dialog?.open && !scanner.saving && !scanner.editBusy) scanner.close();
}
window.ownerRecognitionLeave = ownerRecognitionLeave;

async function ownerRecognitionEnter() {
  if (!state.session?.access_token || state.ownerRecognition.status) return;
  const open = byId("owner-mobile-open-scanner");
  try {
    const data = await apiRequest("/api/v1/recognition/status");
    state.ownerRecognition.status = data;
    if (open) open.disabled = !data.configured;
    ownerScanMessage(data.configured ? "" : "Scanning is temporarily unavailable. Your collection is unaffected.",
      data.configured ? "" : "error");
  } catch (error) {
    // The scanner reads its own settings when it opens, so the button stays usable.
    ownerScanMessage(error.message, "error");
  }
}
window.ownerRecognitionEnter = ownerRecognitionEnter;
// 8 Dec 2026 (found by the scanner end-to-end test): deferred scripts run in order, but a network answer can be handled
// between them, so a page opened straight on /owner#scan could enter Scan before this file had run. Enter it now.
if (state.session?.access_token && state.access && byId("owner-view-scan")
    && !byId("owner-view-scan").classList.contains("hidden")) ownerRecognitionEnter();
