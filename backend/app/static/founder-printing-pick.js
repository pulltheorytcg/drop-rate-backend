/* Founders page: held cards that need a person to pick the exact printing (7 Dec 2026).
   Loaded on request. A card with no printing link (or a possible duplicate) shows each candidate
   printing with its library picture; one tap links it (POST /api/v1/founder/library/printing-pick).
   A printing already another card's is shown but cannot be picked: cards are never merged here.
   Values are text, never HTML. */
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
  panel.setAttribute("aria-label", "Needs a printing pick");
  panel.hidden = true;
  panel.append(node("h2", "", "Needs a printing pick"),
    node("p", "muted", "Held cards that get no price until someone picks the exact printing. Tap the printing that matches the card; a printing already another card's cannot be picked."));
  const show = node("button", "ghost-button", "Show");
  show.type = "button";
  const status = node("p", "muted", "Nothing changes until you tap a printing.");
  status.setAttribute("role", "status");
  const lines = node("ul", "founder-printing-pick-lines");
  panel.append(show, status, lines);
  let epoch = 0, busy = false, allowed = false;
  const PICKABLE = new Set(["NO_PRINTING_LINK", "POSSIBLE_DUPLICATE"]);
  function text(item) {
    const options = (item.printings || []).map(p => `${p.printing} (${p.set_name})`).join(", ");
    if (item.reason === "POSSIBLE_DUPLICATE") {
      return `${item.name} ${item.card_number} · ${item.set_name} · ${item.language}: possible duplicate catalogue card; ` +
        `its printing ${item.linked_printing} is already another card's. ${item.held} held. Check before picking; cards are never merged here.`;
    }
    if (item.reason === "NO_PRINTING_LINK") {
      return `${item.name} ${item.card_number || "no number"} · ${item.set_name} · ${item.language}: no printing link; ` +
        `${item.held} held. ${(item.printings || []).length ? "Pick the printing:" : "No printing of this number in the library."}`;
    }
    if (item.reason === "LISTED_KEEPS_PRINTING_CODE") {
      const listed = (item.listed_on || []).join(", ") || "a channel";
      return `${item.name} ${item.card_number} · ${item.set_name} · ${item.language}: listed on ${listed}; ` +
        `still shows the printing code ${item.linked_printing}. ${item.held} held. Pick its finish once the listing allows it.`;
    }
    return `${item.name} ${item.card_number} · ${item.set_name} · ${item.language}: linked to ${item.linked_printing}; ` +
      `${item.held} held. Choose from: ${options || "no other printings listed"}.`;
  }
  function picture(url, alt) {
    const src = httpsUrl(url);
    if (!src) return node("span", "founder-pick-picture muted", "No picture");
    const img = document.createElement("img");
    img.className = "founder-pick-picture"; img.src = src; img.alt = alt; img.loading = "lazy";
    img.referrerPolicy = "no-referrer";
    return img;
  }
  async function pick(li, item, printing, label) {
    if (!allowed || li.dataset.busy === "1") return;
    const mine = epoch;
    li.dataset.busy = "1";
    for (const button of li.querySelectorAll("button")) button.disabled = true;
    const result = li.querySelector(".founder-pick-result");
    result.textContent = "Saving…";
    try {
      const data = await apiRequest("/api/v1/founder/library/printing-pick", {method: "POST",
        body: JSON.stringify({catalogue_id: item.catalogue_id, provider: printing.provider, provider_id: printing.printing})});
      if (mine !== epoch || !allowed) return;
      result.textContent = data.status === "LINKED" ? `Linked: ${label}` : `Not saved: ${String(data.status || "unknown")}`;
      if (data.status === "LINKED") li.classList.add("answered");
    } catch (error) {
      if (mine === epoch && allowed) result.textContent = `Not saved: ${error.message}`;
    } finally {
      if (mine === epoch) {
        li.dataset.busy = "";
        if (!li.classList.contains("answered")) {
          for (const button of li.querySelectorAll("button")) button.disabled = button.dataset.taken === "1";
        }
      }
    }
  }
  function line(item) {
    const li = node("li", "");
    li.append(node("p", "founder-pick-text", text(item)));
    if (PICKABLE.has(item.reason) && (item.printings || []).length) {
      const choices = node("div", "founder-pick-choices");
      for (const printing of item.printings) {
        const label = [printing.printing, printing.set_name, printing.rarity].filter(Boolean).join(" · ");
        const button = node("button", "ghost-button founder-pick-choice");
        button.type = "button";
        button.append(picture(printing.image_url, `Library picture: ${label}`), node("span", "", label));
        if (printing.taken) {
          button.disabled = true; button.dataset.taken = "1";
          button.append(node("small", "muted", " (already another card's)"));
        } else {
          button.addEventListener("click", () => pick(li, item, printing, label));
        }
        choices.append(button);
      }
      li.append(choices, node("p", "muted founder-pick-result"));
    }
    return li;
  }
  async function load() {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; show.disabled = true; status.textContent = "Loading…";
    try {
      const data = await apiRequest("/api/v1/founder/library/needs-printing-pick");
      if (mine !== epoch || !allowed) return;
      lines.replaceChildren(...(data.items || []).map(line));
      status.textContent = data.count ? `${data.count} card(s) need a printing pick.` : "Nothing needs a printing pick.";
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not load: ${error.message}`;
    } finally {
      if (mine === epoch) {busy = false; show.disabled = false;}
    }
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) {epoch += 1; busy = false; show.disabled = false; lines.replaceChildren(); status.textContent = "Nothing changes until you tap a printing.";}
  }
  show.addEventListener("click", load);
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
