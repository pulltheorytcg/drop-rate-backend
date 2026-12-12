"""Founders' bench labels as a second truth source beside the seller's kept answers (lead, 11 Dec 2026).

A founder looks at a kept scan photo on the bench page and taps what the card truly is
(tcg.recognition_bench_labels, migration 20261208150000). This module turns the founders' CURRENT labels into truth rows
of the same shape as tcg.benchmark_kept_answers, with the kept answers' exclusions, and merges the two sources:

* Only labels that tcg.recognition_bench_label_trusted() passes count (not a possible picture tap, not a recheck that
  differs from one: those wait for the third answer).
* Level: a PRINTING label is truth for the card and the printing; a CARD label for the card only (truth_level CARD:
  no printing ids, so no method can be scored right or wrong on the printing).
* NOT_IN_CATALOGUE and CANT_TELL are not truth.
* Two founders who name different cards: disputed, out. A trusted label that names a different card (or, where both
  name a printing that can be compared, a different printing) from the seller's confirmation: disputed, out.
* Same exclusions as the kept answers: pane checks, CardSight-assisted (the seller's answer, or the label picked a
  CardSight candidate). The printing-unknown cards count at card level only (Fable, 11 Dec). The 8 Dec rank-bug window excludes only a label itself made in it
  (lead, 11 Dec): a label on a scan whose seller confirmation was bugged is the remedy and counts, even where it
  differs from that confirmation.

Pure: the database reads are in scan_bench.run; everything here is tested without a database.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any, Callable, Iterable, Mapping, Sequence

# The founders' current labels on the scans given, with the one trust test every read uses (20261209100000).
LABELS_SQL = """
select l.id, l.run_id, l.level, l.catalogue_id, l.provider, l.provider_id, l.game, l.card_number, l.card_name,
       l.labelled_by, l.labelled_at, l.queue_reason, l.picked_from, l.picked_via,
       tcg.recognition_bench_label_trusted(l.id) as trusted
from tcg.recognition_bench_label_current l
where l.run_id = any($1::uuid[])
"""
# The printings the labels name, by catalogue id (direct, through the scan's candidate, or through a verified mapping).
CATALOGUE_SQL = """
select cp.id as catalogue_id, cp.card_number, cp.name, cp.language, cp.game, pr.system_code,
       coalesce((select array_agg(distinct m.provider_id) from tcg.provider_catalogue_mappings m
                 where m.catalogue_id = cp.id and m.provider_id is not null), '{}'::text[]) as provider_ids
from tcg.catalogue_products cp
left join tcg.catalogue_product_profiles pr on pr.catalogue_id = cp.id
where cp.id = any($1::uuid[])
"""
MAPPING_SQL = """
select distinct on (m.source_provider, m.provider_id) m.source_provider as provider, m.provider_id, m.catalogue_id
from tcg.provider_catalogue_mappings m
where m.provider_id = any($1::text[]) and m.provider_entity_type = 'CARD_PRINTING' and m.match_status = 'VERIFIED'
order by m.source_provider, m.provider_id, m.catalogue_id
"""
REFERENCE_SQL = """
select provider, provider_id, system_code, language, image_url, card_number, name
from tcg.reference_cards
where provider_id = any($1::text[])
"""
SQL = (LABELS_SQL, CATALOGUE_SQL, MAPPING_SQL, REFERENCE_SQL)

TRUTH_LEVELS = ("PRINTING", "CARD")
NOT_A_CARD = ("NOT_IN_CATALOGUE", "CANT_TELL")
# The page shows some catalogue games by their display name; the bench counts by system code.
GAME_NAMES = {
    "one piece": "ONE_PIECE_CARD_GAME",
    "pokemon": "POKEMON_TCG",
    "pokémon": "POKEMON_TCG",
    "dragon ball super fusion world": "DRAGON_BALL_SUPER_FUSION_WORLD",
    "dragon ball super masters": "DRAGON_BALL_SUPER_MASTERS",
}
# Exclusion order: the first that applies is the one counted.
EXCLUSIONS = ("PANE_TEST_UPLOAD", "LABEL_SUSPECT_NOT_AGREED", "DISPUTED_FOUNDERS", "DISPUTED_KEPT_VS_LABEL",
              "CARDSIGHT_ASSISTED", "RANK_BUG_WINDOW", "PRINTING_UNKNOWN", "LABEL_UNRESOLVED")


def system_of(game: object) -> str | None:
    text = str(game or "").strip()
    if not text:
        return None
    if re.fullmatch(r"[A-Z0-9_]+", text):
        return text
    return GAME_NAMES.get(text.casefold())


def _cardsight(row: Mapping[str, Any] | None) -> bool:
    if not row:
        return False
    return "cardsight" in f"{row.get('source_kind') or ''} {row.get('provider') or ''}".casefold()


def candidate_for(label: Mapping[str, Any], candidates: Sequence[Mapping[str, Any]], number_key: Callable) -> dict | None:
    """The scan's stored candidate the label was picked from: same provider id (and provider when both have one),
    else the same number and name (a catalogue candidate with no provider id)."""
    pid = str(label.get("provider_id") or "")
    if pid:
        for c in candidates:
            if str(c.get("provider_id") or "") == pid and (not label.get("provider") or not c.get("provider")
                                                          or str(c["provider"]) == str(label["provider"])):
                return dict(c)
    if label.get("catalogue_id"):
        for c in candidates:
            if c.get("catalogue_id") and str(c["catalogue_id"]) == str(label["catalogue_id"]):
                return dict(c)
    want = number_key(label.get("card_number"))
    if want:
        for c in candidates:
            if number_key(c.get("number")) == want and str(c.get("name") or "").casefold() == str(label.get("card_name") or "").casefold():
                return dict(c)
    return None


def resolve(label: Mapping[str, Any], candidates: Sequence[Mapping[str, Any]], catalogue: Mapping[str, Mapping],
            mapping: Mapping[tuple, str], reference: Mapping[tuple, Mapping], number_key: Callable) -> dict[str, Any]:
    """One trusted PRINTING / CARD label -> a truth row shaped like tcg.benchmark_kept_answers (plus truth_level,
    card_id: the physical card's catalogue id when one is known, for placing it by card)."""
    cand = candidate_for(label, candidates, number_key)
    provider, pid = label.get("provider") or (cand or {}).get("provider"), label.get("provider_id") or (cand or {}).get("provider_id")
    cat_id = label.get("catalogue_id") or (cand or {}).get("catalogue_id") or mapping.get((str(provider), str(pid)))
    cat = catalogue.get(str(cat_id)) if cat_id else None
    ref = reference.get((str(provider), str(pid))) or {}
    number = label.get("card_number") or (cat or {}).get("card_number") or (cand or {}).get("number") or ref.get("card_number")
    name = label.get("card_name") or (cat or {}).get("name") or (cand or {}).get("name") or ref.get("name")
    system = (cat or {}).get("system_code") or system_of(label.get("game")) or ref.get("system_code")
    language = (cand or {}).get("language") or (cat or {}).get("language") or ref.get("language")
    printing = label.get("level") == "PRINTING"
    ids = sorted({str(p) for p in ([pid] + list((cat or {}).get("provider_ids") or [])) if p}) if printing else []
    urls = sorted({str(u) for u in ((cand or {}).get("image_url"), ref.get("image_url")) if u}) if printing else []
    return {"run_id": str(label["run_id"]), "outcome": "BENCH_LABEL", "label_provenance": "BENCH_LABEL",
            "selected_catalogue_id": str(cat_id) if (cat_id and printing) else None,
            "card_id": str(cat_id) if cat_id else None,
            "truth_number": number, "truth_name": name, "truth_game": label.get("game"), "truth_system": system,
            "truth_language": language, "read_language": None, "truth_provider_ids": ids, "truth_image_urls": urls,
            "truth_level": label.get("level"), "truth_source": "LABEL", "picked_cardsight": _cardsight(cand),
            "label_queue_reason": label.get("queue_reason"), "labelled_at": str(label.get("labelled_at") or ""),
            "label_provider": provider}


def same_card(a: Mapping[str, Any], b: Mapping[str, Any], same_number: Callable, names_match: Callable) -> bool:
    if a.get("truth_system") and b.get("truth_system") and a["truth_system"] != b["truth_system"]:
        return False
    return bool(same_number(a.get("truth_number"), b.get("truth_number"))) \
        and names_match(a.get("truth_name"), b.get("truth_name")) is not False


# Fable, 11 Dec 2026: Sunny's look-alike groups, where his own answers could not settle the version (disputed, or "not
# sure which version"). The bench scores them at CARD level only: a printing answer inside the group is neither right
# nor wrong (the right behaviour is to name the card and show the versions). By game and number, every version.
LOOK_ALIKE = {
    "ONE_PIECE_CARD_GAME": ("OP13-042", "OP10-046", "OP07-029", "OP15-060", "OP06-043", "PRB02-008", "OP07-085",
                            "EB01-003", "OP12-020", "P-003", "P-040", "OP10-111", "OP13-007"),
    "DRAGON_BALL_SUPER_FUSION_WORLD": ("FB05-039",),
    "DRAGON_BALL_SUPER_MASTERS": ("BT23-048",),
}


# Sunny, 11 Dec 2026: the Ninja Spinner /083 cards he scanned are KOREAN ("we only had the japanese versions so always
# skipped those or clicked right card wrong version"). These four catalogue rows (002 Kakuna, 046 Baltoy, 064 Goomy,
# 067 Tauros) stand for the Korean printing: any truth on them is card level, language Korean, so a Japanese printing
# answer is never right at printing level. The library has no Korean printing of the set.
KOREAN_CARDS = frozenset({"9ab4c57d-f21d-4ce5-ad4f-d7bb46986af6", "15f2e868-3746-43ba-bc9b-b88160518188",
                          "8d6156f2-e756-49d1-80c7-b878d5d176da", "951fbed2-c637-4982-a219-a3cda7c01776"})


# 12 Dec 2026 (Fable's scoring-2 precondition; b05e769 runs 3261c9b2, cc172fc6): labels naming a supplier printing id that
# is linked to no library printing, for a number the library holds in one printing only. The bench cannot match the
# printing, so they are judged at CARD level (the label itself is frozen, unchanged). CardTrader 334687 = ST26-003
# Nico Robin (English), whose only library printing is Punk Records ST26-003. Fixed before scoring 2; never edited after.
UNLINKED_LABEL_PRINTINGS = frozenset({("CardTrader", "334687")})


def unlinked_label_printing(truth: Mapping[str, Any]) -> bool:
    return any((str(truth.get("label_provider") or ""), str(p)) in UNLINKED_LABEL_PRINTINGS
               for p in truth.get("truth_provider_ids") or [])


def korean_card(truth: Mapping[str, Any]) -> bool:
    return any(str(truth.get(k) or "").lower() in KOREAN_CARDS for k in ("selected_catalogue_id", "card_id"))


def look_alike(truth: Mapping[str, Any], number_key: Callable) -> bool:
    numbers = LOOK_ALIKE.get(str(truth.get("truth_system") or ""), ())
    want = number_key(truth.get("truth_number"))
    return bool(want) and any(number_key(n) == want for n in numbers)


def compare(kept: Mapping[str, Any], label: Mapping[str, Any], same_number: Callable, names_match: Callable,
            card_only: bool = False) -> str:
    """AGREE, AGREE_CARD_ONLY (the label's printing cannot be compared, it is a card-level label, or the card is in a
    look-alike group), or DISAGREE."""
    if not same_card(kept, label, same_number, names_match):
        return "DISAGREE"
    if card_only or label.get("truth_level") != "PRINTING" or not label.get("card_id"):
        return "AGREE_CARD_ONLY"
    return "AGREE" if str(label["card_id"]) == str(kept.get("selected_catalogue_id")) else "DISAGREE"


def merge(kept_answers: Mapping[str, Mapping], kept_reason: Mapping[str, str | None], labels: Sequence[Mapping[str, Any]],
          resolved: Mapping[str, Mapping], feedback: Mapping[str, Mapping], *, pane_uploads: Iterable[str],
          rank_bug: tuple[str, str], printing_unknown: Iterable[str], tier_a_outcomes: Iterable[str],
          same_number: Callable, names_match: Callable, number_key: Callable | None = None) -> dict[str, Any]:
    """The truth set from both sources.

    kept_answers: run -> kept answer row (every scan with a kept photo and a seller answer); kept_reason: run -> the
    kept answer's own exclusion (None = tier A); labels: current labels on scans with a kept photo; resolved: label id
    -> resolve() output for its trusted PRINTING / CARD labels; feedback: run -> latest seller feedback (time, assist).
    Returns truths (run -> row), exclusions (Counter, by scan), and the counts for the report (no scan detail)."""
    pane = {str(r).lower() for r in pane_uploads}
    unknown = {str(n).upper() for n in printing_unknown}
    confirmations = set(tier_a_outcomes)
    by_run: dict[str, list] = defaultdict(list)
    for label in labels:
        by_run[str(label["run_id"])].append(label)
    truths: dict[str, dict] = {}
    exclusions: Counter = Counter()
    counts: Counter = Counter()
    label_levels: Counter = Counter()
    disputed: list[str] = []
    for run_id, answer in kept_answers.items():
        if kept_reason.get(run_id) is None:
            counts["tier_a_before"] += 1
    for run_id in sorted(set(kept_answers) | set(by_run)):
        kept = kept_answers.get(run_id)
        kept_ok = kept is not None and kept_reason.get(run_id) is None
        run_labels = by_run.get(run_id, [])
        if not run_labels:
            if kept_ok:
                truths[run_id] = {**kept, "truth_level": "PRINTING", "truth_source": "KEPT"}
            elif kept is not None:
                exclusions[kept_reason[run_id]] += 1
            continue
        counts["scans_labelled"] += 1
        trusted = [l for l in run_labels if l.get("trusted") and l.get("level") in TRUTH_LEVELS]
        suspect = [l for l in run_labels if not l.get("trusted")]
        if not trusted:
            label_levels["NO_TRUSTED_CARD_LABEL"] += 1
            if suspect:
                counts["labels_suspect_not_agreed"] += 1
            if kept_ok:
                truths[run_id] = {**kept, "truth_level": "PRINTING", "truth_source": "KEPT"}
            else:
                why = kept_reason.get(run_id) if kept is not None else None
                if suspect:
                    why = "LABEL_SUSPECT_NOT_AGREED"
                elif any(l.get("level") in NOT_A_CARD for l in run_labels):
                    why = why or "LABEL_NOT_A_CARD"
                exclusions[why or "LABEL_NOT_A_CARD"] += 1
            continue
        rows = [resolved[str(l["id"])] for l in trusted if str(l["id"]) in resolved]
        if not rows:
            exclusions["LABEL_UNRESOLVED"] += 1
            continue
        founders_named = [l for l in run_labels if l.get("trusted") and l.get("level") != "CANT_TELL"]
        if len({str(l.get("labelled_by")) for l in founders_named}) > 1 and (
                any(l.get("level") == "NOT_IN_CATALOGUE" for l in founders_named)
                or any(not same_card(rows[0], r, same_number, names_match) for r in rows[1:])):
            exclusions["DISPUTED_FOUNDERS"] += 1
            counts["disputed"] += 1
            disputed.append(run_id)
            continue
        label = next((r for r in rows if r.get("truth_level") == "PRINTING"), rows[0])
        label_levels[label["truth_level"]] += 1
        why = None
        if run_id.lower() in pane:
            why = "PANE_TEST_UPLOAD"
        elif kept is not None and kept.get("outcome") in confirmations and kept_reason.get(run_id) != "RANK_BUG_WINDOW":
            # (a confirmation from the 8 Dec rank-bug window is the bug; the founder's label is the remedy, never disputed by it)
            verdict = compare(kept, label, same_number, names_match,
                              card_only=bool(number_key) and (look_alike(kept, number_key) or look_alike(label, number_key)))
            counts[f"kept_vs_label_{verdict.lower()}"] += 1
            if verdict == "DISAGREE":
                why = "DISPUTED_KEPT_VS_LABEL"
                counts["disputed"] += 1
                disputed.append(run_id)
        if why is None:
            fb = feedback.get(run_id) or {}
            # Lead, 11 Dec: the window excludes the bugged seller confirmations; a founder's label on those scans
            # (queue RANK_BUG_8DEC) is the remedy and counts. Only a label itself made in the window is excluded.
            at = str(label.get("labelled_at") or "").replace(" ", "T")
            if fb.get("assist_provider") or label.get("picked_cardsight"):
                why = "CARDSIGHT_ASSISTED"
            elif rank_bug[0] <= at[:16] < rank_bug[1]:
                why = "RANK_BUG_WINDOW"
            elif not label.get("truth_number") or not label.get("truth_system"):
                why = "LABEL_UNRESOLVED"
        if why:
            exclusions[why] += 1
            continue
        if kept_ok:
            truths[run_id] = {**kept, "truth_level": "PRINTING", "truth_source": "BOTH"}
        else:
            truths[run_id] = dict(label)
            counts["from_label_only"] += 1
            if kept is not None:
                counts[f"label_replaces_kept_{str(kept_reason.get(run_id)).lower()}"] += 1
    counts["tier_a_after"] = len(truths)
    counts["from_kept_only"] = sum(1 for t in truths.values() if t.get("truth_source") == "KEPT")
    counts["from_both"] = sum(1 for t in truths.values() if t.get("truth_source") == "BOTH")
    for run_id, t in truths.items():           # the Korean Ninja Spinner cards: card level, Korean
        if korean_card(t):
            truths[run_id] = {**t, "truth_level": "CARD", "truth_language": "Korean", "korean": True}
    counts["korean_card_level"] = sum(1 for t in truths.values() if t.get("korean"))
    for run_id, t in truths.items():           # labels on an unlinked supplier printing: card level (scoring-2 rule)
        if unlinked_label_printing(t):
            truths[run_id] = {**t, "truth_level": "CARD", "unlinked_printing": True}
    counts["unlinked_printing_card_level"] = sum(1 for t in truths.values() if t.get("unlinked_printing"))
    # Fable, 11 Dec: the printing-unknown cards count, at card level only (their card is not in doubt).
    unknown_keys = {number_key(n) for n in unknown} if number_key is not None else unknown
    for run_id, t in truths.items():
        number = t.get("truth_number")
        if (number_key(number) if number_key is not None else str(number or "").upper()) in unknown_keys:
            truths[run_id] = {**t, "truth_level": "CARD", "printing_unknown": True}
    counts["printing_unknown_card_level"] = sum(1 for t in truths.values() if t.get("printing_unknown"))
    if number_key is not None:                 # look-alike groups: card level only, from either source
        for run_id, t in truths.items():
            if look_alike(t, number_key):
                truths[run_id] = {**t, "truth_level": "CARD", "look_alike": True}
        counts["look_alike_card_level"] = sum(1 for t in truths.values() if t.get("look_alike"))
    counts["card_level_only"] = sum(1 for t in truths.values() if t.get("truth_level") == "CARD")
    return {"truths": truths, "exclusions": exclusions, "counts": dict(sorted(counts.items())), "disputed_runs": disputed,
            "label_levels": dict(sorted(label_levels.items()))}


def aliased_card_keys(rows: Sequence[Mapping[str, Any]], card_key: Callable, number_key: Callable) -> dict[str, str]:
    """A label card with no catalogue id (keyed by number|name) that has the same game and number as a card keyed by its
    catalogue id is the same physical card in all but printing detail: it takes that card's key, so it can never sit on
    the other side of the split. Returns {old key: catalogue key}."""
    by_number: dict[tuple, set] = defaultdict(set)
    for r in rows:
        if r.get("selected_catalogue_id") or r.get("card_id"):
            by_number[(r.get("game"), number_key(r.get("truth_number")))].add(card_key(r))
    out = {}
    for r in rows:
        if r.get("selected_catalogue_id") or r.get("card_id"):
            continue
        keys = by_number.get((r.get("game"), number_key(r.get("truth_number"))))
        if keys:
            out[card_key(r)] = sorted(keys)[0]
    return out


def sides_report(rows: Sequence[Mapping[str, Any]], card_key: Callable) -> dict[str, Any]:
    """Each side's size by game and by language, distinct cards, and where the truth came from (features only)."""
    out = {}
    for side in ("dev", "test"):
        group = [r for r in rows if (str(r.get("split") or "").startswith("dev") if side == "dev" else r.get("split") == "test")]
        out[side] = {"scans": len(group), "cards": len({card_key(r) for r in group}),
                     "by_game": dict(sorted(Counter(r.get("game") or "?" for r in group).items())),
                     "by_language": dict(sorted(Counter(str(r.get("language") or "?") for r in group).items())),
                     "cards_by_game": {g: len({card_key(r) for r in group if (r.get("game") or "?") == g})
                                       for g in sorted({r.get("game") or "?" for r in group})},
                     "by_truth_source": dict(sorted(Counter(r.get("truth_source") or "KEPT" for r in group).items())),
                     "card_level_only": sum(1 for r in group if r.get("truth_level") == "CARD")}
    return out
