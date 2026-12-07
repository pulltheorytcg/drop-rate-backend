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


# Step 2 redo (lead, 7 Dec 2026): the first measure kept wrong accepts at 17.6% on the held-out scans.
# Rules measured side by side, each chosen on the tuning scans and quoted on the held-out scans:
#   any            today's rule (one card: floor; several: art margin)
#   unique         only a number with exactly one printing in our data (one picture: the floor)
#   distinct       as "any", but never between versions of one card (top two share a name: abstain)
#   distinct_orb   "distinct", and ORB feature matching must pick the same picture
# Speed check 7 Dec 2026 (four locked numbers held back: every reference was one card's printings).
# Both are "distinct_orb" elsewhere; when every reference is one card (lead, 7 Dec: "right" is the right
# PRINTING, a wrong version shown first is wrong):
#   one_card_version  the version is decided as today: the art region leads by the margin, ORB agrees,
#                     and the card clears the floor; right only when that printing is the seller's
#                     (scans whose truth is known by name only cannot show the printing: never right)
#   one_card_open     the card clears the floor and is shown with its version left open (no printing
#                     pre-picked; needs the scanner to show the choices): right when the number is
RULES = ("any", "unique", "distinct", "distinct_orb", "one_card_version", "one_card_open")
ONE_CARD_RULES = ("one_card_version", "one_card_open")


def picture_accepts(row: Mapping[str, Any], margin: float, floor: float, rule: str = "any") -> bool:
    if not row.get("references"):
        return False
    if row["references"] == 1:
        return (row.get("whole_top") or 0) >= floor
    if rule in ONE_CARD_RULES and row.get("all_same_name"):
        if (row.get("whole_top") or 0) < floor:
            return False
        return rule == "one_card_open" or (bool(row.get("orb_agrees")) and (row.get("art_margin") or 0) >= margin)
    if rule == "unique":
        return False
    # Replay of 7 Dec 2026 (run 24248231): elsewhere the one-card rules ARE "distinct_orb"; they had fallen
    # through to "any" here and accepted a wrong number with ORB disagreeing.
    if rule in ("distinct", "distinct_orb", *ONE_CARD_RULES) and row.get("top2_same_name"):
        return False
    if rule in ("distinct_orb", *ONE_CARD_RULES) and not row.get("orb_agrees"):
        return False
    return (row.get("art_margin") or 0) >= margin


def picture_right(row: Mapping[str, Any], rule: str = "any") -> bool:
    """The picture's pick is the seller's card (for one reference: that reference). On one card's
    printings: "one_card_open" shows no version (right when the number is); "one_card_version" is right
    only when its art pick is the seller's printing, known by the printing itself."""
    if rule in ONE_CARD_RULES and row.get("all_same_name") and (row.get("references") or 0) > 1:
        return rule == "one_card_open" or (bool(row.get("art_pick_truth")) and not row.get("truth_by_name"))
    return bool(row.get("art_pick_truth") if (row.get("references") or 0) > 1 else row.get("whole_pick_truth"))


def grid(rows: Sequence[Mapping[str, Any]], rule: str = "any") -> dict[str, Any]:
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
                elif picture_accepts(r, margin, floor, rule):
                    accepted += 1
                    right += bool(r.get("number_right")) and picture_right(r, rule)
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


def threshold(key: str) -> tuple[float, float]:
    """(margin, floor) from a grid key such as "margin_0.03_floor_0.5"."""
    _, margin, _, floor = key.split("_")
    return float(margin), float(floor)


def wrong_picks(rows: Sequence[Mapping[str, Any]], key: str | None, rule: str) -> list[dict[str, Any]]:
    """The picture's wrong accepts at a threshold: what was picked against the truth, and whether it was
    the same card in another version, a different card, or a wrong number."""
    if not key:
        return []
    margin, floor = threshold(key)
    out = []
    for r in rows:
        if r.get("name_ok") or not picture_accepts(r, margin, floor, rule):
            continue
        if r.get("number_right") and picture_right(r, rule):
            continue
        picked = name_key(r.get("pick_name"))
        truth_key = name_key(r.get("truth_name"))
        same = bool(picked) and bool(truth_key) and (picked in truth_key or truth_key in picked)
        out.append({"run": r.get("run"), "game": r.get("game"), "truth": r.get("truth_number"),
                    "truth_name": r.get("truth_name"), "picked": r.get("pick_number"),
                    "picked_name": r.get("pick_name"),
                    "kind": "WRONG_NUMBER" if not r.get("number_right") else ("VERSION" if same else "DIFFERENT_CARD"),
                    "references": r.get("references"), "art_margin": r.get("art_margin"),
                    "orb_agrees": r.get("orb_agrees")})
    return out


def rule_report(tuning_rows: Sequence[Mapping[str, Any]], held_rows: Sequence[Mapping[str, Any]],
                gate: float) -> dict[str, Any]:
    """Each rule: the threshold chosen on the tuning scans, its held-out result and held-out wrong picks."""
    out = {}
    for rule in RULES:
        tuning, held = grid(tuning_rows, rule), grid(held_rows, rule)
        chosen = choose(tuning, gate)
        out[rule] = {"chosen_on_tuning": chosen, "tuning_at_chosen": tuning.get(chosen) if chosen else None,
                     "held_out_at_chosen": held.get(chosen) if chosen else None,
                     "held_out_wrong_picks": wrong_picks(held_rows, chosen, rule)}
    return out


def measure(card, refs: Sequence[Mapping[str, Any]], pictures: Mapping[str, bytes], embedder, art_crop,
            truth: Mapping[str, Any], orb: tuple | None = None) -> dict[str, Any]:
    """Picture fields for one scan: similarities of the photo's card to each same-number reference."""
    import io  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415
    whole_vec, art_vec = embedder.embed(card), embedder.embed(art_crop(card))
    whole, art, inliers, truth_at = {}, {}, {}, {}
    photo_orb = orb[0](card) if orb else None
    for i, ref in enumerate(refs[:MAX_REFERENCES]):
        blob = pictures.get(ref["image_url"])
        if blob is None:
            continue
        with Image.open(io.BytesIO(blob)) as raw:
            picture = raw.convert("RGB")
            whole[i] = float(embedder.embed(picture) @ whole_vec)
            art[i] = float(embedder.embed(art_crop(picture)) @ art_vec)
            if orb:
                inliers[i] = float(orb[1](orb[0](picture), photo_orb)[0])
        truth_at[i] = ref_is_truth(ref, truth)
    whole_pick, whole_top, whole_margin = best(whole)
    art_pick, art_top, art_margin = best(art)
    order = sorted(art, key=lambda i: (-art[i], i))
    top2_same = len(order) > 1 and name_key(refs[order[0]].get("name")) == name_key(refs[order[1]].get("name"))
    all_same = len(whole) > 1 and len({name_key(refs[i].get("name")) for i in whole}) == 1
    orb_pick = best(inliers)[0] if inliers else None
    picked_at = art_pick if len(whole) > 1 else whole_pick
    pick = refs[picked_at] if picked_at is not None else {}
    return {"references": len(whole), "truth_among_references": any(truth_at.values()),
            "truth_by_name": not (truth.get("truth_provider_ids") or truth.get("truth_image_urls")),
            "whole_top": whole_top, "whole_margin": whole_margin, "art_margin": art_margin,
            "whole_pick_truth": truth_at.get(whole_pick), "art_pick_truth": truth_at.get(art_pick),
            "top2_same_name": top2_same, "all_same_name": all_same, "orb_agrees": orb_pick is not None and orb_pick == art_pick,
            "pick_name": pick.get("name"), "pick_number": pick.get("card_number"),
            "truth_name": truth.get("truth_name")}
