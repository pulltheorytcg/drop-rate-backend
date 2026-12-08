/* Stream probe (8 Dec 2026, early-sheet spike). Runs the probe a few times and shows, per event, the delay
   buffering added: (arrival - emit) minus the same for the first event. Pass: every "free" within 300 ms. */
(() => {
  const out = document.getElementById("probe-out");
  const summary = document.getElementById("probe-summary");
  const LIMIT_MS = 300;

  function parse(buffer, onEvent) {
    let index;
    while ((index = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, index); buffer = buffer.slice(index + 2);
      const data = block.split("\n").filter(line => line.startsWith("data:")).map(line => line.slice(5).trim()).join("");
      if (data) { try { onEvent(JSON.parse(data)); } catch (_) { /* not a probe event */ } }
    }
    return buffer;
  }

  /* The app's own signed-in session on this device (hub-session.js): founder and test accounts only. */
  async function token() {
    const hub = window.PullTheoryHubSession;
    let session = hub && hub.read();
    if (!session || !session.access_token) return null;
    try {
      const claims = JSON.parse(atob(session.access_token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
      if (Number(claims.exp) * 1000 <= Date.now() + 5000 && hub.refresh) session = await hub.refresh();
    } catch (_) { /* use the session as it is */ }
    return session && session.access_token;
  }

  async function once(round, access) {
    const started = performance.now();
    const response = await fetch(`/api/v1/diagnostics/stream-probe?free_ms=1500&result_ms=4000&pad=2048&r=${round}`,
      {cache: "no-store", headers: {Accept: "text/event-stream", Authorization: "Bearer " + access}});
    if (response.status === 401) throw new Error("not signed in: open the app and sign in, then reload this page");
    if (response.status === 404) throw new Error("not available for this account, or the probe is switched off");
    if (!response.ok) throw new Error("HTTP " + response.status);
    const seen = {};
    if (!response.body || !response.body.getReader) {
      const text = await response.text();               // no streaming: everything arrives at the end
      const at = performance.now() - started;
      parse(text + "\n\n", e => { seen[e.event] = {emit: e.emit_ms, arrive: at}; });
      return {seen, streamed: false};
    }
    const reader = response.body.getReader(), decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const {value, done} = await reader.read();
      if (done) break;
      const at = performance.now() - started;
      buffer = parse(buffer + decoder.decode(value, {stream: true}), e => { seen[e.event] = {emit: e.emit_ms, arrive: at}; });
    }
    return {seen, streamed: true};
  }

  async function run() {
    const rows = [];
    const access = await token();
    if (!access) {
      summary.textContent = "Sign in to the app on this device first, then reload this page.";
      summary.dataset.result = "signed-out";
      return;
    }
    out.textContent = "Running 5 probes…\n" + navigator.userAgent + "\n\n";
    for (let round = 1; round <= 5; round++) {
      try {
        const {seen, streamed} = await once(round, access);
        const base = seen.hello ? seen.hello.arrive - seen.hello.emit : 0;
        const added = name => seen[name] ? Math.round(seen[name].arrive - seen[name].emit - base) : null;
        const row = {round, streamed, free_added_ms: added("free"), result_added_ms: added("result"),
                     free_arrived_ms: seen.free ? Math.round(seen.free.arrive) : null};
        rows.push(row);
        out.textContent += JSON.stringify(row) + "\n";
      } catch (error) {
        rows.push({round, error: String(error)});
        out.textContent += `round ${round}: ${error}\n`;
      }
    }
    const frees = rows.map(r => r.free_added_ms).filter(v => v !== null && v !== undefined);
    const pass = frees.length === rows.length && frees.every(v => v <= LIMIT_MS) && rows.every(r => r.streamed);
    const sorted = [...frees].sort((a, b) => a - b);
    const p50 = sorted.length ? sorted[Math.floor(sorted.length / 2)] : "-";
    const p95 = sorted.length ? sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * 0.95))] : "-";
    summary.textContent = `${pass ? "PASS" : "FAIL"}: "free" arrived within ${LIMIT_MS} ms of being sent on `
      + `${frees.filter(v => v <= LIMIT_MS).length} of ${rows.length} rounds. Added delay p50 ${p50} ms, p95 ${p95} ms, `
      + `largest ${frees.length ? Math.max(...frees) : "-"} ms.`;
    summary.dataset.result = pass ? "pass" : "fail";
    window.streamProbeResult = {pass, rows, userAgent: navigator.userAgent};
  }

  document.getElementById("probe-run").addEventListener("click", run);
})();
