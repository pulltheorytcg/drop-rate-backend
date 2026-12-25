/* Founders page: daily social posts waiting for approval (docs/SOCIAL_POST_RECORD.md).
   Loaded only while TCG_SOCIAL_POSTS_ENABLED is on (the server adds this file to the owner page).
   A list of posts by date with their state; opening one shows, for each place it goes, the picture or
   video exactly as hosted, the caption, title and alt text, then the evidence and the things to check.
   Approve or Reject sends the hash of the snapshot on screen; if the post changed, nothing is recorded
   and the screen says so. Values are text, never HTML; only https media and http(s) links are used. */
"use strict";
(() => {
  if (typeof apiRequest !== "function") return;
  const API = "/api/v1/social/posts";
  const groups = () => document.querySelector("#business-content .founder-control-groups");
  const node = (tag, cls, text) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined && text !== null && text !== "") el.textContent = String(text);
    return el;
  };
  const button = (cls, text) => { const b = node("button", cls, text); b.type = "button"; return b; };
  const TYPES = {
    new_in_stock: "New in stock", weekly_movers: "Weekly movers", chase_card_spotlight: "Chase card spotlight",
    release_radar: "Release radar", collector_know_how: "Collector know-how",
    community_question: "Community question", behind_the_scenes: "Behind the scenes",
  };
  const TARGETS = {
    instagram_feed: "Instagram feed picture", instagram_reel: "Instagram Reel",
    youtube_short: "YouTube Short", tiktok_draft: "TikTok draft (you post it in the TikTok app)",
  };
  const STATES = {WAITING: "Waiting for you", APPROVED: "Approved", REJECTED: "Rejected"};
  const ORIGINS = {own_data: "Our own data", web_research: "Web research", supplied: "Supplied by us"};
  const RIGHTS = {reference_only: "reference only", owned: "ours", licensed: "licensed", unknown: "not known"};
  const label = (map, value) => map[value] || String(value || "").replace(/_/g, " ");
  const day = value => {
    const parsed = /^\d{4}-\d{2}-\d{2}$/.test(String(value)) ? new Date(`${value}T12:00:00Z`) : null;
    return parsed && !Number.isNaN(parsed.getTime())
      ? parsed.toLocaleDateString("en-GB", {weekday: "short", day: "numeric", month: "short", year: "numeric", timeZone: "UTC"})
      : String(value || "");
  };
  const when = value => {
    const parsed = new Date(String(value || ""));
    return Number.isNaN(parsed.getTime()) ? "" : parsed.toLocaleString("en-GB", {
      day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", timeZone: "Europe/London"});
  };
  const safeUrl = (value, schemes) => {
    try { const url = new URL(String(value)); return schemes.includes(url.protocol) ? url.href : null; }
    catch (_error) { return null; }
  };
  const link = (href, text) => {
    const safe = safeUrl(href, ["https:", "http:"]);
    if (!safe) return node("span", "", text);
    const a = node("a", "social-post-link", text);
    a.href = safe; a.target = "_blank"; a.rel = "noopener noreferrer";
    return a;
  };
  const pill = state => node("span", `social-post-state is-${String(state || "WAITING").toLowerCase()}`, label(STATES, state));

  const panel = node("section", "founder-control-group social-posts");
  panel.setAttribute("aria-label", "Social posts");
  panel.hidden = true;
  const show = button("ghost-button", "Show posts");
  const status = node("p", "muted", "Nothing is published until you approve it.");
  status.setAttribute("role", "status");
  const list = node("ul", "social-post-list");
  const detail = node("div", "social-post-detail");
  detail.hidden = true;
  panel.append(node("h2", "", "Social posts"),
    node("p", "muted", "Each day's post waits here. Check the pictures, words and sources, then approve or reject it."),
    show, status, list, detail);

  let epoch = 0, busy = false, allowed = false, current = null;

  function renderList(posts) {
    detail.hidden = true; detail.replaceChildren(); list.hidden = false; current = null;
    if (!posts.length) { list.replaceChildren(); status.textContent = "No posts yet."; return; }
    const waiting = posts.filter(p => p.state === "WAITING").length;
    status.textContent = waiting ? `${waiting} waiting for you.` : "Nothing waiting for you.";
    list.replaceChildren(...posts.map(post => {
      const item = node("li", "social-post-item");
      const open = button("social-post-open", "");
      open.dataset.postId = String(post.id);
      const top = node("span", "social-post-line");
      top.append(node("strong", "", day(post.post_date)), pill(post.state));
      const version = Number(post.revision) > 1 ? ` · version ${post.revision}` : "";
      open.append(top, node("span", "social-post-topic", post.topic || ""),
        node("span", "muted social-post-meta", `${label(TYPES, post.post_type)}${version}`));
      open.addEventListener("click", () => openPost(post.id));
      item.append(open);
      return item;
    }));
  }

  function mediaBlock(media) {
    const box = node("div", "social-post-media");
    const src = safeUrl(media && media.url, ["https:"]);
    if (!src) { box.append(node("p", "social-post-warning", "This file has no https address and cannot be shown.")); return box; }
    let el;
    if (media.kind === "video") {
      el = document.createElement("video");
      el.controls = true; el.playsInline = true; el.preload = "metadata";
      el.setAttribute("playsinline", "");
    } else {
      el = document.createElement("img");
      el.alt = "";   // the alt text is shown in full below, as it will be published
      el.decoding = "async";
    }
    el.className = "social-post-file";
    el.src = src;
    el.addEventListener("error", () => {
      if (!box.querySelector(".social-post-warning")) {
        box.prepend(node("p", "social-post-warning", "The file could not be shown here. Open it to check it."));
      }
    });
    const size = Number(media.byte_count) > 0 ? `, ${(Number(media.byte_count) / 1048576).toFixed(1)} MB` : "";
    const length = Number(media.duration_ms) > 0 ? `, ${(Number(media.duration_ms) / 1000).toFixed(1)} s` : "";
    box.append(el, node("p", "muted social-post-file-facts", `${media.width} × ${media.height}${size}${length}`),
      link(src, "Open the file"));
    return box;
  }

  function field(name, value) {
    const wrap = node("div", "social-post-field");
    wrap.append(node("h4", "", name), node("p", value ? "social-post-text" : "muted social-post-text", value || "None"));
    return wrap;
  }

  function renderPost(post) {
    current = post;
    const content = post.content || {};
    list.hidden = true;
    const back = button("ghost-button social-post-back", "Back to the list");
    back.addEventListener("click", load);
    const parts = [back, node("h3", "social-post-title", content.topic || "")];
    const meta = node("p", "social-post-line");
    const version = Number(post.revision) > 1 ? ` · version ${post.revision}` : "";
    meta.append(pill(post.state), node("span", "muted", `${day(post.post_date)} · ${label(TYPES, post.post_type)}${version}`));
    parts.push(meta);
    const reasons = Array.isArray(content.review_reasons) ? content.review_reasons : [];
    const check = node("section", reasons.length ? "social-post-reasons" : "social-post-reasons is-empty");
    check.append(node("h4", "", reasons.length ? "Check before you approve" : "Nothing flagged to check"));
    if (reasons.length) {
      const ul = node("ul", "");
      ul.append(...reasons.map(reason => node("li", "", reason)));
      check.append(ul);
    }
    parts.push(check);
    for (const channel of Array.isArray(content.channels) ? content.channels : []) {
      const section = node("section", "social-post-channel");
      section.append(node("h4", "social-post-target", label(TARGETS, channel.target)), mediaBlock(channel.media || {}));
      if (channel.target === "youtube_short" || channel.title) section.append(field("Title", channel.title));
      section.append(field("Caption", channel.caption), field("Alt text", channel.alt_text));
      parts.push(section);
    }
    const evidence = Array.isArray(content.evidence) ? content.evidence : [];
    const sources = node("section", "social-post-evidence");
    sources.append(node("h4", "", evidence.length ? "Where the facts come from" : "No sources were given"));
    if (evidence.length) {
      const ul = node("ul", "");
      ul.append(...evidence.map(item => {
        const li = node("li", "");
        let host = "";
        try { host = new URL(String(item.url)).host; } catch (_error) { host = String(item.url || ""); }
        li.append(link(item.url, host || "Source"),
          node("span", "muted social-post-source", ` · ${label(ORIGINS, item.origin)} · seen ${when(item.observed_at)} · rights ${label(RIGHTS, item.rights)}`),
          node("p", "social-post-excerpt", item.excerpt || ""));
        return li;
      }));
      sources.append(ul);
    }
    parts.push(sources);
    parts.push(decisionBlock(post));
    detail.replaceChildren(...parts);
    detail.hidden = false;
  }

  function decisionBlock(post) {
    const box = node("section", "social-post-decision");
    const decided = post.decision;
    if (decided) {
      box.append(node("p", "social-post-decided",
        `${label(STATES, decided.decision)} on ${when(decided.decided_at)}.`));
      if (decided.note) box.append(field("Note", decided.note));
      return box;
    }
    const noteLabel = node("label", "social-post-note-label", "Note (optional)");
    const note = document.createElement("textarea");
    note.className = "social-post-note"; note.maxLength = 1000; note.rows = 3;
    noteLabel.append(note);
    const approve = button("social-post-approve", "Approve");
    const reject = button("social-post-reject", "Reject");
    const message = node("p", "social-post-message");
    message.setAttribute("role", "alert");
    const actions = node("div", "social-post-actions");
    actions.append(approve, reject);
    const send = async decision => {
      if (busy || !current || current.id !== post.id) return;
      const mine = epoch; busy = true; approve.disabled = true; reject.disabled = true;
      message.textContent = decision === "APPROVED" ? "Approving…" : "Rejecting…";
      try {
        await apiRequest(`${API}/${encodeURIComponent(post.id)}/decision`, {
          method: "POST",
          body: JSON.stringify({content_sha256: post.content_sha256, decision, note: note.value.trim()}),
        });
        if (mine !== epoch || !allowed) return;
        busy = false;
        await openPost(post.id, decision === "APPROVED" ? "Approved. Nothing is published until the publishing step runs." : "Rejected.");
      } catch (error) {
        if (mine !== epoch || !allowed) return;
        const code = error && (error.code || (error.detail && error.detail.code));
        if (code === "STALE_HASH") {
          message.textContent = "This post changed since you opened it, so nothing was recorded. Reload it and check it again.";
          const reload = button("ghost-button", "Reload this post");
          reload.addEventListener("click", () => openPost(post.id));
          message.append(" ", reload);
        } else if (code === "ALREADY_DECIDED") {
          message.textContent = "This post was already decided. Reload it to see the decision.";
          const reload = button("ghost-button", "Reload this post");
          reload.addEventListener("click", () => openPost(post.id));
          message.append(" ", reload);
        } else {
          message.textContent = `Could not save: ${error && error.message ? error.message : "please try again."}`;
          approve.disabled = false; reject.disabled = false;
        }
      } finally {
        if (mine === epoch) busy = false;
      }
    };
    approve.addEventListener("click", () => send("APPROVED"));
    reject.addEventListener("click", () => send("REJECTED"));
    box.append(noteLabel, actions, message);
    return box;
  }

  async function openPost(id, note) {
    if (!allowed) return;
    const mine = ++epoch; busy = true; status.textContent = "Loading the post…";
    try {
      const data = await apiRequest(`${API}/${encodeURIComponent(id)}`);
      if (mine !== epoch || !allowed) return;
      renderPost(data.post || {});
      status.textContent = note || "Nothing is published until you approve it.";
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not load the post: ${error.message}`;
    } finally {
      if (mine === epoch) busy = false;
    }
  }

  async function load() {
    if (!allowed) return;
    const mine = ++epoch; busy = true; show.disabled = true; status.textContent = "Loading…";
    try {
      const data = await apiRequest(API);
      if (mine !== epoch || !allowed) return;
      renderList(Array.isArray(data.posts) ? data.posts : []);
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not load: ${error.message}`;
    } finally {
      if (mine === epoch) { busy = false; show.disabled = false; }
    }
  }

  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().prepend(panel);
    if (!allowed) {
      epoch += 1; busy = false; show.disabled = false; current = null;
      list.replaceChildren(); list.hidden = false; detail.replaceChildren(); detail.hidden = true;
      status.textContent = "Nothing is published until you approve it.";
    }
  }
  show.addEventListener("click", load);
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
