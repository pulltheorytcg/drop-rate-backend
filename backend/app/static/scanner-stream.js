/* Package 24-D part 3: the scan's answer as it becomes known, and plain
   wording when the recognition service has reached a limit.

   POST /api/v1/recognition/resolve-stream sends one JSON line per stage:
     reading     what was read from the photo
     suggestion  the first candidate, shown at once as "Looks like … · checking…"
     final       the run: exactly what /api/v1/recognition/resolve returns

   The suggestion is display only (scanner-instant.js draws it on a tile that
   cannot be opened). The result, and everything that can be selected or
   added, comes from the final line alone.

   scanner-flow.js works without this file, and with it whenever the stream is
   missing, switched off, refused or cut: the older single request is used and
   the server returns the same stored run for the same photo. */
window.DropRateScanStream = (() => {
  const STREAM_PATH = "/api/v1/recognition/resolve-stream";
  const QUOTA = "VISION_QUOTA_EXHAUSTED", RATE = "VISION_RATE_LIMITED";
  const PAUSED_MESSAGE = "Scanning is paused: our recognition service has reached its limit. Your photo is saved; try again shortly.";
  const BUSY_MESSAGE = "Scanning is busy right now. Your photo is saved; try again in a moment.";
  const IN_PROGRESS_WAIT_MS = 1500, IN_PROGRESS_TRIES = 8;
  let unavailable = false;

  const text = value => String(value == null ? "" : value).trim();
  const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
  const fail = (message, status) => { const error = new Error(message); if (status) error.status = status; return error; };
  const aborted = signal => Boolean(signal && signal.aborted);

  /* What the seller reads when a scan failed for a provider limit; null for
     any other failure (the scanner then keeps its own wording). */
  const failure = run => {
    const code = text(run && run.error_code);
    return code === QUOTA ? PAUSED_MESSAGE : code === RATE ? BUSY_MESSAGE : null;
  };
  /* The recognition service's quota is used up: reading the same photo again
     at once cannot help, so the scanner does not do it by itself. */
  const paused = run => text(run && run.error_code) === QUOTA;

  /* The suggestion as the strip shows it. It has a picture of its own when
     the server knows one; otherwise the instant guess's picture is kept when
     both name the same card. Anything not marked "still checking" is dropped. */
  const provisional = (quick, earlier) => {
    if (!quick || quick.confirmed !== false || quick.state !== "QUICK_MATCH_CHECKING") return null;
    const instant = window.DropRateScanInstant;
    if (instant && !instant.usable(quick)) return null;
    const own = /^https:\/\//i.test(text(quick.image_url)) ? text(quick.image_url) : "";
    const asCandidate = {catalogue_id: quick.catalogue_id, provider: quick.reference && quick.reference.provider,
      provider_id: quick.reference && quick.reference.provider_id, candidate_snapshot: quick.candidate_snapshot || {}};
    const borrowed = !own && earlier && instant && instant.same(earlier, asCandidate) ? instant.picture(earlier) : "";
    return {...quick, image_url: own || borrowed || null};
  };

  const lines = async function* (response) {
    const reader = response.body && typeof response.body.getReader === "function" ? response.body.getReader() : null;
    if (!reader) {              // no streaming in this browser: the whole answer at once
      for (const line of (await response.text()).split("\n")) if (line.trim()) yield line;
      return;
    }
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const {done, value} = await reader.read();
      if (value) buffer += decoder.decode(value, {stream: true});
      let cut;
      while ((cut = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, cut); buffer = buffer.slice(cut + 1);
        if (line.trim()) yield line;
      }
      if (done) { if (buffer.trim()) yield buffer; return; }
    }
  };

  /* The stream stopped before its final line. The scan itself carries on at
     the server; asking again returns its stored run, or "in progress" until
     it is stored. */
  const recover = async ({fallback, signal, wait}) => {
    for (let attempt = 0; ; attempt++) {
      try { return await fallback(); }
      catch (error) {
        if (!error || error.status !== 409 || attempt >= IN_PROGRESS_TRIES - 1 || aborted(signal)) throw error;
        await wait(IN_PROGRESS_WAIT_MS);
        if (aborted(signal)) throw error;
      }
    }
  };

  /* Resolves with the same object /recognition/resolve returns.
       body        the request body (object)
       token       the seller's access token
       fallback    () => Promise of the /resolve answer (the scanner's own request)
       onReading, onSuggestion   optional; never required for the result */
  const resolve = async ({body, token, signal, fallback, onReading, onSuggestion, fetcher, wait = pause}) => {
    const send = fetcher || (typeof window.fetch === "function" ? window.fetch.bind(window) : null);
    if (unavailable || !send) return fallback();
    let response;
    try {
      response = await send(STREAM_PATH, {method: "POST", signal, cache: "no-store",
        headers: {"Content-Type": "application/json", Accept: "application/x-ndjson", Authorization: "Bearer " + token},
        body: JSON.stringify(body)});
    } catch (error) {
      if (aborted(signal)) throw error;
      return fallback();          // could not connect: nothing was started
    }
    if (response.status === 404 || response.status === 405 || response.status === 501) {
      unavailable = true;         // not deployed or switched off: do not ask again on this page
      return fallback();
    }
    if (response.status === 429) {
      // Too many scans at once: nothing was read. The scanner waits and sends again.
      let detail = "";
      try { detail = text((await response.json()).detail); } catch (error) { /* keep the default */ }
      throw fail(detail || "Too many scans are being read at once. This one will start in a moment.", 429);
    }
    // Any other refusal happened before anything was read: the ordinary
    // request reports it in the scanner's usual words (and renews a session).
    if (!response.ok) return fallback();

    let reported = null;          // a final line that says the scan failed
    try {
      for await (const line of lines(response)) {
        let event;
        try { event = JSON.parse(line); } catch (error) { continue; }
        if (event.event === "reading") { if (onReading) try { onReading(event); } catch (error) { /* display only */ } }
        else if (event.event === "suggestion") { if (onSuggestion) try { onSuggestion(event.quick_match); } catch (error) { /* display only */ } }
        else if (event.event === "final") {
          if (event.result && typeof event.result === "object" && event.ok !== false) return event.result;
          reported = fail(text(event.reason) || "We could not finish checking this photo. Nothing was added. Retry this photo.");
          break;
        }
      }
    } catch (error) {
      if (aborted(signal)) throw error;
      // The connection was cut mid-answer: recovered below.
    }
    if (reported) throw reported;
    if (aborted(signal)) { const error = fail("Recognition timed out. Retry this photo."); error.name = "AbortError"; throw error; }
    return recover({fallback, signal, wait});
  };

  return {resolve, failure, paused, provisional, PAUSED_MESSAGE, BUSY_MESSAGE,
    reset: () => { unavailable = false; }, available: () => !unavailable};
})();
