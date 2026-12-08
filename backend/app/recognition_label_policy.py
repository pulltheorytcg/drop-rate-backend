"""Where a confirmed scan label came from, and which labels may train or test our model.

CardSight (cardsight.ai) is used as a live stopgap suggestion in the scanner
(owner decision 3 Dec 2026, docs/CARDSIGHT_STOPGAP_20261203.md). Its terms and
TDM policy forbid using its results, including results about our own photos,
to train, test, build **or measure** any model, or as labels, ground truth or
training signals. So every scan label records its provenance, and every
training, evaluation, benchmark or replay export keeps only the label sources
in ``TRAINING_ALLOWED_LABEL_SOURCES``.

This is the ONE place that decides it. Widen ``TRAINING_ALLOWED_LABEL_SOURCES``
only if the owner holds CardSight's signed, written permission (TDM policy §7:
no plan tier changes the rule) and record that permission in the doc above.
tests/test_cardsight_label_policy.py fails if a CardSight-accepted example can
reach any export.

Provenance classes (``tcg.recognition_feedback.label_provenance``):

* ``OUR_SEARCH`` - the seller found the card with our catalogue search.
* ``OUR_MODEL_SUGGESTION`` - the seller picked one of our own engine's suggestions.
* ``OUR_STOCK_PHOTO`` - a photo of our own stock whose identity we confirmed
  ourselves (reserved; no scan writes it yet).
* ``OUR_REJECTION`` - the seller rejected every suggestion (no card chosen).
* ``CARDSIGHT_ACCEPTED`` - the seller accepted CardSight's suggestion.
* ``CARDSIGHT_CORRECTED_BY_SEARCH`` - CardSight suggested, the seller chose a
  different card with our search. The label itself is ours (``OUR_SEARCH``).
* ``OUR_AUTO_ACCEPT`` - our own engine's answer, accepted for the seller
  without a tap by the strict rule in ``recognition_auto_accept`` (owner test
  4 Dec 2026). It is our answer, not the seller's confirmation, so it never
  trains, tests or measures the engine.
* ``CARDSIGHT_UNRESOLVED`` - a CardSight suggestion was shown but it can no
  longer be told whether the seller accepted it (the short-lived suggestion
  expired or the server restarted). Fails closed: treated as CardSight's.

``NULL`` provenance is a label written before this column existed (before
CardSight was ever called), derived from the outcome.
"""
from __future__ import annotations

import json
from typing import Any

OUR_SEARCH = "OUR_SEARCH"
OUR_MODEL_SUGGESTION = "OUR_MODEL_SUGGESTION"
OUR_STOCK_PHOTO = "OUR_STOCK_PHOTO"
OUR_REJECTION = "OUR_REJECTION"
CARDSIGHT_ACCEPTED = "CARDSIGHT_ACCEPTED"
CARDSIGHT_CORRECTED_BY_SEARCH = "CARDSIGHT_CORRECTED_BY_SEARCH"
CARDSIGHT_UNRESOLVED = "CARDSIGHT_UNRESOLVED"
OUR_AUTO_ACCEPT = "OUR_AUTO_ACCEPT"

# Label source written into exports: whose answer the label is.
CARDSIGHT_LABEL = "CARDSIGHT"
LABEL_SOURCE_BY_PROVENANCE = {
    OUR_SEARCH: OUR_SEARCH,
    OUR_MODEL_SUGGESTION: OUR_MODEL_SUGGESTION,
    OUR_STOCK_PHOTO: OUR_STOCK_PHOTO,
    OUR_REJECTION: OUR_REJECTION,
    CARDSIGHT_CORRECTED_BY_SEARCH: OUR_SEARCH,
    CARDSIGHT_ACCEPTED: CARDSIGHT_LABEL,
    CARDSIGHT_UNRESOLVED: CARDSIGHT_LABEL,
    # Our own answer marked as ours: excluded from every training and
    # measuring set below, so the engine is never scored on itself.
    OUR_AUTO_ACCEPT: OUR_AUTO_ACCEPT,
}
PROVENANCE_CLASSES = frozenset(LABEL_SOURCE_BY_PROVENANCE)

# THE policy flag. Only our own labels. CardSight's never, unless the owner
# holds CardSight's written permission (see the module docstring).
TRAINING_ALLOWED_LABEL_SOURCES: frozenset[str] = frozenset({
    OUR_SEARCH,
    OUR_MODEL_SUGGESTION,
    OUR_STOCK_PHOTO,
    OUR_REJECTION,
})

# Scans whose saved answer is known to be wrong: never a training, test or measuring label.
# 56875b17: a Base Set Pikachu 58/102 saved as a McDonald's 2014 5/12 (video review 6 Dec 2026;
# the right card was never offered because the catalogue keeps it as "58").
EXCLUDED_LABEL_RUN_IDS: frozenset[str] = frozenset({
    "56875b17-1878-44ca-999f-1856b2809202",
})


def _pane_test_uploads() -> frozenset[str]:
    """Pane checks, not phone photos (9 Dec 2026): the reviewed list in app/data/pane_test_uploads.json."""
    import json  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415
    data = json.loads((Path(__file__).resolve().parent / "data" / "pane_test_uploads.json").read_text(encoding="utf-8"))
    return frozenset(str(run_id).lower() for run_id in data["run_ids"])


# Stock or shop pictures uploaded through the scanner to test it: never a training, test, measuring or queue label.
# New pane checks tag their uploads instead (capture_quality.test_upload).
PANE_TEST_UPLOAD_RUN_IDS: frozenset[str] = _pane_test_uploads()

# Our engine's accuracy is reported only on these (never on CardSight's).
SHADOW_REPORT_LABEL_SOURCES = frozenset({OUR_SEARCH, OUR_MODEL_SUGGESTION, OUR_STOCK_PHOTO})


def legacy_label_source(outcome: str | None) -> str:
    """Label source of a label written before provenance was recorded."""
    outcome = str(outcome or "").strip().upper()
    if outcome == "CORRECTED_BY_SEARCH":
        return OUR_SEARCH
    if outcome == "REJECTED_ALL":
        return OUR_REJECTION
    return OUR_MODEL_SUGGESTION


def label_source(provenance: str | None, outcome: str | None) -> str:
    if provenance is None or provenance == "":
        return legacy_label_source(outcome)
    # An unknown class is never trusted.
    return LABEL_SOURCE_BY_PROVENANCE.get(str(provenance), "UNKNOWN")


def training_allowed(provenance: str | None, outcome: str | None = None,
                     allowed: frozenset[str] | None = None) -> bool:
    return label_source(provenance, outcome) in (allowed if allowed is not None
                                                 else TRAINING_ALLOWED_LABEL_SOURCES)


def allowed_provenances(allowed: frozenset[str] | None = None) -> tuple[str, ...]:
    allowed = allowed if allowed is not None else TRAINING_ALLOWED_LABEL_SOURCES
    return tuple(sorted(p for p, source in LABEL_SOURCE_BY_PROVENANCE.items() if source in allowed))


def training_label_sql(alias: str = "f", allowed: frozenset[str] | None = None,
                       run_column: str | None = None) -> str:
    """SQL condition on a ``tcg.recognition_feedback`` alias: label may train/test.

    Built from the constants above only (never from input). NULL provenance is
    a pre-CardSight label and is allowed. Needs migration
    20261203090000_recognition_label_provenance (see ``provenance_ready``).
    ``run_column`` (for example "l.run_id" or "r.id") also leaves out the scans in
    ``EXCLUDED_LABEL_RUN_IDS`` and search answers in another language than the one read
    (``language_mismatch_sql``).
    """
    if not alias.isidentifier():
        raise ValueError("alias must be an SQL identifier")
    values = ",".join(f"'{p}'" for p in allowed_provenances(allowed))
    condition = (f"({alias}.label_provenance is null)" if not values
                 else f"({alias}.label_provenance is null or {alias}.label_provenance in ({values}))")
    if run_column is None:
        return condition
    if not all(part.isidentifier() for part in run_column.split(".")) or run_column.count(".") > 1:
        raise ValueError("run_column must be an SQL column reference")
    excluded = ",".join(f"'{run_id}'" for run_id in sorted(EXCLUDED_LABEL_RUN_IDS | PANE_TEST_UPLOAD_RUN_IDS))
    if excluded:
        condition = f"{condition} and {run_column}::text not in ({excluded})"
    return f"({condition} and not {language_mismatch_sql(alias, run_column)})"


def language_mismatch_sql(alias: str, run_column: str) -> str:
    """A search answer whose card is in another language than the one read on the scan.

    Phone test 6 Dec 2026: five Korean Pokémon cards (not in the catalogue) were saved through
    search as the same number in English or Japanese. The card is right for stock, but it is not
    what the photo shows, so it never trains, tests or measures. An unknown read language never
    excludes; a card with no language recorded counts as English (the catalogue's default).
    """
    return ("(" f"{alias}.outcome='CORRECTED_BY_SEARCH' and exists ("
            "select 1 from tcg.recognition_runs lm_run "
            f"join tcg.catalogue_products lm_card on lm_card.id={alias}.selected_catalogue_id "
            f"where lm_run.id={run_column} "
            "and nullif(lower(lm_run.ai_observation->>'language'),'unknown') is not null "
            "and lower(lm_run.ai_observation->>'language')<>lower(coalesce(lm_card.language,'English'))))")


# Keys of tcg.recognition_runs.provider_evidence that describe CardSight's part
# in a scan (consulted, shown, OUR drop reason code). CardSight's terms forbid
# using its results to train, test or measure a model, so these never travel
# into a training, evaluation, benchmark or replay copy of a scan.
CARDSIGHT_EVIDENCE_KEYS = ("assist",)


def export_provider_evidence(provider_evidence: Any) -> Any:
    """provider_evidence as it may be copied into a learning/evaluation export.

    Drops the CardSight ``assist`` marker (and with it the drop reason code).
    Keeps the input's form (JSON text stays text, a dict stays a dict).
    """
    if provider_evidence is None:
        return None
    as_text = isinstance(provider_evidence, (str, bytes))
    try:
        value = json.loads(provider_evidence) if as_text else provider_evidence
    except ValueError:
        return None  # unreadable: copy nothing rather than something unchecked
    if not isinstance(value, dict):
        return provider_evidence
    cleaned = {key: item for key, item in value.items() if key not in CARDSIGHT_EVIDENCE_KEYS}
    return json.dumps(cleaned, default=str) if as_text else cleaned
