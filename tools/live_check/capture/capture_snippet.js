// Live Check benchmark capture (plan 21, WP-A). Method used on 30 Nov 2026.
//
// RULES: run only with the owner's yes for that session; the owner signs in to the
// stream site themselves; never click anything inside a show; never run two at once.
// Start frame_receiver.py first:  python -I frame_receiver.py <folder> 8765 <max_minutes>
// Then run this once in the show's page. It waits for the video, saves about 4 frames a
// second for DUR ms as JPEG (long side 1280), then tells the receiver to stop.
// Frames are the seller's raw video only: no chat, names or bid panel.
(() => {
  if (window.__lc && window.__lc.timer) clearInterval(window.__lc.timer);
  const DUR = 300000, U = 'http://127.0.0.1:8765/';
  const c = document.createElement('canvas');
  const g = c.getContext('2d', { willReadFrequently: true });
  const vid = () => [...document.querySelectorAll('video')].find(x => x.videoWidth > 0 && x.readyState >= 2);
  const S = window.__lc = { n: 0, sent: 0, errors: 0, skipped: 0, inflight: 0, done: false, t0: null, lastErr: '', vw: 0, vh: 0, waited: 0 };
  const stop = () => setTimeout(() => fetch(U + 'stop', { method: 'POST', body: 'x', mode: 'no-cors' }).catch(() => {}), 2000);
  S.timer = setInterval(() => {
    const v = vid();
    if (!S.t0) {
      if (!v) { if (++S.waited > 300) { clearInterval(S.timer); S.done = true; S.lastErr = 'no video'; stop(); } return; }
      S.t0 = performance.now(); S.vw = v.videoWidth; S.vh = v.videoHeight;
      const k = 1280 / Math.max(S.vw, S.vh); c.width = Math.round(S.vw * k); c.height = Math.round(S.vh * k);
    }
    const el = performance.now() - S.t0;
    if (el > DUR) { clearInterval(S.timer); S.done = true; stop(); return; }
    if (!v || S.inflight >= 3) { S.skipped++; return; }
    S.inflight++; const n = ++S.n;
    g.drawImage(v, 0, 0, c.width, c.height);
    // toDataURL encodes at once; canvas.toBlob was queued for seconds on this page.
    const d = c.toDataURL('image/jpeg', 0.78);
    const bin = atob(d.slice(d.indexOf(',') + 1));
    const u = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i);
    fetch(U + 'frame', { method: 'POST', body: u, headers: { 'content-type': 'image/jpeg', 'x-frame': n + '_' + Math.round(el) } })
      .then(r => { r.ok ? S.sent++ : S.errors++; })
      .catch(e => { S.errors++; S.lastErr = e.message; })
      .finally(() => { S.inflight--; });
  }, 250);
  return 'armed';
})();
