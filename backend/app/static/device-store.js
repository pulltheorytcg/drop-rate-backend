/* Plan 24-H part 3 (owner decision 3 Dec 2026): the optional on-device copy
   of someone's own collection, so the app opens from the device and then
   checks with the server.

   Rules this file owns:
   - Nothing optional is written until the person has said yes AND the server
     has recorded that yes (tcg.device_storage_consents). Off is the default.
   - Only the stores in STORES exist. Payouts, settlements, bank or Stripe
     details, addresses, scan photos, other people's data and sign-in tokens
     are never written: write() refuses any answer that carries such a field.
   - The database is named after the signed-in user and is deleted on
     sign-out, on switching the setting off, and when a different user signs
     in, before anything is read for the next screen.
   - A blocked or full device store is not an error: every call answers
     "nothing saved" and the app works from the network as before.

   The choice itself (yes or no, per user and notice version) is kept in
   localStorage: remembering an answer is needed to honour it. */
(function () {
  "use strict";
  const NOTICE_VERSION = 1;                 // must match device_storage.STORAGE_NOTICE_VERSION
  const STORES = ["profile", "collection", "games", "meta"];
  const DB_PREFIX = "drop-rate-device-";
  const DATA_CACHE_PREFIX = "drop-rate-data-";
  const SHELL_CACHE = "drop-rate-shell-v1";  // service-worker.js: static files only
  const CHOICE_KEY = "drop_rate_device_storage_choice";
  const HOLDER_KEY = "drop_rate_device_store_holder";
  const SIGN_UP_KEY = "drop_rate_pending_device_storage";
  const ENTRY_LIMIT = 12;
  const WIPE_WAIT_MS = 1500;
  const NEVER_STORED = /payout|settlement|bank|iban|sort_code|stripe|address|postcode|token|password|secret|photo/i;
  const PATCHED = ["status", "version", "sale_intent", "condition", "grade", "grading_company",
    "market_value_minor", "store_price_minor", "recommended_retail_minor", "pricing_updated_at", "updated_at"];

  let handle = null;   // {name, db}
  let deleting = null; // the delete in flight, if any
  let wipes = 0;       // counts deletes, so work that started before one cannot write after it

  function local(action) { try { return action(window.localStorage); } catch (_error) { return null; } }
  function choices() {
    const raw = local(storage => storage.getItem(CHOICE_KEY));
    try { const value = JSON.parse(raw || "{}"); return value && typeof value === "object" && !Array.isArray(value) ? value : {}; }
    catch (_error) { return {}; }
  }
  function saveChoices(all) {
    const ids = Object.keys(all).sort((a, b) => String(all[b].decided_at).localeCompare(String(all[a].decided_at)));
    const kept = {};
    for (const id of ids.slice(0, 5)) kept[id] = all[id];
    return local(storage => { storage.setItem(CHOICE_KEY, JSON.stringify(kept)); return true; }) === true;
  }
  /* This user's answer on this device for the current notice, or null if they have not been asked. */
  function choice(userId) {
    const record = userId ? choices()[userId] : null;
    return record && record.notice_version === NOTICE_VERSION ? record : null;
  }
  function allowed(userId) {
    const record = choice(userId);
    return Boolean(record && record.choice === "GRANTED" && record.recorded === true);
  }
  function setChoice(userId, record) {
    const all = choices();
    if (record) all[userId] = record; else delete all[userId];
    return saveChoices(all);
  }
  function deviceClass() {
    const agent = String(window.navigator?.userAgent || "");
    if (/iPad|Tablet|PlayBook|Silk/i.test(agent) || (/Android/i.test(agent) && !/Mobi/i.test(agent))) return "TABLET";
    if (/Mobi|iPhone|iPod|Android/i.test(agent)) return "PHONE";
    return agent ? "DESKTOP" : "UNKNOWN";
  }

  function holder() { return local(storage => storage.getItem(HOLDER_KEY)); }
  function holdsData() { return Boolean(holder()); }
  function request(action) {
    return new Promise(resolve => {
      try {
        const pending = action();
        pending.onsuccess = () => resolve(pending.result === undefined ? true : pending.result);
        pending.onerror = () => resolve(null);
        pending.onblocked = () => resolve(null);
      } catch (_error) { resolve(null); }
    });
  }
  async function open(userId) {
    if (!allowed(userId) || !window.indexedDB) return null;
    const name = DB_PREFIX + userId;
    if (handle?.name === name) return handle.db;
    const started = wipes;
    const db = await new Promise(resolve => {
      try {
        const opening = window.indexedDB.open(name, 1);
        opening.onupgradeneeded = () => {
          for (const store of STORES) {
            if (!opening.result.objectStoreNames.contains(store)) opening.result.createObjectStore(store, {keyPath: "key"});
          }
        };
        opening.onsuccess = () => resolve(opening.result);
        opening.onerror = () => resolve(null);
        opening.onblocked = () => resolve(null);
      } catch (_error) { resolve(null); }
    });
    // The setting may have been switched off, or the user changed, while it opened.
    if (!db || !allowed(userId) || started !== wipes) {
      try { db?.close(); } catch (_error) { /* nothing to close */ }
      // A sign-out or switch-off happened while it opened: do not leave an empty database behind.
      if (db && started !== wipes) request(() => window.indexedDB.deleteDatabase(name));
      return null;
    }
    if (local(storage => { storage.setItem(HOLDER_KEY, userId); return true; }) !== true) { db.close(); return null; }
    handle = {name, db};
    return db;
  }
  function objectStore(db, store, mode) { return db.transaction(store, mode).objectStore(store); }

  async function read(userId, store, key) {
    if (!STORES.includes(store)) return null;
    const db = await open(userId);
    if (!db) return null;
    const entry = await request(() => objectStore(db, store, "readonly").get(key));
    return entry && typeof entry === "object" && allowed(userId) ? entry : null;
  }
  async function entries(userId, store) {
    if (!STORES.includes(store)) return [];
    const db = await open(userId);
    if (!db) return [];
    const all = await request(() => objectStore(db, store, "readonly").getAll());
    return Array.isArray(all) ? all : [];
  }
  function carriesForbiddenField(value) {
    if (Array.isArray(value)) return value.some(carriesForbiddenField);
    if (!value || typeof value !== "object") return false;
    return Object.keys(value).some(name => NEVER_STORED.test(name) || carriesForbiddenField(value[name]));
  }
  /* body is the JSON text of a server answer. False means "not saved", never an error. */
  async function write(userId, store, key, {etag = "", body} = {}) {
    if (!STORES.includes(store) || typeof body !== "string") return false;
    if (store !== "meta") {
      let parsed;
      try { parsed = JSON.parse(body); } catch (_error) { return false; }
      if (carriesForbiddenField(parsed)) return false;
    }
    const started = wipes;
    const db = await open(userId);
    if (!db || started !== wipes) return false;
    const saved = await request(() => objectStore(db, store, "readwrite").put({key, etag, body, saved_at: new Date().toISOString()}));
    if (saved === null) return false;
    const all = await entries(userId, store);
    const extra = all.sort((a, b) => String(a.saved_at).localeCompare(String(b.saved_at))).slice(0, Math.max(0, all.length - ENTRY_LIMIT));
    for (const old of extra) await request(() => objectStore(db, store, "readwrite").delete(old.key));
    return true;
  }
  async function remove(userId, store, key) {
    if (!STORES.includes(store)) return false;
    const db = await open(userId);
    return db ? (await request(() => objectStore(db, store, "readwrite").delete(key))) !== null : false;
  }

  /* Apply GET /api/v1/owner/inventory/changes to the saved collection lists:
     removed items are taken out, changed ones get their new status and values,
     and "reset" drops the saved lists so they are loaded again. */
  async function applyChanges(userId, feed) {
    const saved = (await entries(userId, "collection")).filter(entry => String(entry.key).split("?")[0] === "/api/v1/owner/inventory");
    if (!saved.length || !feed) return 0;
    if (feed.reset) { for (const entry of saved) await remove(userId, "collection", entry.key); return saved.length; }
    const removed = new Set(feed.removed || []);
    const changed = new Map((feed.changed || []).map(item => [item.id, item]));
    if (!removed.size && !changed.size) return 0;
    let touched = 0;
    const db = await open(userId);
    if (!db) return 0;
    for (const entry of saved) {
      let answer;
      try { answer = JSON.parse(entry.body); } catch (_error) { continue; }
      if (!Array.isArray(answer?.items)) continue;
      let dirty = false;
      const items = answer.items.filter(item => { const gone = removed.has(item.id); dirty = dirty || gone; return !gone; });
      for (const item of items) {
        const update = changed.get(item.id);
        if (!update) continue;
        for (const field of PATCHED) if (field in update && item[field] !== update[field]) { item[field] = update[field]; dirty = true; }
      }
      if (!dirty) continue;
      answer.items = items;
      // Same ETag on purpose: the server's answer has changed, so the next check replaces this copy.
      await request(() => objectStore(db, "collection", "readwrite").put({...entry, body: JSON.stringify(answer)}));
      touched += 1;
    }
    return touched;
  }

  function withLimit(promise) {
    let timer;
    const limit = new Promise(resolve => { timer = window.setTimeout(resolve, WIPE_WAIT_MS); });
    return Promise.race([promise, limit]).catch(() => null).finally(() => window.clearTimeout(timer));
  }
  /* Delete every saved copy on this device. The pointer goes first and
     synchronously, so nothing can be read while the delete is finishing. */
  function wipe() {
    wipes += 1;
    const names = new Set();
    const held = holder();
    if (held) names.add(DB_PREFIX + held);
    if (handle) { names.add(handle.name); try { handle.db.close(); } catch (_error) { /* already closed */ } handle = null; }
    local(storage => storage.removeItem(HOLDER_KEY));
    const work = (async () => {
      try {
        for (const found of (await window.indexedDB?.databases?.()) || []) {
          if (String(found.name).startsWith(DB_PREFIX)) names.add(found.name);
        }
      } catch (_error) { /* not every browser lists databases */ }
      await Promise.all([...names].map(name => request(() => window.indexedDB.deleteDatabase(name))));
      try {
        for (const name of (await window.caches?.keys?.()) || []) {
          if (String(name).startsWith(DATA_CACHE_PREFIX)) await window.caches.delete(name);
        }
      } catch (_error) { /* no cache storage here */ }
    })();
    const done = withLimit(work).finally(() => { if (deleting === done) deleting = null; });
    deleting = done;
    return done;
  }
  /* The delete still running (started here or by a sign-out event), or null. */
  function wiping() { return deleting; }
  /* Called before a signed-in screen reads anything: a copy left by someone
     else, or one this user has not agreed to, is deleted first. */
  function sweep(userId) {
    if (allowed(userId) && [null, userId].includes(holder())) return Promise.resolve();
    // Said no (or withdrew) on this device: the static-file worker goes too.
    return Promise.all([wipe(), choice(userId) ? removeShell() : null]);
  }

  function registerShell() {
    try { return window.navigator.serviceWorker?.register("/sw.js", {scope: "/"}).catch(() => null) || Promise.resolve(null); }
    catch (_error) { return Promise.resolve(null); }
  }
  async function removeShell() {
    try {
      for (const registration of (await window.navigator.serviceWorker?.getRegistrations?.()) || []) await registration.unregister();
    } catch (_error) { /* no service workers here */ }
    try { await window.caches?.delete?.(SHELL_CACHE); } catch (_error) { /* no cache storage here */ }
  }

  /* Record a yes or no. `send(payload)` posts it to the server and rejects on
     failure. A no takes effect on this device at once; a yes only once the
     server has recorded it. Resolves {on, recorded}. */
  async function decide(userId, on, source, send) {
    if (!userId) return {on: false, recorded: false};
    const before = choice(userId);
    const record = {
      notice_version: NOTICE_VERSION,
      choice: on ? "GRANTED" : (before?.choice === "GRANTED" ? "WITHDRAWN" : "REFUSED"),
      source, device_class: deviceClass(), recorded: false, decided_at: new Date().toISOString(),
    };
    setChoice(userId, record);
    if (!on) await Promise.all([wipe(), removeShell()]);
    return {on, recorded: await flush(userId, send)};
  }
  /* Send an answer the server has not yet confirmed (a failed post, or one made on the sign-up page). */
  async function flush(userId, send) {
    const record = choice(userId);
    if (!record) return false;
    if (record.recorded) return true;
    if (typeof send !== "function") return false;
    try {
      await send({choice: record.choice, notice_version: record.notice_version, source: record.source, device_class: record.device_class});
    } catch (error) {
      // The notice changed since this page loaded: the answer no longer stands; ask again.
      if (error?.status === 409) setChoice(userId, null);
      return false;
    }
    const now = choice(userId);
    if (!now || now.decided_at !== record.decided_at) return false;   // answered again meanwhile
    setChoice(userId, {...now, recorded: true});
    if (now.choice === "GRANTED") registerShell();
    return true;
  }

  /* Sign-up page: the tick is remembered until the account exists (the email
     link may reopen the page), then becomes this user's unsent answer. */
  function rememberSignUpTick(on) {
    local(storage => storage.setItem(SIGN_UP_KEY, JSON.stringify({on: Boolean(on), at: Date.now()})));
  }
  function signUpTick() {
    try {
      const kept = JSON.parse(local(storage => storage.getItem(SIGN_UP_KEY)) || "null");
      // A day is long enough to follow the email link; an older tick may be someone else's.
      return kept && typeof kept.on === "boolean" && Date.now() - kept.at < 86400000 ? kept.on : null;
    } catch (_error) { return null; }
  }
  function adoptSignUpTick(userId) {
    const tick = signUpTick();
    local(storage => storage.removeItem(SIGN_UP_KEY));
    if (!userId || tick === null || choice(userId)) return false;
    return setChoice(userId, {notice_version: NOTICE_VERSION, choice: tick ? "GRANTED" : "REFUSED",
      source: "SIGN_UP", device_class: deviceClass(), recorded: false, decided_at: new Date().toISOString()});
  }

  // Sign-out here or in another tab, and a different user signing in.
  window.addEventListener("hub-session-cleared", () => { wipe(); });
  window.addEventListener("hub-session-ended", () => { wipe(); });

  window.DropRateDeviceStore = {
    NOTICE_VERSION, STORES, choice, allowed, decide, flush, deviceClass,
    read, write, remove, entries, applyChanges, wipe, wiping, sweep, holdsData,
    registerShell, removeShell, rememberSignUpTick, signUpTick, adoptSignUpTick,
  };
})();
