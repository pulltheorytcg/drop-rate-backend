/* Founders page: the scanner's picture indexes (20 Dec 2026, R7c live part 1 on screen).
   Check reads each game's library picture count beside the reader's index (GET, read only). Build sends every game's
   picture list to the reader (POST, needs TCG_R7C_READER_INDEXES). Build is offered only after a check that shows the
   switch on, the reader reachable, nothing queued or building, and at least one game not READY. Values are text,
   never HTML. */
"use strict";
(() => {
  if (typeof apiRequest !== "function") return;
  const PATH = "/api/v1/founder/recognition/reader-indexes";
  const groups = () => document.querySelector("#business-content .founder-control-groups");
  const node = (tag, cls, text) => {
    const el = document.createElement(tag); el.className = cls;
    if (text) el.textContent = text;
    return el;
  };
  const panel = node("section", "founder-control-group");
  panel.setAttribute("aria-label", "Scanner picture indexes");
  panel.hidden = true;
  panel.append(node("h2", "", "Scanner picture indexes"),
    node("p", "muted", "The free scanner's own recipe needs one picture index per game on the reader. Build them once, and again after the card library changes."));
  const check = node("button", "ghost-button", "Check");
  check.type = "button";
  const build = node("button", "ghost-button", "Build picture indexes");
  build.type = "button"; build.disabled = true;
  const status = node("p", "muted", "Not checked yet.");
  status.setAttribute("role", "status");
  const lines = node("ul", "founder-reader-index-lines");
  panel.append(check, build, status, lines);
  let epoch = 0, busy = false, allowed = false;
  const n = value => Number.isInteger(value) ? value.toLocaleString("en-GB") : "–";
  const WORDS = {READY: "ready", STALE: "out of date", QUEUED: "queued", BUILDING: "building", FAILED: "failed",
                 MISSING: "not built"};
  function render(data) {
    const games = Object.entries(data.games || {});
    lines.replaceChildren(...games.map(([game, g]) => node("li", "",
      `${String(game).replace(/_/g, " ")}: ${WORDS[g.state] || String(g.state || "unknown").toLowerCase()}, ` +
      `${n(g.library_pictures)} library pictures` +
      (Number.isInteger(g.rows) ? `, ${n(g.rows)} in the index` : "") +
      (g.missing ? `, ${n(g.missing)} could not be fetched` : "") +
      (g.restored ? ", restored after a restart" : ""))));
    const working = games.some(([, g]) => g.state === "QUEUED" || g.state === "BUILDING");
    const readerOk = data.reader === "OK";
    build.disabled = !(data.enabled === true && readerOk && !working && !data.all_ready && games.length > 0);
    status.textContent = !readerOk ? `The reader did not answer (${String(data.reader || "unknown").replace(/_/g, " ").toLowerCase()}).`
      : data.all_ready ? "Every game's index is ready."
      : working ? "Building. Check again in a few minutes."
      : data.enabled !== true ? "Building is switched off (TCG_R7C_READER_INDEXES)."
      : "Not every game is ready. Build picture indexes to start.";
  }
  async function run(method) {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; check.disabled = true; build.disabled = true;
    status.textContent = method === "POST" ? "Sending the picture lists…" : "Checking…";
    try {
      if (method === "POST") {
        await apiRequest(PATH, {method: "POST"});
        if (mine !== epoch || !allowed) return;
      }
      const data = await apiRequest(PATH);
      if (mine !== epoch || !allowed) return;
      render(data);
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not ${method === "POST" ? "start the build" : "check"}: ${error.message}`;
    } finally {
      if (mine === epoch) {busy = false; check.disabled = false;}
    }
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) {
      epoch += 1; busy = false; check.disabled = false; build.disabled = true;
      lines.replaceChildren(); status.textContent = "Not checked yet.";
    }
  }
  check.addEventListener("click", () => run("GET"));
  build.addEventListener("click", () => run("POST"));
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
