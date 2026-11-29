"""Overall time limits for the endpoints a person waits on (plan 17 WP-B).

On 29 Nov 2026 the database restarted mid-test and scans, "Add to
collection" and sign-in then hung for minutes with no answer. Each of these
requests now has one deadline, below the phone's own timeout, after which the
server answers 504 with a plain message and releases its connections.

Limits are generous on a healthy day (a scan is about 20 s) and only cut a
request that is already lost.
"""
from __future__ import annotations

REQUEST_TOO_SLOW = "That took too long. Please try again."

# (method, exact path) -> seconds. Exact paths only: nothing else is limited.
DEADLINES: dict[tuple[str, str], float] = {
    ("POST", "/api/v1/recognition/resolve"): 55.0,        # phone aborts at 70 s
    ("POST", "/api/v1/grading-certificates/scan"): 50.0,
    ("POST", "/api/v1/owner/books/recognize"): 85.0,      # phone aborts at 100 s
    ("POST", "/api/v1/owner/recognition-intake"): 20.0,
    ("POST", "/api/v1/public/owner-session"): 15.0,
    ("GET", "/api/v1/catalogue-browser/products"): 12.0,
    ("GET", "/api/v1/access/me"): 12.0,
}


def request_deadline_seconds(method: str, path: str) -> float | None:
    return DEADLINES.get((method.upper(), path.rstrip("/") or "/"))
