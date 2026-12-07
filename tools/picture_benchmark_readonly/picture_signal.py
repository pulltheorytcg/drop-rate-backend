"""Recall step 2, measured (Plan 25, 6 Dec 2026): the picture as the second signal among same-number cards.

Once the free reader has a valid number, the candidates are only the cards with that number
(different sets, printings, versions and languages share numbers). The photo's card is compared
with each one's reference picture by DINOv2: on the whole card, and on the art region, which is
the part that differs between versions (this also measures the version fix, Plan 25 (f)).

Rule measured, at a grid of thresholds:
  * one card with that number: accept when the whole-card similarity clears FLOOR;
  * several: accept the art region's best when it leads the next by MARGIN.
The free reader then answers when the name agrees (today's rule) OR the picture accepts.
Thresholds are chosen on the tuning scans and quoted on the held-out scans (recall_replay).
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

MARGINS = (0.02, 0.03, 0.05, 0.08)
FLOORS = (0.50, 0.60, 0.70)
MAX_REFERENCES = 12

REFS_SQL = """
select distinct on (image_url) card_number, name, language, provider_id, image_url
from tcg.reference_cards
where upper(card_number) = any($1::text[]) and image_url like 'https://%'
order by image_url, provider_id
limit 40
"""


# Step 5 (overnight 6-7 Dec): no valid number, but a name read. Candidates are the library cards with
# exactly that name (any game); the picture must pick one by the same margin / floor.
NAME_REFS_SQL = """
select distinct on (image_url) card_number, name, language, provider_id, image_url
from tcg.reference_cards
where lower(name) = any($1::text[]) and image_url like 'https://%'
order by image_url, provider_id
limit 40
"""


def candidate_names(name_text: str) -> list[str]:
    """The name lines worth looking up: lower-cased, 3 to 40 characters, at most four."""
    out = []
    for line in str(name_text or "").split("|"):
        line = " ".join(line.split()).strip().lower()
        if 3 <= len(line) <= 40 and line not in out:
            out.append(line)
    return out[:4]


def name_key(value: object) -> str:
    return re.sub(r"[^0-9a-z぀-ヿ㐀-鿿]", "", str(value or "").casefold())


def number_forms(number: str, fraction_variants) -> list[str]:
    """The stored forms of one number to look up (fractions with and without zero padding)."""
    number = str(number or "").upper()
    return list(dict.fromkeys(fraction_variants(number) if "/" in number else [number]))


def ref_is_truth(ref: Mapping[str, Any], truth: Mapping[str, Any]) -> bool:
    """This reference picture is the seller's card: its mapped library printing, or the picture the scan
    showed for the card the seller chose. Only when neither is known is the same name accepted (that
    cannot tell versions apart, so the report counts those scans separately: truth_by_name)."""
    mapped = {str(p) for p in (truth.get("truth_provider_ids") or [])}
    shown = {str(u) for u in (truth.get("truth_image_urls") or []) if u}
    if mapped or shown:
        return str(ref.get("provider_id") or "") in mapped or str(ref.get("image_url") or "") in shown
    a, b = name_key(ref.get("name")), name_key(truth.get("truth_name"))
    return len(a) >= 3 and len(b) >= 3 and (a in b or b in a)


def best(scores: Mapping[int, float]) -> tuple[int | None, float | None, float | None]:
    """(index, score, margin over the next) of the top score."""
    if not scores:
        return None, None, None
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    margin = ordered[0][1] - ordered[1][1] if len(ordered) > 1 else None
    return ordered[0][0], ordered[0][1], margin


def picture_accepts(row: Mapping[str, Any], margin: float, floor: float) -> bool:
    if not row.get("references"):
        return False
    if row["references"] == 1:
        return (row.get("whole_top") or 0) >= floor
    return (row.get("art_margin") or 0) >= margin


def picture_right(row: Mapping[str, Any]) -> bool:
    """The picture's pick is the seller's card (for one reference: that reference)."""
    return bool(row.get("art_pick_truth") if (row.get("references") or 0) > 1 else row.get("whole_pick_truth"))


def grid(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Accepted / right / wrong for name-or-picture at each threshold pair, on the rows given.

    rows: every scan with "number_right", "name_ok" and, where a valid number was read, the picture
    fields. An answer is right when the number is right and, if the picture chose, its pick is right."""
    out: dict[str, Any] = {}
    name_only = [r for r in rows if r.get("name_ok")]
    out["name_only"] = {"accepted": len(name_only), "right": sum(bool(r.get("number_right")) for r in name_only)}
    for margin in MARGINS:
        for floor in FLOORS:
            accepted = right = 0
            for r in rows:
                if r.get("name_ok"):
                    accepted += 1
                    right += bool(r.get("number_right"))
                elif picture_accepts(r, margin, floor):
                    accepted += 1
                    right += bool(r.get("number_right")) and picture_right(r)
            out[f"margin_{margin}_floor_{floor}"] = {
                "accepted": accepted, "right": right, "wrong": accepted - right,
                "wrong_rate": round((accepted - right) / accepted, 3) if accepted else None}
    return out


def combined_grid(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Everything the free reader would answer at each threshold pair: the name (today), the picture
    among same-number cards (step 2), and the picture among same-name cards when no number was read
    (step 5, the fields prefixed "name_"). Right first is counted out of ALL scans."""
    out: dict[str, Any] = {}
    for margin in MARGINS:
        for floor in FLOORS:
            accepted = right = by_name_route = 0
            for r in rows:
                if r.get("name_ok"):
                    accepted += 1
                    right += bool(r.get("number_right"))
                elif picture_accepts(r, margin, floor):
                    accepted += 1
                    right += bool(r.get("number_right")) and picture_right(r)
                else:
                    route = {k[5:]: v for k, v in r.items() if k.startswith("name_") and k != "name_ok"}
                    if route and picture_accepts(route, margin, floor):
                        accepted += 1
                        by_name_route += 1
                        right += picture_right(route)
            out[f"margin_{margin}_floor_{floor}"] = {
                "accepted": accepted, "right": right, "wrong": accepted - right, "by_name_route": by_name_route,
                "wrong_rate": round((accepted - right) / accepted, 3) if accepted else None,
                "right_first_of_all": round(right / len(rows), 3) if rows else None}
    return out


def choose(tuning: Mapping[str, Any], gate: float) -> str | None:
    """The tuning-set threshold pair answering most scans with wrong answers under the gate."""
    fits = [(v["accepted"], -(v["wrong"] or 0), k) for k, v in tuning.items()
            if k.startswith("margin_") and v["accepted"] and (v["wrong_rate"] or 0) < gate]
    return max(fits)[2] if fits else None


def measure(card, refs: Sequence[Mapping[str, Any]], pictures: Mapping[str, bytes], embedder, art_crop,
            truth: Mapping[str, Any]) -> dict[str, Any]:
    """Picture fields for one scan: similarities of the photo's card to each same-number reference."""
    import io  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415
    whole_vec, art_vec = embedder.embed(card), embedder.embed(art_crop(card))
    whole, art, truth_at = {}, {}, {}
    for i, ref in enumerate(refs[:MAX_REFERENCES]):
        blob = pictures.get(ref["image_url"])
        if blob is None:
            continue
        with Image.open(io.BytesIO(blob)) as raw:
            picture = raw.convert("RGB")
            whole[i] = float(embedder.embed(picture) @ whole_vec)
            art[i] = float(embedder.embed(art_crop(picture)) @ art_vec)
        truth_at[i] = ref_is_truth(ref, truth)
    whole_pick, whole_top, whole_margin = best(whole)
    art_pick, art_top, art_margin = best(art)
    return {"references": len(whole), "truth_among_references": any(truth_at.values()),
            "truth_by_name": not (truth.get("truth_provider_ids") or truth.get("truth_image_urls")),
            "whole_top": whole_top, "whole_margin": whole_margin, "art_margin": art_margin,
            "whole_pick_truth": truth_at.get(whole_pick), "art_pick_truth": truth_at.get(art_pick)}
