"use strict";
/* One display formatter for card names and subtitles (video review 4 Dec
   2026, item E). Internal codes reached sellers: a card-library row's
   provider id shown as its variant ("428031:BT31-077.png",
   "kayou-t4-w8:nrz08-se-001-naruto-uzumaki"), a checklist "(Duplicate)" note,
   a repeated collector number in legacy names ("Monkey.D.Luffy (109)",
   "Sabo - OP04-083 (Reprint)"), lowercase source rarity ("mythic") and the
   placeholder language "Unknown". Display only: identity fields are never
   changed, so matching and pricing are unaffected. */
window.DropRateDisplay = Object.freeze({
  // Provider ids look like file names, "set:number" keys or slug paths.
  providerCode(value) {
    const text = String(value || "").trim();
    return Boolean(text) && (/\.(png|jpe?g|webp)$/i.test(text) || /^[a-z0-9][a-z0-9-]*:[a-z0-9-]+/i.test(text)
      || /^[A-Z]{1,5}[0-9]{0,3}-[0-9]{2,4}(_[pr][0-9]+)?$/.test(text));
  },
  name(row) {
    let text = String(row?.name || "").trim().replace(/^\(Duplicate\)\s*/i, "");
    const number = String(row?.card_number || "").trim().toUpperCase();
    if (number) {
      const escaped = number.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      // "Sabo - OP04-083 (Reprint)" -> "Sabo (Reprint)"
      text = text.replace(new RegExp("\\s+-\\s+" + escaped + "(?=\\s*\\(|$)", "i"), "");
      // "Monkey.D.Luffy (109)" -> "Monkey.D.Luffy" when 109 ends the card number
      const tail = number.match(/([0-9]+)$/);
      if (tail) text = text.replace(new RegExp("\\s*\\((" + tail[1] + "|" + String(Number(tail[1])) + ")\\)$"), "");
    }
    return text || String(row?.name || "");
  },
  // Phone test 7 Dec 2026: a One Piece library id names the printing kind: "_p2" a parallel, "_r1" a reprint.
  printingLabel(value) {
    const match = String(value || "").trim().match(/_([pr])([0-9]+)$/);
    if (!match) return "";
    const kind = match[1] === "p" ? "Parallel" : "Reprint";
    return Number(match[2]) > 1 ? kind + " " + match[2] : kind;
  },
  variant(row) {
    const value = String(row?.variant || "").trim();
    if (!value || row?.source_kind === "REFERENCE" || this.providerCode(value)) return "";
    return value;
  },
  rarity(value) {
    const text = String(value || "").trim();
    return text && text === text.toLowerCase() ? text.charAt(0).toUpperCase() + text.slice(1) : text;
  },
  language(value) {
    const text = String(value || "").trim();
    return /^unknown$/i.test(text) ? "" : text;
  },
});
