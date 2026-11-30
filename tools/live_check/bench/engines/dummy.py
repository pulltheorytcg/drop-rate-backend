"""A stand-in engine that always answers "Not sure". Proves score.py runs end to end.

Engine interface used by score.py (the real engine in WP-B must follow it):

    make_engine() -> object with
        name: str
        version: str
        reset() -> None                      # new session (start of a folder or split)
        look(image_path, t_ms) -> dict|None  # one look, as the service would see it
            None means "sent nothing new" (the panel keeps what it shows). Otherwise:
            {"decision": "EXACT" | "ARTWORK" | "UNSURE" | "NO_CARD" | "NOT_IN_CATALOGUE",
             "ref_keys": [...],          # EXACT: exactly one; ARTWORK: the printings shown
             "server_ms": float}         # optional; the engine's own processing time
"""
from __future__ import annotations


class AlwaysUnsure:
    name = "dummy-always-unsure"
    version = "1"

    def reset(self) -> None:
        pass

    def look(self, image_path, t_ms: int) -> dict:
        return {"decision": "UNSURE", "ref_keys": [], "server_ms": 0.0}


def make_engine() -> AlwaysUnsure:
    return AlwaysUnsure()
