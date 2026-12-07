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
  // 7 Dec 2026: the live-speed check (30 stored scans at a seller's pace through the real reader).
  const speed = node("p", "founder-free-reader-speed", "Live-speed check: not loaded.");
  speed.setAttribute("role", "status");
  const runSpeed = node("button", "ghost-button", "Run live-speed check");
  runSpeed.type = "button";
  // 7 Dec 2026: one measurement export (a private zip the benchmark job wrote) by its key, saved as a file.
  const exportKey = node("input", "", "");
  exportKey.type = "text"; exportKey.placeholder = "Export key (…/exports/<64 hex>.zip)";
  exportKey.setAttribute("aria-label", "Export key"); exportKey.autocomplete = "off"; exportKey.spellcheck = false;
  const exportButton = node("button", "ghost-button", "Download export");
  exportButton.type = "button";
  const exportStatus = node("p", "muted founder-export-status", "");
  exportStatus.setAttribute("role", "status");
  panel.append(show, status, lines, speed, runSpeed, exportKey, exportButton, exportStatus);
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
  function speedLine(data) {
    const last = data?.last;
    if (!last) return data?.running ? "Live-speed check: running now (about 6 minutes)." : "Live-speed check: never run.";
    const when = last.started_at ? new Date(last.started_at).toLocaleString("en-GB", {timeZone: "Europe/London"}) : "unknown time";
    const p95 = typeof last.free_read_p95_ms === "number" ? `${(last.free_read_p95_ms / 1000).toFixed(1)} s` : "no reads";
    const errors = (last.scan_errors || 0) + (last.frame_errors || 0);
    const busy = (last.scan_busy || 0) + (last.frame_busy || 0);
    const reader = last.reader?.available ? ` Reader peak ${last.reader.rss_peak_mb} MB, ${last.reader.cpu_avg_vcpu} vCPU average.` : "";
    const secs = ms => typeof ms === "number" ? `${(ms / 1000).toFixed(1)} s` : "–";
    const limits = last.limits || {};
    return `Live-speed check, ${when}: ${last.passes ? "PASS" : "FAIL"}. Free read p95 ${p95} (limit ${secs(limits.free_read_p95_ms)}; ` +
      `reading only ${secs(last.ocr_p95_ms)}; paid read median ${secs(last.paid_read_p50_ms)}), ` +
      `pre-read frames p95 ${secs(last.frame_p95_ms)} (limit ${secs(limits.frame_p95_ms)}), ` +
      `${n(errors)} reader errors, ${n(busy)} refused as busy, right first ${n(last.right_first_paced)} of ${n(last.scans)}, ` +
      `number lock on ${n(last.locks_formed)} of ${n(last.scans)}.` +
      (last.breakdown ? ` Where the time goes (p95): reading ${secs(last.breakdown.ocr?.p95)}, picture downloads ` +
        `${secs(last.breakdown.picture_downloads?.p95)}, picture model ${secs(last.breakdown.picture_model?.p95)}, ` +
        `ORB ${secs(last.breakdown.orb?.p95)}, the rest ${secs(last.breakdown.rest?.p95)}.` : "") +
      reader + (last.passes ? "" : ` Why: ${(last.why || []).join("; ")}.`) + (data.running ? " Another run is in progress." : "");
  }
  async function loadSpeed() {
    try { speed.textContent = speedLine(await apiRequest("/api/v1/founder/recognition/free-reader-speed-check")); }
    catch (error) { speed.textContent = `Live-speed check: could not load (${error.message}).`; }
  }
  async function runSpeedCheck() {
    runSpeed.disabled = true;
    try {
      await apiRequest("/api/v1/founder/recognition/free-reader-speed-check", {method: "POST"});
      speed.textContent = "Live-speed check started: about 6 minutes. Show again later for the result.";
    } catch (error) { speed.textContent = `Live-speed check: ${error.message}`; }
    finally { runSpeed.disabled = false; }
  }
  const EXPORT_KEY = /^[A-Za-z0-9_-]{1,64}\/exports\/[0-9a-f]{64}\.zip$/;
  async function downloadExport() {
    const key = exportKey.value.trim();
    if (!EXPORT_KEY.test(key)) { exportStatus.textContent = "That is not an export key."; return; }
    const token = typeof state !== "undefined" ? state.session?.access_token : null;
    if (!token) { exportStatus.textContent = "Sign in again, then retry."; return; }
    exportButton.disabled = true; exportStatus.textContent = "Downloading…";
    try {
      const response = await fetch(`/api/v1/founder/exports/${key.split("/").map(encodeURIComponent).join("/")}`,
        {headers: {Authorization: `Bearer ${token}`}, cache: "no-store"});
      if (!response.ok) throw new Error(response.status === 404 ? "not found" : `refused (${response.status})`);
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = url; link.download = `export-${key.slice(-16, -4)}.zip`;
      document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      exportStatus.textContent = "Saved.";
    } catch (error) { exportStatus.textContent = `Could not download: ${error.message}`; }
    finally { exportButton.disabled = false; }
  }
  async function load() {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; show.disabled = true; status.textContent = "Loading…";
    try {
      const data = await apiRequest("/api/v1/founder/recognition/free-reader-health");
      if (mine !== epoch || !allowed) return;
      lines.replaceChildren(line("Today", data.today), line("Last 7 days", data.last_7_days));
      status.textContent = data.today?.live_note || "Read only.";
      await loadSpeed();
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
  runSpeed.addEventListener("click", runSpeedCheck);
  exportButton.addEventListener("click", downloadExport);
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
