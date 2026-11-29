/* One session for the two existing hubs. Authorization stays in /access/me.

   Plan 17 WP-E, owner decision 29 Nov 2026 ("Yes, stay signed in"): the tab's
   session is also kept on the device, so an iPhone Safari reload (which can
   drop the tab's own storage) does not send the person back to sign-in. The
   device copy is removed on sign-out, ignored after 30 days, and only ever
   handed to the same origin; the server still checks the role on every open. */
(function () {
  "use strict";
  const key = "drop_rate_hub_session";
  let refreshPromise = null;
  let sessionEpoch = 0;
  const legacyKeys = ["drop_rate_owner_session", "drop_rate_founder_session"];
  const expiredRefreshCodes = new Set([
    "refresh_token_not_found", "refresh_token_already_used", "session_not_found", "session_expired",
  ]);
  function removeLegacy() {
    legacyKeys.forEach(legacy => sessionStorage.removeItem(legacy));
  }
  const deviceKey = "drop_rate_hub_session_device";
  const DEVICE_MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000;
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
    // Storage can be unavailable (private mode, full): the tab session still works.
    try {
      if (session?.access_token && session.refresh_token) {
        localStorage.setItem(deviceKey, JSON.stringify({saved_at: Date.now(), session}));
      }
    } catch (_) { /* tab-only session */ }
  }
  function clearDevice(userId) {
    try {
      const device = readDevice();
      // Signing out of one account never removes another account's device copy.
      if (!device || !userId || !device.user?.id || device.user.id === userId) localStorage.removeItem(deviceKey);
    } catch (_) { /* nothing stored */ }
  }
  window.PullTheoryHubSession = Object.freeze({
    showFailure(message) {
      const panel=document.querySelector('.hub-loading');if(!panel)return;
      panel.querySelector('strong').textContent=message;
      if(!panel.querySelector('button')){const retry=document.createElement('button');retry.type='button';retry.textContent='Retry';retry.onclick=()=>window.location.reload();panel.append(retry);}
      document.body.classList.add('hub-restoring');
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
    refresh(task) {
      if (!refreshPromise) {
        const pending = Promise.resolve().then(task).finally(() => {
          // An old account's completion cannot clear a newer refresh in flight.
          if (refreshPromise === pending) refreshPromise = null;
        });
        refreshPromise = pending;
      }
      return refreshPromise;
    },
    isExpiredRefresh(error) {
      return [401, 403].includes(error.status)
        || (error.status === 400 && expiredRefreshCodes.has(error.code));
    },
    read() {
      try {
        let session = JSON.parse(sessionStorage.getItem(key));
        if (!session?.access_token) {
          // Older invitation pages wrote a different key. Carry a single session
          // forward; the server still verifies its role before any hub opens.
          const candidates = legacyKeys.map(legacy => {
            try { return JSON.parse(sessionStorage.getItem(legacy)); } catch (_) { return null; }
          }).filter(value => value?.access_token);
          if (candidates.length && candidates.every(value => value.access_token === candidates[0].access_token)) {
            session = candidates[0];
            sessionStorage.setItem(key, JSON.stringify(session));
          }
        }
        removeLegacy();
        if (!session?.access_token) {
          // The tab lost its storage (Safari reload) but this device is still signed in.
          const device = readDevice();
          if (device) {
            session = device;
            sessionStorage.setItem(key, JSON.stringify(session));
          }
        }
        return session;
      } catch (_) {
        sessionStorage.removeItem(key);
        removeLegacy();
        return readDevice();
      }
    },
    /* After a "refresh token already used" answer: another tab (or the page
       before a reload) may already hold the newer session for this account. */
    recover(current) {
      const device = readDevice();
      return device?.user?.id && device.user.id === current?.user?.id
        && device.refresh_token !== current?.refresh_token ? device : null;
    },
    save(session) {
      let previous;
      try { previous = JSON.parse(sessionStorage.getItem(key)); } catch (_) { previous = null; }
      if (previous?.user?.id && session?.user?.id && previous.user.id !== session.user.id) {
        sessionEpoch++;
        refreshPromise = null;
        window.dispatchEvent(new Event("hub-session-cleared"));
      }
      removeLegacy();
      sessionStorage.setItem(key, JSON.stringify(session));
      writeDevice(session);
    },
    clear() {
      sessionEpoch++;
      refreshPromise = null;
      let signedIn;
      try { signedIn = JSON.parse(sessionStorage.getItem(key)); } catch (_) { signedIn = null; }
      clearDevice(signedIn?.user?.id);
      sessionStorage.removeItem(key);
      removeLegacy();
      window.dispatchEvent(new Event("hub-session-cleared"));
    },
  });
})();
