"""Local-only receiver for Live Check benchmark frames (plan 21, WP-A trial).

Listens on 127.0.0.1 only. Accepts JPEG frames posted by a page the owner is
watching and writes them to a folder in the private benchmark folder (see
../paths.py; never inside the repository). Nothing leaves this PC.

Capturing needs a fresh yes from the owner for that session (plan 21 section 0.4).

Usage: python frame_receiver.py <out_folder_name> [port] [max_minutes]
Stops by itself after max_minutes, or on POST /stop.
"""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from paths import private_dir  # noqa: E402  (repo copy: writes to the private folder, never the repo)

ALLOWED_ORIGIN = "https://www.whatnot.com"
MAX_FRAME_BYTES = 400_000
MAX_TOTAL_BYTES = 600_000_000

out_dir = private_dir(sys.argv[1] if len(sys.argv) > 1 else "trial")
port = int(sys.argv[2]) if len(sys.argv) > 2 else 8765
max_minutes = float(sys.argv[3]) if len(sys.argv) > 3 else 12
state = {"frames": 0, "bytes": 0, "started": time.time(), "first": None, "last": None}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep the connection open between frames

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "content-type, x-frame")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")

    def _reply(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._reply(200, {**state, "folder": str(out_dir)})

    def do_POST(self):
        if self.path.startswith("/stop"):
            self._reply(200, state)
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        length = int(self.headers.get("Content-Length") or 0)
        if not self.path.startswith("/frame") or length <= 0 or length > MAX_FRAME_BYTES:
            self._reply(400, {"error": "bad request"})
            return
        data = self.rfile.read(length)
        if data[:2] != b"\xff\xd8" or state["bytes"] + length > MAX_TOTAL_BYTES:
            self._reply(400, {"error": "not a jpeg or over the size cap"})
            return
        # Frame number and time arrive in the x-frame header ("n_t") so the URL
        # stays constant and the browser's permission check is cached.
        tag = self.headers.get("x-frame") or ""
        query = self.path.partition("?")[2]
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        if "_" in tag and tag.replace("_", "").isdigit():
            seq, t_ms = (int(x) for x in tag.split("_", 1))
        else:
            seq = int(params.get("n", state["frames"]))
            t_ms = int(params.get("t", 0))
        (out_dir / f"f{seq:06d}_{t_ms:09d}.jpg").write_bytes(data)
        state["frames"] += 1
        state["bytes"] += length
        state["first"] = state["first"] or time.time()
        state["last"] = time.time()
        self._reply(200, {"ok": True, "frames": state["frames"]})

    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
threading.Timer(max_minutes * 60, server.shutdown).start()
print(f"receiving into {out_dir} on 127.0.0.1:{port} for up to {max_minutes} min", flush=True)
server.serve_forever()
print(json.dumps(state), flush=True)
