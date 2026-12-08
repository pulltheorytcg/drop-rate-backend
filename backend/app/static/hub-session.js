/* One session per device, shared by every tab. Authorization stays in /access/me.

   Plan 17 WP-E, owner decision 29 Nov 2026 ("Yes, stay signed in") and plan 24-H,
   owner decision 3 Dec 2026: the copy kept on the device is the session. Every
   tab reads, writes, refreshes and clears it through this file only:
   - a refresh or sign-out in one tab reaches the others (`storage` event, plus a
     BroadcastChannel ping that never carries a token);
   - the token is renewed at about 80% of its life, under a cross-tab lock, so two
     tabs never spend the same refresh token (the loser reads the winner's token);
   - sign-out removes the device copy, every tab's memory, and revokes the
     refresh token at Supabase;
   - the copy is ignored 30 days after it was last renewed, is only ever handed
     to this origin, and the server still checks the role on every open.
   No token is put in a URL or logged here. */
(function () {
  "use strict";
  const deviceKey = "drop_rate_hub_session_device";
  // Older builds kept the main copy per tab. It is now only a fallback for a
  // browser that refuses device storage, and is otherwise moved to the device.
  const tabKey = "drop_rate_hub_session";
  const legacyKeys = ["drop_rate_owner_session", "drop_rate_founder_session"];
  const lockKey = "drop_rate_hub_session_lock";
  const lockName = "drop_rate_hub_session_refresh";
  const channelName = "drop_rate_hub_session";
  const DEVICE_MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000;
  const REFRESH_AT = 0.8;           // share of the token's life after which it is renewed
  const LOCK_TTL_MS = 15000;
  const REQUEST_TIMEOUT_MS = 10000; // shorter than the lock, so a hung request cannot outlive it
  const RETRY_MS = 60000;
  const expiredRefreshCodes = new Set([
    "refresh_token_not_found", "refresh_token_already_used", "session_not_found", "session_expired",
  ]);

  let memory = null;          // this tab's copy of the device session
  let refreshPromise = null;
  let sessionEpoch = 0;
  let timer = null;
  let config = null, configPromise = null;
  let channel = null;

  const sameUser = (a, b) => Boolean(a?.user?.id && b?.user?.id && a.user.id === b.user.id);
  const differentUser = (a, b) => Boolean(a?.user?.id && b?.user?.id && a.user.id !== b.user.id);
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  function emit(name, detail) {
    window.dispatchEvent(detail ? new window.CustomEvent(name, {detail}) : new Event(name));
  }

  /* ---- storage ---- */
  function storageWorks() {
    try { localStorage.getItem(deviceKey); return true; } catch (_) { return false; }
  }
  function readDevice() {
    try {
      const stored = JSON.parse(localStorage.getItem(deviceKey));
      const session = stored?.session;
      if (!session?.access_token || !session.refresh_token
          || !(Date.now() - Number(stored.saved_at || 0) <= DEVICE_MAX_AGE_MS)) {
        localStorage.removeItem(deviceKey);
        return null;
      }
      return session;
    } catch (_) { return null; }
  }
  function writeDevice(session) {
    // Storage can be unavailable (private mode, full): the tab still works.
    try {
      if (!session?.access_token || !session.refresh_token) return false;
      localStorage.setItem(deviceKey, JSON.stringify({saved_at: Date.now(), session}));
      return true;
    } catch (_) { return false; }
  }
  function clearDevice(userId) {
    try {
      const device = readDevice();
      // Signing out of one account never removes another account's device copy.
      if (!device || !userId || !device.user?.id || device.user.id === userId) localStorage.removeItem(deviceKey);
    } catch (_) { /* nothing stored */ }
  }
  function readTab() {
    try {
      const parse = name => { try { return JSON.parse(sessionStorage.getItem(name)); } catch (_) { return null; } };
      let session = parse(tabKey);
      if (!session?.access_token) {
        // Older invitation pages wrote a different key. Carry a single session
        // forward; the server still verifies its role before any hub opens.
        const candidates = legacyKeys.map(parse).filter(value => value?.access_token);
        session = candidates.length && candidates.every(value => value.access_token === candidates[0].access_token)
          ? candidates[0] : null;
      }
      return session?.access_token ? session : null;
    } catch (_) { return null; }
  }
  function dropTab() {
    try { [tabKey, ...legacyKeys].forEach(name => sessionStorage.removeItem(name)); } catch (_) { /* blocked */ }
  }
  function writeTab(session) {
    try { sessionStorage.setItem(tabKey, JSON.stringify(session)); } catch (_) { /* memory only */ }
  }
  /* Keep `session` as the device's session. One the device cannot hold (no
     refresh token, storage full) stays with this tab, and an older device copy
     is removed rather than left to come back in its place. */
  function persist(session) {
    if (writeDevice(session)) { dropTab(); return; }
    try { localStorage.removeItem(deviceKey); } catch (_) { /* blocked */ }
    writeTab(session);
  }
  /* The session as the device holds it now. A tab copy left by an older build
     is moved to the device once; it stays in the tab only when the device
     refuses storage. */
  function stored() {
    const device = readDevice();
    if (device) { dropTab(); return device; }
    const tab = readTab();
    if (!tab) { dropTab(); return null; }
    // Either way the older keys go: one copy, under one name.
    dropTab();
    if (!writeDevice(tab)) writeTab(tab);
    return tab;
  }

  /* ---- other tabs ---- */
  try {
    if (typeof window.BroadcastChannel === "function") {
      channel = new window.BroadcastChannel(channelName);
      channel.onmessage = event => {
        const message = event?.data || {};
        // The message only says "look again"; the session itself is read from storage.
        if (storageWorks()) { sync(); return; }
        if (message.type === "signed-out" && memory && (!message.user || message.user === memory.user?.id)) end("signed-out");
      };
      // A page waiting on this channel alone must not keep a test or worker alive.
      channel.unref?.();
    }
  } catch (_) { channel = null; }
  function announce(type, user) {
    try { channel?.postMessage({type, user: user || null}); } catch (_) { /* optional */ }
  }
  function end(reason) {
    sessionEpoch++;
    refreshPromise = null;
    window.clearTimeout(timer); timer = null;
    // Listeners run while this tab still names the old account, so a page that
    // answers with clear() can never remove a different account's device copy.
    emit("hub-session-cleared");
    emit("hub-session-ended", {reason});
    memory = null;
  }
  /* Bring this tab in line with the device copy. */
  function sync() {
    if (!storageWorks()) return memory;
    const device = stored();
    const before = memory;
    if (!device) {
      if (before) end("signed-out");
      return null;
    }
    if (differentUser(before, device)) {
      end("switched");
      memory = device;
      schedule();
      return memory;
    }
    if (!before || before.access_token !== device.access_token || before.refresh_token !== device.refresh_token) {
      memory = device;
      schedule();
      if (before) emit("hub-session-updated");
    }
    return memory;
  }
  window.addEventListener("storage", event => {
    if (event.key === null || event.key === deviceKey) sync();
  });

  /* ---- Supabase ---- */
  function loadConfig() {
    if (config) return Promise.resolve(config);
    if (!configPromise) {
      configPromise = fetch("/api/v1/public-config").then(async response => {
        const data = await response.json();
        if (!response.ok || !data.supabase_url) throw new Error("Sign-in service unavailable.");
        config = data;
        return data;
      }).finally(() => { configPromise = null; });
    }
    return configPromise;
  }
  function timeoutSignal() {
    try { return AbortSignal.timeout(REQUEST_TIMEOUT_MS); } catch (_) { return undefined; }
  }
  async function authPost(path, body, accessToken, keepalive) {
    const settings = await loadConfig();
    const headers = {apikey: settings.publishable_key, "Content-Type": "application/json"};
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
    const response = await fetch(`${settings.supabase_url}/auth/v1${path}`, {
      method: "POST", headers, body: JSON.stringify(body || {}), signal: timeoutSignal(), keepalive: Boolean(keepalive),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(data.msg || data.error_description || data.message || "Your session could not be renewed.");
      error.status = response.status;
      error.code = data.code || data.error_code;
      throw error;
    }
    return data;
  }
  function isExpiredRefresh(error) {
    return [401, 403].includes(error.status)
      || (error.status === 400 && expiredRefreshCodes.has(error.code));
  }
  function expired(message) {
    const error = new Error(message || "Your session has expired.");
    error.sessionExpired = true;
    return error;
  }

  /* ---- timing ---- */
  function claims(token) {
    try {
      return JSON.parse(atob(String(token).split(".")[1].replace(/-/g, "+").replace(/_/g, "/"))) || {};
    } catch (_) { return {}; }
  }
  /* When the access token should be renewed (ms since epoch), or null if unknown. */
  function refreshDueAt(session) {
    const token = claims(session?.access_token);
    let expires = Number(token.exp) * 1000 || Number(session?.expires_at) * 1000 || 0;
    if (!expires) return null;
    let issued = Number(token.iat) * 1000 || 0;
    if (!issued || issued >= expires) issued = expires - (Number(session?.expires_in) || 3600) * 1000;
    return issued + (expires - issued) * REFRESH_AT;
  }
  function schedule(delay) {
    window.clearTimeout(timer); timer = null;
    if (!memory?.refresh_token) return;
    const due = refreshDueAt(memory);
    if (due === null) return;
    const wait = delay ?? Math.max(due - Date.now(), 0);
    timer = window.setTimeout(renewIfDue, Math.min(wait, 0x7fffffff));
    timer?.unref?.();
  }
  function renewIfDue() {
    timer = null;
    if (!memory?.refresh_token) return;
    // A hidden tab leaves it to the tab in use; it looks again when shown.
    if (document.visibilityState === "hidden") return;
    const due = refreshDueAt(memory);
    if (due === null) return;
    if (due > Date.now()) { schedule(); return; }
    // The page decides what an expired session means at its next request; an
    // early renewal that fails is only tried again while the session may be good.
    refresh().catch(error => { if (!error?.sessionExpired && error?.code !== "SESSION_CHANGED") schedule(RETRY_MS); });
  }
  function wake() {
    if (sync()) renewIfDue();
  }
  document.addEventListener("visibilitychange", () => { if (document.visibilityState !== "hidden") wake(); });
  window.addEventListener("pageshow", wake);
  window.addEventListener("online", wake);

  /* ---- one refresh at a time, across tabs ---- */
  async function storageLock(task) {
    const id = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    const deadline = Date.now() + LOCK_TTL_MS;
    let held = false;
    while (Date.now() < deadline) {
      let current;
      try { current = JSON.parse(localStorage.getItem(lockKey) || "null"); }
      catch (_) { break; }             // storage blocked: nothing is shared, so nothing to lock
      if (current?.id === id) { held = true; break; }
      if (!current || !(Number(current.until) > Date.now())) {
        try { localStorage.setItem(lockKey, JSON.stringify({id, until: Date.now() + LOCK_TTL_MS})); }
        catch (_) { break; }
        // Let a racing tab's write land, then confirm this tab's claim survived.
        await sleep(15 + Math.random() * 25);
        continue;
      }
      await sleep(50);
    }
    try { return await task(); }
    finally {
      if (held) {
        try { if (JSON.parse(localStorage.getItem(lockKey) || "null")?.id === id) localStorage.removeItem(lockKey); }
        catch (_) { /* expires by itself */ }
      }
    }
  }
  function withLock(task) {
    const locks = window.navigator?.locks;
    return typeof locks?.request === "function" ? locks.request(lockName, () => task()) : storageLock(task);
  }
  function adopt(session) {
    memory = session;
    schedule();
    emit("hub-session-updated");
    return session;
  }
  function recover(current) {
    const device = readDevice();
    return sameUser(device, current) && device.refresh_token !== current?.refresh_token ? device : null;
  }
  async function renew(held, epoch) {
    const changed = () => {
      if (sessionEpoch === epoch) return;
      const error = new Error("Your account changed. Please retry from your current account.");
      error.name = "AbortError";
      error.code = "SESSION_CHANGED";
      throw error;
    };
    changed();
    // Under the lock: another tab may have renewed while this one waited.
    if (storageWorks()) {
      const device = stored();
      if (!device) { sync(); throw expired(); }
      if (differentUser(device, held)) { sync(); changed(); }
      if (device.refresh_token !== held?.refresh_token) return adopt(device);
    }
    if (!held?.refresh_token) throw expired();
    let session;
    try {
      session = await authPost("/token?grant_type=refresh_token", {refresh_token: held.refresh_token});
    } catch (error) {
      changed();
      if (isExpiredRefresh(error)) {
        // This refresh token was already used (another tab, or the page before
        // a reload): use the newer session kept for the same account.
        const newer = recover(held);
        if (newer) return adopt(newer);
        error.sessionExpired = true;
      }
      throw error;
    }
    changed();
    if (differentUser(session, held)) throw new Error("Your account changed. Please sign in again.");
    if (!session.user && held.user) session.user = held.user;
    memory = session;
    persist(session);
    announce("changed", session.user?.id);
    schedule();
    emit("hub-session-updated");
    return session;
  }
  function refresh() {
    if (!refreshPromise) {
      const held = memory || stored(), epoch = sessionEpoch;
      const pending = Promise.resolve().then(() => withLock(() => renew(held, epoch))).finally(() => {
        // An old account's completion cannot clear a newer refresh in flight.
        if (refreshPromise === pending) refreshPromise = null;
      });
      refreshPromise = pending;
    }
    return refreshPromise;
  }

  /* ---- sign-out ---- */
  function clear() {
    sessionEpoch++;
    refreshPromise = null;
    window.clearTimeout(timer); timer = null;
    const user = memory?.user?.id;
    memory = null;
    clearDevice(user);
    dropTab();
    announce("signed-out", user);
    emit("hub-session-cleared");
  }
  /* Supabase revokes a session only for a live access token. `scope` is
     "local" (this sign-in) or "global" (every device). */
  async function revoke(session, scope) {
    if (!session?.access_token) return false;
    let token = session.access_token;
    const expires = Number(claims(token).exp) * 1000;
    if (expires && expires <= Date.now() + 5000 && session.refresh_token) {
      token = (await authPost("/token?grant_type=refresh_token", {refresh_token: session.refresh_token}, null, true)).access_token;
    }
    await authPost(`/logout?scope=${scope === "global" ? "global" : "local"}`, {}, token, true);
    return true;
  }

  /* 8 Dec 2026 (live founder check): ONE place where a page's request function meets an event-stream answer, so
     no page keeps its own copy to forget. A scan asked for as a stream (the early sheet) goes to the scanner's reader;
     a stream nobody can read is a clear error (STREAM_UNREADABLE), never JSON-parsed into "No match found". Every
     other answer: NOT_A_STREAM, and the page reads its JSON as before. */
  const NOT_A_STREAM = Object.freeze({notAStream: true});
  async function streamedAnswer(response, options = {}) {
    const type = String(response?.headers?.get?.("content-type") || "");
    if (!response?.ok || !type.includes("text/event-stream")) return NOT_A_STREAM;
    if (typeof options.readStream !== "function") {
      const error = new Error("This page cannot read a streamed answer.");
      error.code = "STREAM_UNREADABLE"; error.status = response.status;
      try { response.body?.cancel?.(); } catch (_ignored) { /* nothing to free */ }
      throw error;
    }
    return options.readStream(response, options.onEvent);
  }

  window.PullTheoryHubSession = Object.freeze({
    NOT_A_STREAM,
    streamedAnswer,
    showFailure(message) {
      const panel=document.querySelector('.hub-loading');if(!panel)return;
      panel.querySelector('strong').textContent=message;
      if(!panel.querySelector('button')){const retry=document.createElement('button');retry.type='button';retry.textContent='Retry';retry.onclick=()=>window.location.reload();panel.append(retry);}
      document.body.classList.add('hub-restoring');
    },
    /* Pages that already fetched /api/v1/public-config hand it over, so this
       file does not ask for it again. */
    configure(settings) {
      if (settings?.supabase_url) config = settings;
    },
    capture(getSession) {
      // A token refresh is the same account; logout/replacement is a new context.
      // Recheck after body decoding too: fetch resolving is not the end of a read.
      const original = getSession(), epoch = sessionEpoch;
      const owner = original?.user?.id;
      return () => {
        const current = getSession();
        if (sessionEpoch !== epoch || !current?.access_token ||
            (owner ? current.user?.id !== owner : current !== original)) {
          const error = new Error("Your account changed. Please retry from your current account.");
          error.name = "AbortError";
          error.code = "SESSION_CHANGED";
          error.refreshSession = original;
          throw error;
        }
      };
    },
    /* Renew the session now. Resolves with the session to use: this tab's new
       one, or the one another tab obtained while this tab waited for the lock. */
    refresh,
    isExpiredRefresh,
    refreshDueAt,
    /* The device's session (null when signed out). */
    read() {
      if (storageWorks()) return sync();
      return memory || (memory = readTab());
    },
    /* This tab's copy without touching storage. */
    current() { return memory; },
    recover,
    save(session) {
      if (differentUser(memory, session)) {
        sessionEpoch++;
        refreshPromise = null;
        emit("hub-session-cleared");
      }
      memory = session;
      persist(session);
      announce("changed", session?.user?.id);
      schedule();
    },
    clear,
    /* Sign out on this device: every tab forgets the session at once and the
       refresh token is revoked at Supabase. The returned promise only reports
       the revocation; the device is signed out whatever it says. */
    signOut() {
      const session = memory || stored();
      clear();
      return revoke(session, "local").catch(() => false);
    },
    /* Sign out on every device. Rejects, leaving this device signed in, when
       Supabase could not be told. */
    async signOutEverywhere() {
      let session = memory || stored();
      if (!session?.access_token) { clear(); return false; }
      const expires = Number(claims(session.access_token).exp) * 1000;
      if (expires && expires <= Date.now() + 5000) session = await refresh();
      await revoke(session, "global");
      clear();
      return true;
    },
  });
})();
