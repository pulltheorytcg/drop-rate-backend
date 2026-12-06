"""Download the published PP-OCRv4 English recogniser weights for the training image (6 Dec 2026).

The first build stalled for 15+ minutes inside a plain urlretrieve with no timeout. This version:
every read has a timeout, a dropped or stalled download resumes where it stopped (HTTP Range),
each source gets a few attempts, progress is printed, and the file must match the pinned sha256
whichever source it came from. If every source fails, the build stops with a clear message.

Sources, in order: STRIP_WEIGHTS_MIRROR_URL when set (a copy we host ourselves), the published
URL, then the same Baidu bucket under its path-style host name. Standard library only.
"""
from __future__ import annotations

import hashlib
import os
import sys
import tarfile
import time
import urllib.error
import urllib.request

PUBLISHED_URL = "https://paddleocr.bj.bcebos.com/PP-OCRv4/english/en_PP-OCRv4_rec_train.tar"
PATH_STYLE_URL = "https://bj.bcebos.com/paddleocr/PP-OCRv4/english/en_PP-OCRv4_rec_train.tar"
WANT_SHA256 = "5f1044f65356ce2a431e27bb127936c16667c697263333cb8630f3f980dabc8c"
READ_TIMEOUT_SECONDS = 60
ATTEMPTS_PER_SOURCE = 4
CHUNK = 1 << 20


class SourceFailed(Exception):
    pass


def sources(env: dict | None = None) -> list[str]:
    env = os.environ if env is None else env
    mirror = str(env.get("STRIP_WEIGHTS_MIRROR_URL") or "").strip()
    out = [mirror] if mirror.startswith("https://") else []
    return out + [u for u in (PUBLISHED_URL, PATH_STYLE_URL) if u not in out]


def sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def download(url: str, path: str, *, opener=urllib.request.urlopen, sleep=time.sleep, log=print) -> None:
    """Fetch url into path, resuming after a drop; raise SourceFailed after the attempts run out."""
    last = "no attempt"
    for attempt in range(1, ATTEMPTS_PER_SOURCE + 1):
        have = os.path.getsize(path) if os.path.exists(path) else 0
        request = urllib.request.Request(url, headers={"User-Agent": "strip-training-build",
                                                       **({"Range": f"bytes={have}-"} if have else {})})
        try:
            with opener(request, timeout=READ_TIMEOUT_SECONDS) as response:
                status = getattr(response, "status", 200)
                if have and status != 206:        # the server ignored the range: start again
                    have = 0
                total = have + int(response.headers.get("Content-Length") or 0)
                with open(path, "ab" if have else "wb") as handle:
                    done, next_report = have, 0.1
                    while True:
                        block = response.read(CHUNK)
                        if not block:
                            break
                        handle.write(block)
                        done += len(block)
                        if total and done / total >= next_report:
                            log(f"weights: {done * 100 // total}% of {total // (1 << 20)} MB from {url}")
                            next_report += 0.1
            if total and os.path.getsize(path) < total:
                raise SourceFailed(f"short read {os.path.getsize(path)} of {total}")
            return
        except (OSError, urllib.error.URLError, SourceFailed) as exc:   # timeouts are OSError
            last = f"{type(exc).__name__}: {exc}"
            log(f"weights: attempt {attempt} of {ATTEMPTS_PER_SOURCE} from {url} failed ({last})")
            sleep(min(30, 5 * attempt))
    raise SourceFailed(last)


def fetch(path: str = "/tmp/rec.tar", env: dict | None = None, **kwargs) -> str:
    """Download from the first source that gives the pinned file; return the source used."""
    errors = []
    for url in sources(env):
        if os.path.exists(path):
            os.remove(path)
        try:
            download(url, path, **kwargs)
        except SourceFailed as exc:
            errors.append(f"{url}: {exc}")
            continue
        got = sha256_of(path)
        if got == WANT_SHA256:
            return url
        errors.append(f"{url}: checksum {got} is not the pinned {WANT_SHA256}")
    raise SystemExit("Could not download the PP-OCRv4 recogniser weights from any source:\n  "
                     + "\n  ".join(errors)
                     + "\nRetry the build, or set STRIP_WEIGHTS_MIRROR_URL to a copy of the same file.")


def main() -> int:
    path = "/tmp/rec.tar"
    used = fetch(path)
    print(f"weights: checksum ok from {used}")
    with tarfile.open(path) as archive:
        archive.extractall("/opt/models", filter="data")
    os.remove(path)
    if not os.path.exists("/opt/models/en_PP-OCRv4_rec_train/best_accuracy.pdparams"):
        raise SystemExit("The weights archive did not contain best_accuracy.pdparams")
    return 0


if __name__ == "__main__":
    sys.exit(main())
