"""The panel's over/under maths (plan 21b section 10.4, plan 21 section 2.2).

    reference = best-guess row's price in pence  (none if missing, expired, or held)
    landed    = bid + shipping                   (only when both were read or typed)
    band      = max(10% of reference, 50p)
    no verdict if: no reference; the row is "Last known"; printing unproven and the priced rows
                   differ by more than 2x
    about right if |landed - reference| <= band; under if landed < reference - band; else over
    max bid   = reference - shipping, floored at 0 (shown whenever reference and shipping are known)

All money is whole pence (integers); no floating point. The shared cases live in
verdict_cases.json and must give the same answers in the web, iPhone and Android code.
"""
from __future__ import annotations

UNDER, OVER, ABOUT, NONE = "UNDER", "OVER", "ABOUT_RIGHT", "NONE"


def verdict(rows: list[dict], printing_proven: bool, bid_minor: int | None, shipping_minor: int | None) -> dict:
    """rows: [{"price_minor": int|None, "best_guess": bool, "expired": bool, "held": bool, "last_known": bool}]"""
    for name, v in (("bid_minor", bid_minor), ("shipping_minor", shipping_minor)):
        if v is not None and (not isinstance(v, int) or v < 0):
            raise ValueError(f"{name} must be whole pence, 0 or more")
    best = next((r for r in rows if r.get("best_guess")), rows[0] if rows else None)
    out = {"state": NONE, "reference_minor": None, "max_bid_minor": None, "landed_minor": None,
           "diff_minor": None, "reason": ""}
    if best is None or best.get("price_minor") is None or best.get("expired") or best.get("held"):
        out["reason"] = "no usable price for the best-guess printing"
        return out
    if best.get("last_known"):
        out["reason"] = "the price is a last-known figure"
        return out
    reference = int(best["price_minor"])
    out["reference_minor"] = reference
    if shipping_minor is not None:
        out["max_bid_minor"] = max(reference - shipping_minor, 0)
    priced = [int(r["price_minor"]) for r in rows if r.get("price_minor") is not None
              and not r.get("expired") and not r.get("held")]
    if not printing_proven and len(priced) > 1 and max(priced) > 2 * min(priced):
        out["reason"] = "printing not proven and the printings' prices differ by more than double"
        return out
    if bid_minor is None or shipping_minor is None:
        out["reason"] = "bid or shipping not known"
        return out
    landed = bid_minor + shipping_minor
    diff = landed - reference
    out["landed_minor"], out["diff_minor"] = landed, abs(diff)
    if abs(diff) * 10 <= reference or abs(diff) <= 50:   # within max(10% of reference, 50p)
        out["state"] = ABOUT
    elif diff < 0:
        out["state"] = UNDER
    else:
        out["state"] = OVER
    return out
