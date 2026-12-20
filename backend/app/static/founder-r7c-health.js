/* Founders page: R7c shadow health (12 Dec 2026, R7c live part 4), read only, loaded on request.
   The free scanner's own recipe runs silently after founder and test scans; this card compares its card with the
   seller's confirmed card: agreed / answered, the Wilson 95% interval, the branches, the game vote, silences, every
   wrong, and the gate line (lower bound at 98% or more). Values are text, never HTML. */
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
  panel.setAttribute("aria-label", "R7c shadow health");
  panel.hidden = true;
  panel.append(node("h2", "", "Free scanner R7c (shadow)"),
    node("p", "muted", "How often the free scanner's own recipe names the card the seller confirmed. It runs silently after founder and test scans; nothing is shown to sellers."));
  const show = node("button", "ghost-button", "Show");
  show.type = "button";
  const status = node("p", "muted", "Since the shadow started.");
  status.setAttribute("role", "status");
  const gate = node("p", "founder-r7c-gate", "");
  const lines = node("ul", "founder-r7c-lines");
  const wrongTitle = node("h3", "", "Wrongs");
  const wrongs = node("ul", "founder-r7c-wrongs");
  wrongTitle.hidden = true;
  panel.append(show, status, gate, lines, wrongTitle, wrongs);
  let epoch = 0, busy = false, allowed = false;
  const n = value => Number.isInteger(value) ? value.toLocaleString("en-GB") : "0";
  const pct = value => typeof value === "number" ? `${(value * 100).toFixed(1)}%` : "–";
  const interval = t => Array.isArray(t?.wilson95) ? ` (95%: ${pct(t.wilson95[0])}–${pct(t.wilson95[1])})` : "";
  const tallyText = (label, t) => !t || !t.answered ? `${label}: none answered yet`
    : `${label}: ${n(t.agreed)} of ${n(t.answered)} agreed, ${n(t.wrong)} wrong${interval(t)}`;
  function render(data) {
    const g = data.gate || {};
    const lower = data.overall?.wilson95?.[0];
    gate.textContent = g.meets
      ? `Gate met: the lower bound ${pct(lower)} is at least ${pct(g.lower_bound_at_least)}.`
      : `Gate not met yet: lower bound ${typeof lower === "number" ? pct(lower) : "–"}, needs ${pct(g.lower_bound_at_least)}. ` +
        `With ${n(data.overall?.wrong)} wrong that takes ${n(g.answered_needed_with_wrongs_so_far)} answered ` +
        `(0 wrong: ${n(g.answered_needed?.[0])}, 1: ${n(g.answered_needed?.[1])}, 2: ${n(g.answered_needed?.[2])}).`;
    const items = [
      node("li", "", `${n(data.shadowed)} scans shadowed, ${n(data.confirmed)} with a confirmed card` +
        (data.shadow_errors ? `, ${n(data.shadow_errors)} shadow errors` : "") + "."),
      node("li", "", tallyText("All answers", data.overall)),
      node("li", "", tallyText("Today's free reader first", data.by_branch?.today)),
      node("li", "", tallyText("R7c fill-in", data.by_branch?.r7c)),
    ];
    if (data.by_account?.seller?.answered) {
      items.push(node("li", "", tallyText("Founder and test accounts", data.by_account.listed)),
        node("li", "", tallyText("Other seller accounts", data.by_account.seller)));
    }
    for (const [by, t] of Object.entries(data.r7c_by_game_vote || {})) {
      items.push(node("li", "", tallyText(`R7c, game by ${String(by).replace(/_/g, " ")}`, t)));
    }
    const silent = Object.entries(data.silent || {}).map(([why, count]) => `${String(why).replace(/_/g, " ").toLowerCase()} ${n(count)}`);
    if (silent.length) items.push(node("li", "", `Silent on confirmed scans: ${silent.join(", ")}.`));
    lines.replaceChildren(...items);
    const list = (data.wrongs || []).map(w => node("li", "",
      `${String(w.at || "").slice(0, 10)} ${w.run || ""} (${w.branch === "today" ? "today first" : "R7c"}` +
      `${w.game_by ? `, game by ${w.game_by}` : ""}): said ${w.shadow?.number || "?"} ${w.shadow?.name || ""}, ` +
      `confirmed ${w.confirmed?.number || "?"} ${w.confirmed?.name || ""}`.trim() + "."));
    wrongs.replaceChildren(...list);
    wrongTitle.hidden = list.length === 0;
    status.textContent = data.scope === "FOUNDER_ACCOUNTS_ONLY"
      ? `Since ${data.since}. Your own accounts only until the health migration is applied.`
      : `Since ${data.since}. Every shadowed account. Read only.`;
  }
  async function load() {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; show.disabled = true; status.textContent = "Loading…";
    try {
      const data = await apiRequest("/api/v1/founder/recognition/r7c-shadow-health");
      if (mine !== epoch || !allowed) return;
      render(data);
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not load: ${error.message}`;
    } finally {
      if (mine === epoch) {busy = false; show.disabled = false;}
    }
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) {
      epoch += 1; busy = false; show.disabled = false;
      lines.replaceChildren(); wrongs.replaceChildren(); wrongTitle.hidden = true; gate.textContent = "";
      status.textContent = "Since the shadow started.";
    }
  }
  show.addEventListener("click", load);
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
