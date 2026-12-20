/* Founder tools live inside Settings; personal journeys use the Seller Hub itself. */
"use strict";
(() => {
  const panel = document.getElementById("owner-view-founders");
  const settings = document.getElementById("owner-view-settings");
  if (!panel || !settings || !window.DropRateWorkspace) return;
  const {icon} = window.DropRateWorkspace;
  const node = (tag, cls, text) => {
    const el = document.createElement(tag); el.className = cls;
    if (text) el.textContent = text;
    return el;
  };
  const entry = node("button", "founder-settings-entry");
  entry.type = "button"; entry.hidden = true;
  entry.setAttribute("aria-controls", "owner-view-founders");
  const entryCopy = node("span", "founder-entry-copy");
  entryCopy.append(node("small", "founder-kicker", "FOUNDERS ONLY"), node("strong", "", "Founders dashboard"),
    node("span", "", "Manage stock, sellers, finance and business settings."));
  entry.append(icon("accounts"), entryCopy, icon("arrow"));
  entry.addEventListener("click", () => activateOwnerView("founders"));
  const backToTools = settings.querySelector(".workspace-back");
  if (backToTools) backToTools.after(entry); else settings.prepend(entry);

  const back = node("button", "workspace-back", "Settings"); back.type = "button";
  back.prepend(icon("back")); back.addEventListener("click", () => {activateOwnerView("settings"); entry.focus();});
  panel.prepend(back);
  const heading = panel.querySelector(".business-heading");
  heading.querySelector("h1").replaceChildren("Founders ", node("em", "", "dashboard."));
  heading.querySelector("p:last-child").textContent = "Everything you need to run Drop Rate. One shared workspace.";
  panel.setAttribute("aria-label", "Founders dashboard");

  const groups = [
    ["Stock & reviews", [
      ["inventory", "Stock management", "Edit costs, condition, location and purchase lots.", "collection"],
      ["verification", "Identity reviews", "Check exact matches and resolve card identities.", "verification"],
      ["media", "Photos & condition", "Review physical copies and prepare listing photos.", "media"],
      ["dashboard", "Action required", "Work through missing information and outstanding reviews.", "reports"],
    ]],
    ["Finance & operations", [
      ["reports", "Reports & settlements", "Review revenue, costs, fees and sale allocations.", "reports"],
      ["balance", "Payout management", "Review balances, requests and payout history.", "balance"],
      ["sales", "Sales performance", "Inspect sales and proceeds by date.", "sales"],
      ["settings", "Business settings", "Manage Shopify, eBay, seller invitations and pricing.", "settings"],
    ]],
  ];
  const tools = node("section", "founder-control-groups");
  tools.setAttribute("aria-label", "Founder controls");
  for (const [title, items] of groups) {
    const group = node("section", "founder-control-group");
    group.append(node("h2", "", title));
    const grid = node("div", "founder-control-grid");
    for (const [view, label, description, symbol] of items) {
      const link = node("a", "founder-control-card"); link.href = `/founders#${view}`;
      const mark = node("span", "founder-control-icon"); mark.append(icon(symbol));
      const copy = node("span", "founder-control-copy");
      copy.append(node("strong", "", label), node("small", "", description));
      link.append(mark, copy, icon("arrow")); grid.append(link);
    }
    group.append(grid); tools.append(group);
  }
  document.getElementById("business-content").append(tools);
  const coveragePanel = node("section", "founder-control-group");
  coveragePanel.setAttribute("aria-label", "Catalogue and pricing coverage");
  coveragePanel.append(node("h2", "", "Catalogue & pricing"));
  const coverageStatus = node("p", "muted", "Check catalogue imports, price evidence and missing artwork.");
  coverageStatus.setAttribute("role", "status");
  const coverageDetails = node("div", "founder-coverage-details");
  const coverageButton = node("button", "ghost-button", "Check coverage");
  coverageButton.type = "button";
  coveragePanel.append(coverageStatus, coverageDetails, coverageButton);
  tools.append(coveragePanel);

  // Real source review is five exact published printings at a time, 25/game.
  // Never automatically publishes, approves, downloads to R2 or changes prices.
  const artworkPanel = node("section", "founder-control-group");
  artworkPanel.setAttribute("aria-label", "Three-game artwork source review");
  artworkPanel.append(node("h2", "", "Official artwork review"),
    node("p", "muted", "Inspect real Yu-Gi-Oh!, Lorcana and Magic images against the exact card printing. Review only; not published."));
  const artControls = node("div", "founder-coverage-actions");
  const artGame = document.createElement("select");
  artGame.setAttribute("aria-label", "Artwork game");
  artGame.className = "owner-select";
  for(const [value,label] of [["YUGIOH","Yu-Gi-Oh!"],["DISNEY_LORCANA","Disney Lorcana"],
                              ["MAGIC_THE_GATHERING","Magic: The Gathering"]]){
    const option=document.createElement("option");option.value=value;option.textContent=label;artGame.add(option);
  }
  const artRun = node("button", "ghost-button", "Review 5 printings");
  const artNext = node("button", "ghost-button", "Next 5");
  artRun.type=artNext.type="button";
  const artStatus=node("p","muted","Select a game to check its first five printings.");
  artStatus.setAttribute("role","status");
  const artResults=node("div","founder-artwork-review-list");
  artControls.append(artGame,artRun,artNext);
  artworkPanel.append(artControls,artStatus,artResults);
  tools.append(artworkPanel);
  let artOffset=0,artEpoch=0,artBusy=false;
  async function reviewArtwork(offset=0){
    if(entry.hidden||artBusy)return;
    artBusy=true;artRun.disabled=artNext.disabled=true;
    const generation=++artEpoch,source=artGame.value;
    artStatus.textContent="Checking actual source images and file integrity…";
    try{
      const url="/api/v1/artwork/pilot/"+encodeURIComponent(source)+"?limit=5&offset="+offset+"&verify_bytes=true";
      const data=await apiRequest(url);
      if(generation!==artEpoch||entry.hidden||artGame.value!==source)return;
      const frag=document.createDocumentFragment();
      for(const rec of data.records||[]){
        const item=node("div","founder-artwork-review-card");
        const title=node("strong","",(rec.set_id||"Unknown set")+" · "+(rec.card_number||"Unknown number"));
        const detail=node("p","muted",(rec.status||"UNAVAILABLE").replace(/_/g," "));
        const approved=node("p","muted",rec.image_byte_verified
          ? "Image bytes verified · "+rec.image_dimensions.width+" × "+rec.image_dimensions.height+" · "+rec.image_size_bytes.toLocaleString("en-GB")+" bytes"
          : "Image bytes not verified or source image unavailable");
        item.append(title,detail,approved);
        if(typeof rec.candidate_image_url==="string"&&/^https:\/\//.test(rec.candidate_image_url)){
          const link=node("a","founder-control-card","Inspect source image");
          link.href=rec.candidate_image_url;link.target="_blank";link.rel="noopener noreferrer";
          item.append(link);
        }
        item.append(node("small","muted","Not approved for storefront publishing."));
        frag.append(item);
      }
      artResults.replaceChildren(frag);
      artOffset=offset;
      artStatus.textContent=data.game+": checked "+data.requested+" printings; found "+data.candidate_count+" candidates and verified "+data.byte_verified_count+" images. Batch "+(Math.floor(offset/5)+1)+" of 5.";
      artNext.disabled=offset>=20;
    }catch(error){
      if(generation===artEpoch&&!entry.hidden)
        artStatus.textContent="Artwork preview unavailable: "+error.message;
    }finally{
      if(generation===artEpoch){artBusy=false;artRun.disabled=false;if(artOffset<20)artNext.disabled=false;}
    }
  }
  artRun.addEventListener("click",()=>{artOffset=0;reviewArtwork(0);});
  artNext.addEventListener("click",()=>reviewArtwork(Math.min(20,artOffset+5)));
  artGame.addEventListener("change",()=>{artEpoch++;artOffset=0;artResults.replaceChildren();
    artStatus.textContent="Select Review 5 printings to inspect the exact image sources.";artNext.disabled=false;artBusy=false;artRun.disabled=false;});
  // Owner decision 5 Dec 2026: a PSA/ACE slab's own grader photo is its first listing picture.
  // Check is a dry run; Apply saves the photos of matching slabs only and publishes nothing.
  const slabPanel = node("section", "founder-control-group");
  slabPanel.setAttribute("aria-label", "Slab grader photos");
  slabPanel.append(node("h2", "", "Slab grader photos"),
    node("p", "muted", "Use each PSA or ACE slab's own grader photo as its first listing picture. Check first: nothing changes until you apply, and nothing is published."));
  const slabControls = node("div", "founder-coverage-actions");
  const slabCheck = node("button", "ghost-button", "Check");
  const slabApply = node("button", "ghost-button", "Apply to matches");
  slabCheck.type = slabApply.type = "button"; slabApply.disabled = true;
  slabControls.append(slabCheck, slabApply);
  const slabStatus = node("p", "muted", "Check every slab against its grader's record.");
  slabStatus.setAttribute("role", "status");
  const slabResults = node("div", "founder-slab-grader-results");
  // An in-page confirm: the browser's own confirm() is suppressed in some embedded browsers.
  const slabConfirm = node("div", "founder-coverage-actions founder-slab-grader-confirm");
  slabConfirm.hidden = true;
  slabConfirm.setAttribute("role", "group");
  slabConfirm.setAttribute("aria-label", "Confirm applying grader photos");
  const slabConfirmText = node("p", "");
  const slabYes = node("button", "ghost-button", "Yes, apply");
  const slabNo = node("button", "ghost-button", "Cancel");
  slabYes.type = slabNo.type = "button";
  slabConfirm.append(slabConfirmText, slabYes, slabNo);
  slabPanel.append(slabControls, slabConfirm, slabStatus, slabResults);
  tools.append(slabPanel);
  let slabEpoch = 0, slabBusy = false, slabMatches = 0;
  const SLAB_OUTCOMES = {MATCH: "Matches", RECORD_IS_ANOTHER_CARD: "Record is another card", NO_RECORD: "No record found",
    NOT_CHECKED_NO_PSA_TOKEN: "Not checked (PSA token not set)", MATCH_NO_IMAGE: "Matches, no grader photo",
    PSA_AUTH_FAILED: "PSA refused the API token", PSA_RATE_LIMITED: "PSA daily limit reached",
    PSA_INVALID_REQUEST: "PSA says the request is invalid", PSA_UNAVAILABLE: "PSA unavailable",
    PSA_INVALID_RESPONSE: "PSA answer could not be read"};
  function slabTable(items) {
    const table = document.createElement("table"); table.className = "founder-slab-grader-table";
    const head = table.createTHead().insertRow();
    for (const label of ["Grader", "Cert", "Card", "Outcome", "Sides", "Existing rows", "Result"]) {
      const cell = document.createElement("th"); cell.scope = "col"; cell.textContent = label; head.append(cell);
    }
    const body = table.createTBody();
    for (const item of items) {
      const row = body.insertRow();
      const errors = Array.isArray(item.errors) ? item.errors.filter(Boolean) : [];
      const result = item.saved === undefined ? ""
        : `${item.saved} saved · ${(item.prepared || []).join(", ") || "—"}` + (errors.length ? ` · ${errors.join("; ")}` : "");
      for (const value of [item.grader, item.certificate, item.card_name, SLAB_OUTCOMES[item.outcome] || item.outcome,
        (item.images || []).join(", ") || "—", String(item.existing_grader_rows ?? 0), result]) {
        row.insertCell().textContent = value == null ? "" : String(value);
      }
    }
    return table;
  }
  function askSlabApply() {
    if (entry.hidden || slabBusy || !slabMatches) return;
    const noun = slabMatches === 1 ? "slab" : "slabs";
    slabConfirmText.textContent = `Apply to ${slabMatches} ${noun}? The grader photo becomes the first listing picture. Nothing is published; the next listing sync picks the pictures up.`;
    slabConfirm.hidden = false; slabApply.disabled = true; slabYes.focus();
  }
  function closeSlabConfirm() {
    slabConfirm.hidden = true; slabApply.disabled = slabBusy || slabMatches === 0;
  }
  async function runSlabs(apply) {
    if (entry.hidden || slabBusy) return;
    if (apply && !slabMatches) return;
    slabConfirm.hidden = true;
    const epoch = ++slabEpoch;
    slabBusy = true; slabCheck.disabled = slabApply.disabled = true;
    slabStatus.textContent = apply ? "Saving the grader photos…" : "Checking each slab against its grader's record…";
    try {
      const data = await apiRequest("/api/v1/founder/slab-grader-photos/backfill" + (apply ? "?apply=true" : ""), {method: "POST"});
      if (epoch !== slabEpoch || entry.hidden) return;
      const items = Array.isArray(data.items) ? data.items : [];
      slabResults.replaceChildren(slabTable(items));
      slabMatches = apply ? 0 : items.filter(item => item.outcome === "MATCH" && (item.images || []).length).length;
      slabStatus.textContent = apply
        ? `Applied: ${items.filter(item => item.saved).length} slab(s) saved. Nothing was published; the next listing sync uses them.`
        : `Checked ${items.length} slab(s): ${slabMatches} match with a grader photo. Nothing has changed.`;
    } catch (error) {
      if (epoch === slabEpoch && !entry.hidden) {slabMatches = 0; slabStatus.textContent = `Could not ${apply ? "apply" : "check"}: ${error.message}`;}
    } finally {
      if (epoch === slabEpoch) {slabBusy = false; slabCheck.disabled = false; slabApply.disabled = slabMatches === 0;}
    }
  }
  function clearSlabs() {
    slabEpoch += 1; slabBusy = false; slabMatches = 0; slabResults.replaceChildren(); slabConfirm.hidden = true;
    slabCheck.disabled = false; slabApply.disabled = true;
    slabStatus.textContent = "Check every slab against its grader's record.";
  }
  slabCheck.addEventListener("click", () => runSlabs(false));
  slabApply.addEventListener("click", askSlabApply);
  slabYes.addEventListener("click", () => runSlabs(true));
  slabNo.addEventListener("click", () => {closeSlabConfirm(); slabApply.focus();});
  // Owner one-tap language answers (6 Dec 2026): stock cards whose language our own records cannot
  // settle. One tap answers one card: a printing (its language is set and that printing linked) or a
  // language alone. Each tap saves that card only; nothing is published and no price is used to choose.
  const langPanel = node("section", "founder-control-group");
  langPanel.setAttribute("aria-label", "Card language answers");
  langPanel.append(node("h2", "", "Card language answers"),
    node("p", "muted", "Stock cards with no recorded language. Tap the printing that matches the card in your hand, or just its language. Each tap saves that card only."));
  const langLoad = node("button", "ghost-button", "Show cards");
  langLoad.type = "button";
  const langStatus = node("p", "muted", "Show the cards waiting for a language.");
  langStatus.setAttribute("role", "status");
  const langList = node("div", "founder-language-list");
  langPanel.append(langLoad, langStatus, langList);
  tools.append(langPanel);
  let langEpoch = 0, langBusy = false, langLeft = 0;
  const LANG_REASONS = {LANGUAGE_SET_MEANWHILE: "already answered", PRINTING_LINKED_MEANWHILE: "that printing was linked to another card meanwhile",
    NOT_LANGUAGE_UNKNOWN_OR_ALREADY_LINKED: "already answered", NOT_A_PRINTING_QUESTION: "already answered", NOT_A_CANDIDATE: "that printing is no longer a match",
    DUPLICATE_OF_ANOTHER_ROW: "another card already takes that printing", PRINTING_LINKED_TO_ANOTHER_ROW: "another card already takes that printing",
    PRINTING_LINKED_UNDER_A_FINISH: "that printing is linked under a finish", NO_CATALOGUE_PROFILE: "this card needs a catalogue profile first",
    PROFILE_SYSTEM_MISMATCH: "this card is filed under another game"};
  const LANG_ONLY = ["English", "Japanese", "Chinese", "Korean"];
  const httpsUrl = value => typeof value === "string" && /^https:\/\//.test(value) ? value : null;
  function langPicture(url, alt) {
    const src = httpsUrl(url);
    if (!src) return node("span", "founder-language-picture muted", "No picture");
    const img = document.createElement("img");
    img.className = "founder-language-picture"; img.src = src; img.alt = alt; img.loading = "lazy";
    img.referrerPolicy = "no-referrer";
    return img;
  }
  async function answerCard(card, row, body, label, route = "language-answer") {
    if (entry.hidden || card.dataset.busy === "1") return;
    const epoch = langEpoch;
    card.dataset.busy = "1";
    for (const button of card.querySelectorAll("button")) button.disabled = true;
    const result = card.querySelector(".founder-language-result");
    result.textContent = "Saving…";
    try {
      const data = await apiRequest(`/api/v1/founder/catalogue/library-links/${route}`,
        {method: "POST", body: JSON.stringify({catalogue_id: row.catalogue_id, ...body})});
      if (epoch !== langEpoch || entry.hidden) return;
      if (data.status === "LANGUAGE_SET_AND_LINKED" || data.status === "LANGUAGE_SET" || data.status === "LINKED") {
        result.textContent = data.status === "LANGUAGE_SET" ? `Saved: ${data.language} (no printing linked)` : `Saved: ${label}`;
        card.classList.add("answered");
        if (route === "language-answer") {
          langLeft = Math.max(0, langLeft - 1); langStatus.textContent = `${langLeft} card(s) left to answer.`;
        }
        return;
      }
      result.textContent = `Not saved: ${LANG_REASONS[data.reason] || String(data.reason || data.status || "unknown").replace(/_/g, " ").toLowerCase()}.`;
    } catch (error) {
      if (epoch === langEpoch && !entry.hidden) result.textContent = `Not saved: ${error.message}`;
    } finally {
      if (epoch === langEpoch) {
        card.dataset.busy = "";
        if (!card.classList.contains("answered")) for (const button of card.querySelectorAll("button")) button.disabled = false;
      }
    }
  }
  function langCard(row) {
    const card = node("article", "founder-language-card");
    const title = [row.name, row.card_number].filter(Boolean).join(" · ") || "Unnamed card";
    const head = node("div", "founder-language-head");
    const copy = node("div", "");
    copy.append(node("strong", "", title), node("small", "muted", [row.game, row.shopify_title].filter(Boolean).join(" · ")));
    head.append(langPicture(row.shopify_image_url, `Shop picture of ${title}`), copy);
    card.append(head);
    const suggestion = row.suggestion && row.suggestion.language;
    const byLanguage = row.candidates_by_language || {};
    for (const language of Object.keys(byLanguage)) {
      for (const candidate of byLanguage[language] || []) {
        const label = [language, candidate.set_name, candidate.rarity].filter(Boolean).join(" · ");
        const button = node("button", "ghost-button founder-language-choice");
        button.type = "button";
        button.append(langPicture(candidate.image_url, `Library picture: ${label}`), node("span", "founder-language-label", label));
        if (suggestion === language) {
          button.classList.add("suggested");
          button.append(node("small", "muted", " (from the shop title, unconfirmed)"));
        }
        button.addEventListener("click", () => answerCard(card, row,
          {language, provider: candidate.provider, provider_id: candidate.provider_id}, label));
        card.append(button);
      }
    }
    const only = node("div", "founder-coverage-actions");
    only.append(node("small", "muted", "No printing fits? Language only:"));
    for (const language of LANG_ONLY) {
      const button = node("button", "ghost-button", language); button.type = "button";
      button.addEventListener("click", () => answerCard(card, row, {language}, language));
      only.append(button);
    }
    card.append(only, node("p", "muted founder-language-result"));
    return card;
  }
  async function loadLanguages() {
    if (entry.hidden || langBusy) return;
    const epoch = ++langEpoch;
    langBusy = true; langLoad.disabled = true;
    langStatus.textContent = "Loading the cards waiting for a language…";
    try {
      const data = await apiRequest("/api/v1/founder/catalogue/library-links/language-report");
      if (epoch !== langEpoch || entry.hidden) return;
      const rows = (Array.isArray(data.for_the_owner) ? data.for_the_owner : []).filter(row => row && row.catalogue_id);
      const list = document.createDocumentFragment();
      for (const row of rows) list.append(langCard(row));
      langList.replaceChildren(list);
      langLeft = rows.length;
      langStatus.textContent = rows.length ? `${rows.length} card(s) to answer. Nothing has changed yet.`
        : "No cards are waiting for a language.";
    } catch (error) {
      if (epoch === langEpoch && !entry.hidden) langStatus.textContent = `Could not load the cards: ${error.message}`;
    } finally {
      if (epoch === langEpoch) {langBusy = false; langLoad.disabled = false;}
    }
  }
  function clearLanguages() {
    langEpoch += 1; langBusy = false; langLeft = 0; langList.replaceChildren(); langLoad.disabled = false;
    langStatus.textContent = "Show the cards waiting for a language.";
    printEpoch += 1; printBusy = false; printList.replaceChildren(); printLoad.disabled = false;
    printStatus.textContent = "Cards whose language is known but whose printing needs picking.";
  }
  langLoad.addEventListener("click", loadLanguages);
  // Second section: cards with a language but no single matching printing. Choices are the library
  // printings at the card's own number in its own language; one tap links one.
  const printLoad = node("button", "ghost-button", "Show printing questions");
  printLoad.type = "button";
  const printStatus = node("p", "muted", "Cards whose language is known but whose printing needs picking.");
  printStatus.setAttribute("role", "status");
  const printList = node("div", "founder-language-list");
  langPanel.append(node("h3", "", "Which printing?"), printLoad, printStatus, printList);
  let printEpoch = 0, printBusy = false;
  function printCard(row) {
    const card = node("article", "founder-language-card");
    const title = [row.name, row.card_number].filter(Boolean).join(" · ") || "Unnamed card";
    const head = node("div", "founder-language-head");
    const copy = node("div", "");
    copy.append(node("strong", "", title), node("small", "muted",
      [row.game, row.language, row.set_name, row.rarity, row.shopify_title].filter(Boolean).join(" · ")));
    head.append(langPicture(row.shopify_image_url, `Shop picture of ${title}`), copy);
    card.append(head);
    for (const candidate of row.candidates || []) {
      const label = [candidate.name, candidate.card_number, candidate.set_name, candidate.rarity].filter(Boolean).join(" · ");
      const button = node("button", "ghost-button founder-language-choice");
      button.type = "button";
      button.append(langPicture(candidate.image_url, `Library picture: ${label}`), node("span", "founder-language-label", label));
      if (candidate.exact_match) {button.classList.add("suggested"); button.append(node("small", "muted", " (name, set and rarity match)"));}
      if (candidate.by_name) button.append(node("small", "muted", " (matched by name: this card has no number)"));
      button.addEventListener("click", () => answerCard(card, row,
        {provider: candidate.provider, provider_id: candidate.provider_id}, label, "printing-answer"));
      card.append(button);
    }
    card.append(node("p", "muted founder-language-result"));
    return card;
  }
  async function loadPrintings() {
    if (entry.hidden || printBusy) return;
    const epoch = ++printEpoch;
    printBusy = true; printLoad.disabled = true;
    printStatus.textContent = "Loading the cards whose printing needs picking…";
    try {
      const data = await apiRequest("/api/v1/founder/catalogue/library-links/printing-report");
      if (epoch !== printEpoch || entry.hidden) return;
      const rows = (Array.isArray(data.rows) ? data.rows : []).filter(row => row && row.catalogue_id);
      const list = document.createDocumentFragment();
      for (const row of rows) list.append(printCard(row));
      // Cards with no library printing at their number (a missing printing or a mistyped number,
      // such as a promo recorded as "P"): listed so they are seen; nothing to tap until it is fixed.
      const missingRows = (Array.isArray(data.missing) ? data.missing : []).filter(row => row && row.catalogue_id);
      if (missingRows.length) {
        const box = node("section", "founder-language-card");
        box.append(node("strong", "", "No library printing at this number yet"));
        const items = node("ul", "founder-language-missing");
        for (const row of missingRows) {
          items.append(node("li", "", [row.name, row.card_number ? `number ${row.card_number}` : "no number",
            row.set_name, row.language, row.game].filter(Boolean).join(" · ")));
        }
        box.append(items);
        list.append(box);
      }
      printList.replaceChildren(list);
      const missing = Number.isInteger(data.no_library_printing) ? data.no_library_printing : 0;
      printStatus.textContent = `${rows.length} card(s) to pick. ${missing} more have no library printing at their number yet. Nothing has changed.`;
    } catch (error) {
      if (epoch === printEpoch && !entry.hidden) printStatus.textContent = `Could not load the cards: ${error.message}`;
    } finally {
      if (epoch === printEpoch) {printBusy = false; printLoad.disabled = false;}
    }
  }
  printLoad.addEventListener("click", loadPrintings);
  // Handover item 5 (6 Dec 2026): One Piece DON!! cards from CardTrader into the card library.
  // Check is a dry run; Add saves library rows only, after an in-page confirm.
  const donPanel = node("section", "founder-control-group");
  donPanel.setAttribute("aria-label", "DON!! cards from CardTrader");
  donPanel.append(node("h2", "", "DON!! cards"),
    node("p", "muted", "Add One Piece DON!! cards and their pictures from CardTrader to the card library, so DON!! scans can match. Check first: nothing changes until you add."));
  const donControls = node("div", "founder-coverage-actions");
  const donCheck = node("button", "ghost-button", "Check");
  const donAdd = node("button", "ghost-button", "Add to library");
  donCheck.type = donAdd.type = "button"; donAdd.disabled = true;
  donControls.append(donCheck, donAdd);
  const donConfirm = node("div", "founder-coverage-actions");
  donConfirm.hidden = true;
  donConfirm.setAttribute("role", "group");
  donConfirm.setAttribute("aria-label", "Confirm adding DON!! cards");
  const donConfirmText = node("p", "");
  const donYes = node("button", "ghost-button", "Yes, add");
  const donNo = node("button", "ghost-button", "Cancel");
  donYes.type = donNo.type = "button";
  donConfirm.append(donConfirmText, donYes, donNo);
  const donStatus = node("p", "muted", "Check CardTrader's DON!! cards against the library.");
  donStatus.setAttribute("role", "status");
  const donResults = node("div", "founder-don-results");
  donPanel.append(donControls, donConfirm, donStatus, donResults);
  tools.append(donPanel);
  let donEpoch = 0, donBusy = false, donNew = 0, donTotal = 0;
  function donTable(sets) {
    const table = document.createElement("table"); table.className = "founder-slab-grader-table";
    const head = table.createTHead().insertRow();
    for (const label of ["Set", "Language", "DON!! cards", "Already in library", "New", "With picture"]) {
      const cell = document.createElement("th"); cell.scope = "col"; cell.textContent = label; head.append(cell);
    }
    const body = table.createTBody();
    for (const set of sets) {
      const row = body.insertRow();
      for (const value of [set.set, set.language, set.don_cards, set.already_in_library, set.new, set.with_picture]) {
        row.insertCell().textContent = value == null ? "" : String(value);
      }
    }
    return table;
  }
  async function runDon(apply) {
    if (entry.hidden || donBusy) return;
    const epoch = ++donEpoch;
    donBusy = true; donCheck.disabled = donAdd.disabled = true; donConfirm.hidden = true;
    donStatus.textContent = apply ? "Adding DON!! cards to the library…" : "Reading CardTrader's One Piece sets (about a minute)…";
    try {
      const data = apply
        ? await apiRequest("/api/v1/founder/library/don-cards/apply", {method: "POST",
            headers: {"Content-Type": "application/json"}, body: JSON.stringify({confirm: "ADD_DON_CARDS"})})
        : await apiRequest("/api/v1/founder/library/don-cards/report");
      if (epoch !== donEpoch || entry.hidden) return;
      donResults.replaceChildren(donTable(Array.isArray(data.per_set) ? data.per_set : []));
      if (apply) {
        donNew = 0; donTotal = 0;
        donStatus.textContent = `Added: ${data.added ?? 0} new DON!! card(s); ${data.now_in_library ?? 0} now in the library. Nothing was published.`;
      } else {
        donNew = Number(data.new) || 0; donTotal = Number(data.don_cards) || 0;
        donStatus.textContent = `CardTrader has ${donTotal} DON!! card(s) in ${data.sets ?? 0} set(s); ${data.already_in_library ?? 0} already in the library, ${donNew} new. Nothing has changed.`;
      }
    } catch (error) {
      if (epoch === donEpoch && !entry.hidden) {donTotal = 0; donStatus.textContent = `Could not ${apply ? "add" : "check"}: ${error.message}`;}
    } finally {
      if (epoch === donEpoch) {donBusy = false; donCheck.disabled = false; donAdd.disabled = donTotal === 0;}
    }
  }
  function clearDon() {
    donEpoch += 1; donBusy = false; donNew = 0; donTotal = 0; donResults.replaceChildren(); donConfirm.hidden = true;
    donCheck.disabled = false; donAdd.disabled = true; donStatus.textContent = "Check CardTrader's DON!! cards against the library.";
  }
  donCheck.addEventListener("click", () => runDon(false));
  donAdd.addEventListener("click", () => {
    if (entry.hidden || donBusy || !donTotal) return;
    donConfirmText.textContent = `Add ${donTotal} DON!! card(s) (${donNew} new) to the card library? Library rows only; nothing is published.`;
    donConfirm.hidden = false; donAdd.disabled = true; donYes.focus();
  });
  donYes.addEventListener("click", () => runDon(true));
  donNo.addEventListener("click", () => {donConfirm.hidden = true; donAdd.disabled = donTotal === 0; donAdd.focus();});
  let coverageEpoch = 0, coverageLoaded = false, coveragePending = false;
  const count = value => Number.isInteger(value) ? value.toLocaleString("en-GB") : "Not measured";
  async function loadCoverage() {
    if (entry.hidden || coveragePending) return;
    const epoch = coverageEpoch;
    coveragePending = true; coverageButton.disabled = true;
    coverageStatus.textContent = "Checking catalogue and price evidence…";
    try {
      const data = await apiRequest("/api/v1/catalogue-browser/coverage");
      if (epoch !== coverageEpoch || entry.hidden) return;
      const catalogue = data.catalogue, prices = data.summary?.physical_cards;
      if (!catalogue || !prices || !data.automatic_price_refresh) throw new Error("Coverage report is incomplete.");
      const details = document.createDocumentFragment();
      details.append(node("p", "", `${count(catalogue.stored_physical_tcg_references)} stored TCG printing/finish references. These are catalogue entries, including future releases, not owned stock.`));
      const sources = node("ul", "");
      for (const source of catalogue.published_sources || []) {
        if (source.category !== "TCG") continue;
        sources.append(node("li", "", `${source.game}: ${count(source.stored_references)} references · product details imported; pricing and artwork feeds pending.`));
      }
      for (const source of catalogue.unpublished_tcg_games || []) sources.append(node("li", "", `${source.game}: catalogue not yet imported.`));
      details.append(sources);
      details.append(node("p", "", `Original card catalogue: ${count(prices.priced)} of ${count(prices.total)} have current source price references. This includes market guides; it does not measure exact market-value coverage across all games.`));
      const artwork = catalogue.sql_physical_artwork;
      details.append(node("p", "", `Original card artwork: ${count(artwork?.with_url)} image links; ${count(artwork?.missing_url)} missing. Link counts do not verify that images load. Slabs require the physical item's slab photo.`));
      const refresh = data.automatic_price_refresh;
      const message = refresh.status === "PAUSED"
        ? "Automatic bulk price refresh is paused by the database capacity safeguard. Existing evidence can expire while refresh is paused."
        : "Database capacity permits automatic refresh. Provider availability and successful refreshes still need verification.";
      details.append(node("p", "", message));
      coverageDetails.replaceChildren(details);
      coverageStatus.textContent = `Checked ${new Date(data.observed_at).toLocaleString("en-GB")}.`;
      coverageLoaded = true;
    } catch (error) {
      if (epoch === coverageEpoch && !entry.hidden) coverageStatus.textContent = `Could not check coverage: ${error.message}`;
    } finally {
      if (epoch === coverageEpoch) {coveragePending = false; coverageButton.disabled = false;}
    }
  }
  function clearCoverage() {
    coverageEpoch += 1; coverageLoaded = false; coveragePending = false;
    coverageButton.disabled = false; coverageDetails.replaceChildren();
    coverageStatus.textContent = "Check catalogue imports, price evidence and missing artwork.";
  }
  coverageButton.addEventListener("click", loadCoverage);
  document.addEventListener("owner-view-changed", event => {
    if (event.detail.view === "founders" && !coverageLoaded) loadCoverage();
  });
  document.addEventListener("hub:access-verified", event => {
    entry.hidden = event.detail.access.business_allowed !== true;
    if (entry.hidden) {clearCoverage(); clearSlabs(); clearDon(); clearLanguages();}
  });
  document.addEventListener("hub:founder-access", event => {
    entry.hidden = !event.detail.allowed;
    if (entry.hidden) {clearCoverage(); clearSlabs(); clearDon(); clearLanguages();}
    if (!event.detail.allowed && !panel.classList.contains("hidden")) activateOwnerView("settings", false);
  });
  window.addEventListener("hub-session-cleared", () => {entry.hidden = true; clearCoverage(); clearSlabs(); clearDon(); clearLanguages(); artEpoch++; artOffset=0; artResults.replaceChildren(); artStatus.textContent="Sign in to review artwork."; panel.classList.add("hidden");});
  // 20 Dec 2026: founder access can be announced before this script has built the card area: deferred scripts run
  // one after another and the access check can answer in between (seen in CI: every separate founder card missing).
  // Those cards add themselves only on that announcement, so it is said once more now that the area exists.
  const content = document.getElementById("business-content");
  if (content && !content.hidden) document.dispatchEvent(new CustomEvent("hub:founder-access", {detail: {allowed: true}}));
})();

