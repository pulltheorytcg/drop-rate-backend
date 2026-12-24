"""Demo rig server: the real app pages and /assets, no database, no providers.

Serves the pages exactly as backend/app/main.py stamps them (new light look on),
and nothing under /api: the recording browser answers those from made-up files.
Run: python tools/demo_video/server.py  (listens on 127.0.0.1:8765)
"""
from __future__ import annotations

import sys
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app.ui_shell import mark_postage_labels, stamp_public, stamp_shell  # noqa: E402

STATIC = ROOT / "backend" / "app" / "static"
app = FastAPI()


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


@app.get("/owner")
async def owner() -> HTMLResponse:
    html = stamp_shell(_read("owner.html"), enabled=True, shop=True, collect=True, sell=True)
    return HTMLResponse(mark_postage_labels(html, enabled=True))


@app.get("/seller-hub")
async def landing() -> HTMLResponse:
    return HTMLResponse(stamp_public(_read("seller-hub-launch.html"), enabled=True, kind="landing"))


@app.get("/owner/join")
async def join() -> HTMLResponse:
    return HTMLResponse(stamp_public(_read("owner-join.html"), enabled=True, kind="auth"))


@app.api_route("/api/{rest:path}", methods=["GET", "POST", "PATCH", "PUT", "DELETE"])
async def no_api(rest: str) -> JSONResponse:
    return JSONResponse({"detail": "demo rig: not mocked", "path": rest}, status_code=599)


app.mount("/demo-media", StaticFiles(directory=Path(__file__).parent / "pictures"), name="media")
app.mount("/assets", StaticFiles(directory=STATIC), name="assets")

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
