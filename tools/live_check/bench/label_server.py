"""Local labelling page for the Live Check benchmark (plan 21b section 6.1 step 2).

Serves label.html on 127.0.0.1 only. Reads the private benchmark folder (frames, spans,
the local card export) and appends labels to <bench>/labels/<folder>.jsonl.
Makes no database or internet calls. Standard library and Pillow only.

    python label_server.py [--port 8766] [--bench <folder>] [--who owner]
Then open http://127.0.0.1:8766/
"""
from __future__ import annotations

import argparse
import csv
import html
import io
import json
import sys
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    FRAME_RE, SHOWN, TAGS, all_folders, bench_root, latest_labels, list_frames, private_dir,
    read_jsonl, read_spans,
)
from labels import LabelError, append, validate  # noqa: E402

HERE = Path(__file__).resolve().parent
MAX_BODY = 64_000


def fold(text: str) -> str:
    """Lower-case, strip accents and punctuation so 'Pokémon' finds 'pokemon'."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return "".join(c if c.isalnum() else " " for c in text.lower())


class Catalogue:
    def __init__(self, path: Path):
        self.rows: list[dict] = []
        if path.exists():
            with open(path, newline="", encoding="utf-8") as fh:
                self.rows = list(csv.DictReader(fh))
        for r in self.rows:  # some provider names are stored HTML-escaped ("Ace &amp; Sabo")
            r["name"], r["set"] = html.unescape(r["name"]), html.unescape(r["set"])
        self.by_key = {r["ref_key"]: r for r in self.rows}
        self.text = [fold(" ".join((r["name"], r["set"], r["number"], r["set_id"], r.get("provider_id", ""))))
                     for r in self.rows]

    def search(self, q: str, game: str = "", language: str = "", limit: int = 60) -> list[dict]:
        words = fold(q).split()
        if not words:
            return []
        hits = []
        for row, text in zip(self.rows, self.text):
            if game and row["system_code"] != game:
                continue
            if language and row["language"] != language:
                continue
            padded = f" {text} "
            if all(w in text for w in words):
                # exact-word and number matches first
                score = sum(2 if f" {w} " in padded else 1 for w in words)
                hits.append((-score, row["release_date"] or "9999", row["name"], row))
        hits.sort(key=lambda h: h[:3])
        return [h[3] for h in hits[:limit]]


class State:
    def __init__(self, root: Path, who: str):
        self.root = root
        self.who = who
        self.labels_dir = private_dir("labels", root=root)
        self.catalogue = Catalogue(root / "reference_cards_export.csv")
        self.folders = all_folders(root)
        self.frames = {f: list_frames(root / f) for f in self.folders if (root / f).is_dir()}

    def spans(self, folder: str) -> list[dict]:
        path = self.root / "spans" / f"{folder}.csv"
        return read_spans(path) if path.exists() else []

    def labels(self, folder: str) -> dict[str, dict]:
        return latest_labels(read_jsonl(self.labels_dir / f"{folder}.jsonl"))


def make_handler(state: State):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the console quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, payload):
            self._send(code, json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")

        def do_GET(self):
            if not self._host_ok():
                return self._json(403, {"error": "local only"})
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path in ("/", "/label.html"):
                return self._send(200, (HERE / "label.html").read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/meta":
                folders = []
                for f in state.folders:
                    spans, labels = state.spans(f), state.labels(f)
                    folders.append({"folder": f, "spans": len(spans), "labelled": len(labels),
                                    "needs_owner": sum(1 for l in labels.values() if l.get("needs_owner"))})
                return self._json(200, {"folders": folders, "shown": SHOWN, "tags": TAGS, "who": state.who,
                                        "cards": len(state.catalogue.rows)})
            if url.path == "/api/spans":
                folder = q.get("folder", "")
                if folder not in state.folders:
                    return self._json(404, {"error": "unknown folder"})
                labels = state.labels(folder)
                frames = state.frames.get(folder, [])
                out = []
                for sp in state.spans(folder):
                    inside = [fr.path.name for fr in frames if sp["start_ms"] <= fr.ms <= sp["end_ms"]]
                    out.append({**sp, "frame_files": inside, "label": labels.get(sp["span_id"])})
                return self._json(200, out)
            if url.path == "/api/search":
                rows = state.catalogue.search(q.get("q", ""), q.get("game", ""), q.get("language", ""))
                return self._json(200, rows)
            if url.path == "/api/card":
                return self._json(200, state.catalogue.by_key.get(q.get("key", "")))
            if url.path.startswith("/frame/"):
                parts = [unquote(p) for p in url.path.split("/")[2:]]
                if len(parts) != 2 or parts[0] not in state.folders or not FRAME_RE.match(parts[1]):
                    return self._json(404, {"error": "not found"})
                path = state.root / parts[0] / parts[1]
                if not path.is_file():
                    return self._json(404, {"error": "not found"})
                width = int(q.get("w", "0") or 0)
                if width and 64 <= width <= 1280:
                    from PIL import Image
                    with Image.open(path) as im:
                        im = im.convert("RGB")
                        im = im.resize((width, round(im.height * width / im.width)), Image.BILINEAR)
                        buf = io.BytesIO()
                        im.save(buf, "JPEG", quality=85)
                    return self._send(200, buf.getvalue(), "image/jpeg")
                return self._send(200, path.read_bytes(), "image/jpeg")
            return self._json(404, {"error": "not found"})

        def do_POST(self):
            if not self._host_ok():
                return self._json(403, {"error": "local only"})
            # Same-origin only: the page posts JSON from this server.
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).hostname not in ("127.0.0.1", "localhost"):
                return self._json(403, {"error": "local only"})
            if urlparse(self.path).path != "/api/label":
                return self._json(404, {"error": "not found"})
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                return self._json(400, {"error": "bad size"})
            try:
                body = json.loads(self.rfile.read(length))
                folder = body.get("folder")
                if folder not in state.folders:
                    raise LabelError("unknown folder")
                span = next((s for s in state.spans(folder) if s["span_id"] == body.get("span_id")), None)
                if span is None:
                    raise LabelError("unknown span")
                body.setdefault("labelled_by", state.who)
                label = validate(body, span, set(state.catalogue.by_key))
            except (LabelError, json.JSONDecodeError, TypeError, AttributeError) as exc:
                return self._json(400, {"error": str(exc)})
            append(state.labels_dir / f"{folder}.jsonl", [label])
            return self._json(200, {"ok": True, "label": label})

    return Handler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--bench", type=Path)
    ap.add_argument("--who", default="owner", help="written as labelled_by on saves from the page")
    args = ap.parse_args(argv)
    state = State((args.bench or bench_root()).resolve(), args.who)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    print(f"Live Check labelling page: http://127.0.0.1:{args.port}/  ({len(state.catalogue.rows)} cards in the local export)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
