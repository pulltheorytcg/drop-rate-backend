/* Founders page: free-reader health, today and the last 7 days (UK day), read only (7 Dec 2026).
   Loaded on request. The free reader runs in shadow: a free answer counts as right or wrong by tap only
   when it agrees with the paid reader. Values are text, never HTML. */
"use strict";
(() => {
  if (typeof apiRequest !== "function") return;
  const groups = () => document.querySelector("#business-content .founder-control-groups");
  const node = (tag, cls, text) => {
    const el = document.createElement(tag); el.className = cls;
    if (text) el.textContent = text;
    return el;
  };
  const panel = node("section", "founder-control-group");
  panel.setAttribute("aria-label", "Free reader health");
  panel.hidden = true;
  panel.append(node("h2", "", "Free reader health"),
    node("p", "muted", "How often the free card-number reader would have answered on its own, and how the seller's taps judged it. It runs in shadow: the paid reader still answers every scan."));
  const show = node("button", "ghost-button", "Show");
  show.type = "button";
  const status = node("p", "muted", "Today and the last 7 days, on the UK calendar.");
  status.setAttribute("role", "status");
  const lines = node("ul", "founder-free-reader-lines");
  panel.append(show, status, lines);
  let epoch = 0, busy = false, allowed = false;
  const n = value => Number.isInteger(value) ? value.toLocaleString("en-GB") : "0";
  function line(label, w) {
    if (!w) return node("li", "", `${label}: no data`);
    const rate = typeof w.free_right_rate === "number" ? ` (${Math.round(w.free_right_rate * 100)}% right)` : "";
    const causes = Object.entries(w.silence_causes || {}).sort((a, b) => b[1] - a[1]).slice(0, 3)
      .map(([cause, count]) => `${String(cause).replace(/_/g, " ").toLowerCase()} ${n(count)}`).join(", ");
    return node("li", "", `${label}: ${n(w.scans)} scans; free reader ran on ${n(w.shadow_ran)}, would have answered ${n(w.free_answered)}` +
      ` (by tap: ${n(w.free_right_by_tap)} right, ${n(w.free_wrong_by_tap)} wrong, ${n(w.free_not_judged)} not judged${rate});` +
      ` paid reader called ${n(w.paid_called)}, ${n(w.paid_fallback)} without a free answer; all taps ${n(w.tapped_right)} right, ${n(w.tapped_wrong)} wrong.` +
      (causes ? ` Silent most often: ${causes}.` : "") + (w.free_errors ? ` Reader errors: ${n(w.free_errors)}.` : ""));
  }
  async function load() {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; show.disabled = true; status.textContent = "Loading…";
    try {
      const data = await apiRequest("/api/v1/founder/recognition/free-reader-health");
      if (mine !== epoch || !allowed) return;
      lines.replaceChildren(line("Today", data.today), line("Last 7 days", data.last_7_days));
      status.textContent = data.today?.live_note || "Read only.";
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not load: ${error.message}`;
    } finally {
      if (mine === epoch) {busy = false; show.disabled = false;}
    }
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) {epoch += 1; busy = false; show.disabled = false; lines.replaceChildren(); status.textContent = "Today and the last 7 days, on the UK calendar.";}
  }
  show.addEventListener("click", load);
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
