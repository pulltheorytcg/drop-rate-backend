"""Replay stored scans through today's decision rules, without any AI call.

Read-only and offline. Input is a JSON export of finished recognition runs
(one object per run) made with the read-only query in
docs/RECOGNITION_SCAN_ACCURACY_20261203.md. Each run keeps its AI reading
(``obs``), the provider/reference evidence it gathered (``items``), the
catalogue candidates it scored (``cands``, CATALOGUE rows only are used) and
the seller's latest answer (``outcome`` and ``selected``).

For every run the script rebuilds the catalogue candidates from their stored
snapshots, calls ``resolve_candidates`` with the stored evidence and orders the
result exactly as a scan stores it. The "suggestion" is the first candidate the
scanner shows (not rejected, a catalogue card or a provider printing). It is
counted right when it is the printing the seller finally kept.

The export holds sellers' scan readings: keep it in a private scratch folder,
never commit it. The photos are not needed and are never read.

Label provenance (CardSight stopgap, recognition_label_policy.py): every run
must carry ``label`` (``recognition_feedback.label_provenance``, null for a
label written before it existed). A run whose label is not allowed to test a
model (CardSight-accepted or unresolved) is left out and counted under
``excluded_label_source``; an export without ``label`` is refused unless
``--pre-provenance-export`` says it was made before migration 20261203090000.

    PYTHONPATH=backend python backend/scripts/recognition_replay.py runs.json
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from typing import Any

from app.recognition_engine import (
    _name_agreement,
    _provider_identity_fingerprint,
    _set_total_only_mismatch,
    candidate_display_order,
    resolve_candidates,
)
from app.reference_applicability import is_digital_pocket
from app.recognition_games import SYSTEM_BY_GAME
from app.recognition_label_policy import training_allowed
from app.recognition_vision import RecognitionObservation

EXACT_THRESHOLD = 0.82   # settings default recognition_exact_threshold_bps 8200
MIN_MARGIN = 0.10        # recognition_min_margin_bps 1000
HIGH_VALUE_MINOR = 50_000


def _observation(raw: dict[str, Any]) -> RecognitionObservation:
    fields = RecognitionObservation.model_fields
    return RecognitionObservation.model_validate({k: v for k, v in raw.items() if k in fields})


def _catalogue_candidate(row: dict[str, Any], links: dict[str, dict[str, Any]]) -> dict[str, Any]:
    snap = row.get("snap") or {}
    vis = row.get("vis") or {}
    learn = row.get("learn") or {}
    ret = row.get("ret") or {}
    provisional = vis.get("provisional_match")
    candidate = {
        "catalogue_id": row["cat"],
        "system_code": SYSTEM_BY_GAME.get(snap.get("game") or ""),
        "game": snap.get("game"), "name": snap.get("name"), "set_name": snap.get("set_name"),
        "card_number": snap.get("card_number"), "variant": snap.get("variant"),
        "rarity": snap.get("rarity"), "language": snap.get("language"),
        "identity_status": snap.get("identity_status"), "printing_key": snap.get("printing_key"),
        "printing_identity_status": snap.get("printing_identity_status"),
        "printing_attributes": snap.get("printing_attributes") or {},
        "taxonomy": snap.get("taxonomy") or [], "provider_mappings": [],
        "source_provider": row.get("provider"), "provider_asset_id": row.get("pid"),
        "media_language": row.get("plang"),
        "reference_image_url": snap.get("reference_image_url"),
        "reference_image_approval_status": snap.get("reference_image_approval_status"),
        "max_known_value_minor": snap.get("max_known_value_minor"),
        "visual_similarity": float(provisional) if provisional else None,
        "learning_visual_similarity": learn.get("match") if learn.get("available") else None,
        "learning_example_count": learn.get("example_count") or 0,
    }
    if ret.get("available"):
        candidate["reference_index_similarity"] = ret.get("match")
        candidate["reference_index_trust"] = ret.get("trust")
    link = links.get(str(row["cat"]))
    if link:
        # A card a seller confirmed from a reference printing (select_recognition_reference).
        candidate["human_selected_provider"] = link
    return candidate


def suggestion(result: dict[str, Any]) -> dict[str, Any] | None:
    for candidate in sorted(result["candidates"], key=candidate_display_order):
        if candidate.get("hard_rejected"):
            continue
        if candidate.get("catalogue_id") or candidate.get("source_kind") == "PROVIDER":
            return candidate
    return None


def _same_printing(candidate: dict[str, Any] | None, selected: dict[str, Any] | None) -> bool:
    if not candidate or not selected:
        return False
    if candidate.get("catalogue_id") and str(candidate["catalogue_id"]) == str(selected["id"]):
        return True
    provider_id = str(candidate.get("provider_id") or "")
    return bool(provider_id) and (
        (provider_id == str(selected.get("provider_id") or "")
         and str(candidate.get("provider") or "") == str(selected.get("provider") or ""))
        or provider_id == str(selected.get("variant") or ""))


class ExportWithoutProvenance(ValueError):
    pass


def usable_runs(runs: list[dict[str, Any]], *, pre_provenance_export: bool = False
                ) -> tuple[list[dict[str, Any]], int]:
    """(runs whose label may test a model, count left out). Fails closed."""
    kept, excluded = [], 0
    for run in runs:
        if "label" not in run and not pre_provenance_export:
            raise ExportWithoutProvenance(
                "The export has no 'label' (label provenance). Re-export with the query in "
                "docs/RECOGNITION_SCAN_ACCURACY_20261203.md, or pass --pre-provenance-export "
                "for an export made before migration 20261203090000.")
        if run.get("selected") and not training_allowed(run.get("label"), run.get("outcome")):
            excluded += 1
            continue
        kept.append(run)
    return kept, excluded


def replay(runs: list[dict[str, Any]], *, pre_provenance_export: bool = False) -> dict[str, Any]:
    runs, excluded = usable_runs(runs, pre_provenance_export=pre_provenance_export)
    links = {str(run["selected"]["id"]): {"provider": run["selected"]["provider"],
                                          "provider_id": run["selected"]["provider_id"],
                                          "language": run["selected"].get("language")}
             for run in runs if run.get("selected") and run["selected"].get("provider_id")}
    totals: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    details = []
    for run in runs:
        observation = _observation(run["obs"])
        catalogue = [_catalogue_candidate(row, links) for row in run.get("cands") or []
                     if row.get("src") == "CATALOGUE" and row.get("cat")]
        # Evidence as today's scan would gather it: no digital TCG Pocket
        # printings, and set-total fingerprints recomputed with today's rules.
        items = []
        for raw in run.get("items") or []:
            item = dict(raw)
            if is_digital_pocket(item.get("provider"), item.get("system_code"), item.get("language"),
                                 item.get("set_id"), item.get("set_name")):
                continue
            if _set_total_only_mismatch(observation.card_number, item.get("base_card_id")):
                # Only the number score changed for these rows (3 Dec 2026);
                # every other stored fingerprint is kept exactly as scanned.
                item.update(_provider_identity_fingerprint(observation, item))
            items.append(item)
        result = resolve_candidates(
            observation, catalogue, provider_evidence=items,
            exact_threshold=EXACT_THRESHOLD, min_margin=MIN_MARGIN,
            high_value_review_minor=HIGH_VALUE_MINOR)
        top = suggestion(result)
        game = observation.game
        bucket = totals[game]
        bucket["runs"] += 1
        bucket["decision_" + result["decision"]] += 1
        if top is not None:
            bucket["suggested"] += 1
            agreement = _name_agreement(observation, (top.get("candidate_snapshot") or {}).get("name"))
            if agreement is not None and agreement >= 0.90:
                bucket["suggestion_name_agrees"] += 1
        if "UNMAPPED_PROVIDER_CANDIDATE" in result["risk_flags"]:
            bucket["unmapped_provider_top"] += 1
        if run.get("selected") and run.get("outcome") != "REJECTED_ALL":
            bucket["answered"] += 1
            right = _same_printing(top, run["selected"])
            bucket["suggestion_right"] += int(right)
            details.append({"id": run["id"], "game": game, "right": right,
                            "suggested": top and (top.get("candidate_snapshot") or {}).get("name"),
                            "suggested_id": top and (top.get("provider_id") or str(top.get("catalogue_id"))),
                            "kept": run["selected"].get("name"),
                            "kept_id": run["selected"].get("provider_id") or run["selected"].get("variant")})
    return {"by_game": {game: dict(counter) for game, counter in totals.items()}, "answered": details,
            "excluded_label_source": excluded}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("export", help="JSON array of runs (see the module docstring)")
    parser.add_argument("--details", action="store_true", help="print every answered run")
    parser.add_argument("--pre-provenance-export", action="store_true",
                        help="the export was made before label provenance existed (no 'label' key)")
    args = parser.parse_args(argv)
    with open(args.export, encoding="utf-8") as handle:
        runs = json.load(handle)
    try:
        report = replay(runs, pre_provenance_export=args.pre_provenance_export)
    except ExportWithoutProvenance as exc:
        print(str(exc), file=sys.stderr)
        return 2
    answered = sum(c.get("answered", 0) for c in report["by_game"].values())
    right = sum(c.get("suggestion_right", 0) for c in report["by_game"].values())
    print(json.dumps(report["by_game"], indent=2, sort_keys=True))
    print(f"suggestion = seller's final printing: {right}/{answered}")
    print(f"left out (label source not allowed to test a model): {report['excluded_label_source']}")
    if args.details:
        for row in report["answered"]:
            print(json.dumps(row, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
