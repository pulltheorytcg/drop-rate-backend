/* Founders page: held copies whose finish is "Unknown" (7 Dec 2026). They never price until the
   finish is set. One tap per copy calls POST /api/v1/inventory/{id}/finish with one of the game's
   own finishes; the server refuses a copy for sale or on a channel. Loaded on request. Values are
   text, never HTML. */
"use strict";
(() => {
  if (typeof apiRequest !== "function") return;
  const groups = () => document.querySelector("#business-content .founder-control-groups");
  const node = (tag, cls, text) => {
    const el = document.createElement(tag); el.className = cls;
    if (text) el.textContent = text;
    return el;
  };
  const httpsUrl = value => typeof value === "string" && /^https:\/\//.test(value) ? value : null;
  const panel = node("section", "founder-control-group");
  panel.setAttribute("aria-label", "Cards with an unknown finish");
  panel.hidden = true;
  panel.append(node("h2", "", "Cards with an unknown finish"),
    node("p", "muted", "These copies get no price until their finish is known. Tap the finish that matches the card. A copy for sale or listed cannot change: take it off sale first."));
  const show = node("button", "ghost-button", "Show");
  show.type = "button";
  const status = node("p", "muted", "Nothing changes until you tap a finish.");
  status.setAttribute("role", "status");
  const lines = node("ul", "founder-finish-pick-lines");
  panel.append(show, status, lines);
  let epoch = 0, busy = false, allowed = false, left = 0;
  function picture(url, alt) {
    const src = httpsUrl(url);
    if (!src) return node("span", "founder-pick-picture muted", "No picture");
    const img = document.createElement("img");
    img.className = "founder-pick-picture"; img.src = src; img.alt = alt; img.loading = "lazy";
    img.referrerPolicy = "no-referrer";
    return img;
  }
  async function choose(li, item, finish) {
    if (!allowed || li.dataset.busy === "1") return;
    const mine = epoch;
    li.dataset.busy = "1";
    for (const button of li.querySelectorAll("button")) button.disabled = true;
    const result = li.querySelector(".founder-finish-result");
    result.textContent = "Saving…";
    try {
      const data = await apiRequest(`/api/v1/inventory/${encodeURIComponent(item.inventory_id)}/finish`,
        {method: "POST", body: JSON.stringify({finish})});
      if (mine !== epoch || !allowed) return;
      if (data.finish === finish) {
        result.textContent = `Saved: ${finish}`;
        li.classList.add("answered");
        left = Math.max(0, left - 1); status.textContent = `${left} copy(ies) left.`;
      } else {
        result.textContent = "Not saved: the server did not confirm the finish.";
      }
    } catch (error) {
      if (mine === epoch && allowed) result.textContent = `Not saved: ${error.message}`;
    } finally {
      if (mine === epoch) {
        li.dataset.busy = "";
        if (!li.classList.contains("answered")) for (const button of li.querySelectorAll("button")) button.disabled = false;
      }
    }
  }
  function line(item) {
    const li = node("li", "");
    const title = [item.name, item.card_number, item.set_name, item.language].filter(Boolean).join(" · ");
    const head = node("div", "founder-finish-head");
    head.append(picture(item.image_url, `Library picture: ${title}`), node("span", "", title));
    li.append(head);
    if (item.listed) {
      li.append(node("p", "muted", "For sale or listed: take it off sale before choosing the finish."));
      return li;
    }
    const choices = node("div", "founder-finish-choices");
    for (const finish of item.finishes || []) {
      const button = node("button", "ghost-button", finish);
      button.type = "button";
      button.addEventListener("click", () => choose(li, item, finish));
      choices.append(button);
    }
    li.append(choices, node("p", "muted founder-finish-result"));
    return li;
  }
  async function load() {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; show.disabled = true; status.textContent = "Loading…";
    try {
      const data = await apiRequest("/api/v1/founder/library/finish-pick");
      if (mine !== epoch || !allowed) return;
      const items = (data.items || []).filter(item => item && item.inventory_id);
      lines.replaceChildren(...items.map(line));
      left = items.filter(item => !item.listed).length;
      status.textContent = items.length ? `${items.length} copy(ies) with an unknown finish. Nothing has changed yet.`
        : "No copies have an unknown finish.";
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not load: ${error.message}`;
    } finally {
      if (mine === epoch) {busy = false; show.disabled = false;}
    }
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) {epoch += 1; busy = false; show.disabled = false; lines.replaceChildren(); status.textContent = "Nothing changes until you tap a finish.";}
  }
  show.addEventListener("click", load);
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
