/* One tap to set the finish of a card added as "Unknown" (7 Dec 2026, #1464).
   A library printing whose finish the library cannot tell becomes a catalogue card with variant
   "Unknown", which is never priced. The seller taps the finish their copy has; the server
   (POST /api/v1/inventory/{id}/finish, tcg.set_inventory_finish) moves the copy to that finish's card.
   Shown only for variant "Unknown", only the game's finishes; a refusal (409) is said plainly.
   Values are text, never HTML. */
"use strict";
window.DropRateFinishPick = Object.freeze({
  // The finishes each game has (the server checks the same list).
  finishes(game) {
    const text = String(game || "").toLowerCase();
    if (/pok[eé]mon/.test(text)) return ["Normal", "Holofoil", "Reverse Holofoil"];
    if (/one piece|dragon ball/.test(text)) return ["Normal", "Foil"];
    return [];
  },
  needed(item) {
    return String(item?.variant || "").trim() === "Unknown" && this.finishes(item?.game).length > 0;
  },
  /* A small block: the question, one button per finish, and a line for the result. ``request`` is the
     page's API call (it throws an Error whose message is the server's detail); ``onDone(finish)`` runs
     after a saved choice. */
  render(item, {request, onDone, className = "dr-finish-pick"} = {}) {
    const box = document.createElement("div");
    box.className = className;
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", "Choose this card's finish");
    const question = document.createElement("p");
    question.textContent = "Which finish is it? Choose one so this card can be priced.";
    const buttons = document.createElement("div");
    buttons.className = className + "-buttons";
    const result = document.createElement("p");
    result.className = className + "-result";
    result.setAttribute("role", "status");
    box.append(question, buttons, result);
    for (const finish of this.finishes(item?.game)) {
      const choice = document.createElement("button");
      choice.type = "button";
      choice.textContent = finish;
      choice.dataset.finish = finish;
      choice.addEventListener("click", async () => {
        buttons.querySelectorAll("button").forEach(element => { element.disabled = true; });
        result.textContent = "Saving…";
        try {
          await request("/api/v1/inventory/" + encodeURIComponent(item.inventory_id || item.id) + "/finish",
            {method: "POST", body: JSON.stringify({finish})});
          result.textContent = "Finish saved: " + finish + ".";
          buttons.replaceChildren();
          question.textContent = "";
          if (onDone) await onDone(finish);
        } catch (error) {
          result.textContent = error?.message || "The finish could not be saved. Try again.";
          buttons.querySelectorAll("button").forEach(element => { element.disabled = false; });
        }
      });
      buttons.append(choice);
    }
    return box;
  },
});
