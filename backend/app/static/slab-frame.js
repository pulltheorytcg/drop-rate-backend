/* 21 Dec 2026 (owner decision: "it should show up as the slab"): a graded card with no real photo of its slab is
   DRAWN as a slab inside the app: the card's own picture in a drawn case, with the grader and grade on a plain label,
   marked "Illustration".
   - It is page furniture (DOM and CSS), never an image file: nothing here can be saved as media, sent to a listing or
     mistaken for a photo. No grader's logo, colours or label layout are copied.
   - The server decides when a slab is drawn (slab_display.py, TCG_SLAB_ILLUSTRATION_ENABLED) and supplies the grader
     and grade; nothing here decides a grade or a value.
   - Synchronous and never throws: on anything unexpected the picture is left exactly as it was.
     DropRateSlabFrame.frame(node, info)   a new framed element holding node
     DropRateSlabFrame.dress(host, info)   frames host's own contents in place (host keeps its size and classes)
     DropRateSlabFrame.undress(host)       puts them back
     DropRateSlabFrame.choices(item, options)   "See it graded" on a raw card's page (grade_choices from the server) */
"use strict";
(function () {
  const NOTE = "Illustration";
  const GRADERS = /^[A-Z]{2,8}$/, GRADE = /^[A-Z0-9. ]{1,24}$/;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function clean(info) {
    const grader = String(info?.grader ?? info?.grading_company ?? "").trim().toUpperCase();
    const grade = String(info?.grade ?? "").trim().toUpperCase().replace(/\s+/g, " ");
    if (!GRADERS.test(grader) || !GRADE.test(grade)) return null;
    return {grader, grade, name: String(info?.name ?? "").trim().slice(0, 80)};
  }

  function label(info) {
    return `${info.grader} ${info.grade} · illustration, not a photo of this slab`;
  }

  function frame(picture, info) {
    try {
      const details = clean(info);
      if (!details || !(picture instanceof Node)) return picture;
      const box = el("div", "dr-slab-frame");
      box.dataset.grader = details.grader; box.dataset.grade = details.grade;
      if (details.grade.length > 3) box.dataset.longGrade = "true";
      box.title = label(details);
      const strip = el("div", "dr-slab-label");
      strip.append(el("span", "dr-slab-grader", details.grader), el("span", "dr-slab-name", details.name),
        el("strong", "dr-slab-grade", details.grade));
      const pane = el("div", "dr-slab-window");
      pane.append(picture);
      box.append(strip, pane, el("small", "dr-slab-note", NOTE));
      return box;
    } catch (_) {
      return picture;
    }
  }

  function dress(host, info) {
    try {
      const details = clean(info);
      if (!details || !(host instanceof Element)) return false;
      undress(host);
      const art = el("div", "dr-slab-art");
      art.append(...host.childNodes);
      host.append(frame(art, details));
      host.classList.add("dr-slab-host");
      host.dataset.slabIllustration = `${details.grader} ${details.grade}`;
      return true;
    } catch (_) {
      return false;
    }
  }

  function undress(host) {
    try {
      const box = host?.querySelector?.(":scope > .dr-slab-frame"), art = box?.querySelector(":scope > .dr-slab-window > .dr-slab-art");
      if (!box || !art) return false;
      box.replaceWith(...art.childNodes);
      host.classList.remove("dr-slab-host");
      delete host.dataset.slabIllustration;
      return true;
    } catch (_) {
      return false;
    }
  }

  /* A raw card's page: Raw and each tracked grade with its value. Choosing one calls options.pick(choice) so the page
     can show the card that way. A view only: nothing is saved and the copy stays raw. null when there is nothing. */
  function choices(item, options = {}) {
    try {
      const offered = item?.grade_choices;
      const list = Array.isArray(offered?.choices) ? offered.choices.filter(choice => choice && typeof choice.key === "string"
        && typeof choice.label === "string") : [];
      if (offered?.view_only !== true || list.length < 2 || list[0].key !== "RAW") return null;
      const money = typeof options.money === "function" ? options.money : minor => "£" + (minor / 100).toFixed(2);
      const section = el("section", "dr-grade-choices");
      section.append(el("h4", "", "See it graded"));
      const row = el("div", "dr-grade-choice-row"); row.setAttribute("role", "group"); row.setAttribute("aria-label", "Show this card as");
      const shown = el("p", "dr-grade-choice-shown"); shown.setAttribute("role", "status");
      const buttons = [];
      const select = choice => {
        buttons.forEach(([button, own]) => button.setAttribute("aria-pressed", String(own === choice)));
        const priced = Number.isSafeInteger(choice.value_minor) && choice.value_minor > 0;
        shown.textContent = choice.key === "RAW" ? ""
          : `Shown as ${choice.label}: ${priced ? money(choice.value_minor) : "no slab price yet"}. `
            + "A view only: this copy is still recorded as ungraded.";
        section.dataset.shown = choice.key;
        if (typeof options.pick === "function") options.pick(choice);
      };
      for (const choice of list) {
        const button = el("button", "dr-grade-choice"); button.type = "button"; button.dataset.gradeChoice = choice.key;
        const priced = Number.isSafeInteger(choice.value_minor) && choice.value_minor > 0;
        button.append(el("span", "dr-grade-choice-name", choice.label),
          el("span", "dr-grade-choice-value", priced ? money(choice.value_minor) : choice.key === "RAW" ? "No value yet" : "No slab price yet"));
        if (!priced && typeof choice.reason === "string") button.title = choice.reason;
        button.setAttribute("aria-pressed", String(choice.key === "RAW"));
        button.addEventListener("click", () => select(choice));
        buttons.push([button, choice]); row.append(button);
      }
      section.dataset.shown = "RAW";
      section.append(row, shown);
      return section;
    } catch (_) {
      return null;
    }
  }

  window.DropRateSlabFrame = Object.freeze({frame, dress, undress, choices, NOTE});
})();
