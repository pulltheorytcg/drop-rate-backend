"""Where the private Live Check footage lives, and a guard so nothing private lands in git.

The footage (frames, labels, the card export, run records) is private test data with
sellers' faces in it. It lives OUTSIDE every repository, by default in the folder
`live-check-benchmark` next to the repository checkout:

    C:\\Users\\daiya\\Documents\\Drop Rate\\live-check-benchmark

Set LIVE_CHECK_BENCH_DIR to use another folder. Every tool that writes private data
calls `private_dir()`, which refuses a folder inside this repository.
"""
from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BENCH = REPO_ROOT.parent / "live-check-benchmark"


def bench_root() -> Path:
    raw = os.environ.get("LIVE_CHECK_BENCH_DIR")
    return Path(raw).resolve() if raw else DEFAULT_BENCH.resolve()


def is_inside_repo(path: Path) -> bool:
    try:
        Path(path).resolve().relative_to(REPO_ROOT)
        return True
    except ValueError:
        return False


def private_dir(*parts: str, root: Path | None = None) -> Path:
    """Return (and create) a folder for private data, refusing anything inside the repo."""
    base = Path(root).resolve() if root else bench_root()
    target = base.joinpath(*parts)
    if is_inside_repo(target):
        raise SystemExit(f"refusing to write private benchmark data inside the repository: {target}")
    target.mkdir(parents=True, exist_ok=True)
    return target
