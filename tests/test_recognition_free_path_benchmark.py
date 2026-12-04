"""Free-path benchmark (4 Dec 2026): card crop, glare fill, ranks and rules. No database, no network."""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4


import numpy as np
import pytest
from PIL import Image, ImageDraw

from app import recognition_card_crop as crop
from app import recognition_free_path_benchmark as bench
from app import recognition_quick_index as quick_index
from app.recognition_images import _fingerprints

ROOT = Path(__file__).resolve().parents[1]


def clean_card(seed=3):
    rng = np.random.default_rng(seed)
    card = Image.fromarray((rng.random((88 * 5, 63 * 5, 3)) * 255).astype("uint8")).resize((630, 880), Image.NEAREST)
    ImageDraw.Draw(card).rectangle([0, 0, 629, 879], outline=(20, 20, 20), width=18)
    return card


def photo_of(card, *, glare=True):
    background = Image.new("RGB", (884, 1238), (200, 190, 170))
    source = [(0, 0), (630, 0), (630, 880), (0, 880)]
    target = [(60, 70), (820, 40), (840, 1190), (40, 1170)]
    data = crop._perspective_coefficients(target, source)
    warped = card.transform(background.size, Image.Transform.PERSPECTIVE, data, Image.Resampling.BILINEAR)
    mask = Image.new("L", card.size, 255).transform(background.size, Image.Transform.PERSPECTIVE, data)
    background.paste(warped, (0, 0), mask)
    if glare:
        ImageDraw.Draw(background).ellipse([300, 400, 450, 520], fill=(255, 255, 255))
    return background


def best(a, b):
    return min(bin(x ^ y).count("1") for x in a for y in b)


def test_whole_variant_is_exactly_todays_fingerprint():
    photo = photo_of(clean_card())
    assert set(crop.variants(photo)["whole"]) == set(_fingerprints(photo))


def test_crop_and_glare_fill_bring_a_photo_closer_to_its_reference():
    card = clean_card()
    found = crop.variants(photo_of(card))
    reference = _fingerprints(card)
    assert found["crop_found"] == "STRICT" and found["sides_found"] == 4
    whole, cropped, filled = (best(found[k], reference) for k in ("whole", "crop", "crop_glare_filled"))
    assert cropped < whole and filled <= cropped
    assert found["glare_share"] > 0
    assert set(found["timings_ms"]) == {"whole", "whole_inset", "whole_glare_filled", "crop", "crop_glare_filled"}


def test_a_card_that_fills_the_frame_is_found_only_by_the_relaxed_rule():
    card = clean_card()
    framed = Image.new("RGB", (650, 900), (200, 190, 170))
    framed.paste(card, (10, 10))     # background on two sides only
    corners, sides = crop.find_card_corners(np.asarray(framed.resize((289, 400)), np.float32))
    assert corners is None and sides < 4
    relaxed, _ = crop.find_card_corners(np.asarray(framed.resize((289, 400)), np.float32), relaxed=True)
    assert relaxed is not None


def test_no_glare_leaves_the_picture_unchanged():
    image = Image.fromarray((np.asarray(clean_card(), np.float32) * 0.8).astype("uint8"))  # nothing clipped
    filled, share = crop.fill_glare(image)
    assert share == 0.0 and np.array_equal(np.asarray(filled), np.asarray(image.convert("L")))


def index_of(cards):
    """A real QuickIndex from (system, number, fingerprints) rows."""
    rows = [{"id": uuid4(), "system_code": system, "card_number": number,
             "source_hashes": [h.to_bytes(32, "big") for h in hashes], "version": 1}
            for system, number, hashes in cards]
    return quick_index.QuickIndex.empty().merged(quick_index.compact(rows), max_rows=1000, stamp=(quick_index.EPOCH,
                                                                                                    quick_index.ZERO_ID))


def test_ranks_and_rules_on_a_real_index():
    target, other = clean_card(3), clean_card(4)
    index = index_of([("ONE_PIECE_CARD_GAME", "OP01-016", _fingerprints(target)),
                      ("ONE_PIECE_CARD_GAME", "OP01-017", _fingerprints(other))])
    ai_group = bench.group_of("ONE_PIECE_CARD_GAME", "OP01-016")
    ranked = bench.nearest_groups(index, tuple(crop.variants(photo_of(target))["crop_glare_filled"]))
    verdict = bench.judge(ranked, ai_group, None)
    assert verdict["ai_rank"] == 1 and verdict["d1"] < 30
    assert verdict["loose"] == {"agrees_with_ai": True, "seller_right": None}
    wrong = bench.judge(ranked, bench.group_of("ONE_PIECE_CARD_GAME", "OP01-017"), ai_group)
    assert wrong["loose"]["agrees_with_ai"] is False and wrong["loose"]["seller_right"] is True
    assert bench.judge([], ai_group, None)["today"] is None


def test_numbers_group_like_the_index():
    assert bench.group_of("ONE_PIECE_CARD_GAME", "OP01-016") == bench.group_of("ONE_PIECE_CARD_GAME", "op01-16")
    assert bench.group_of("POKEMON_TCG", "025/165") == bench.group_of("POKEMON_TCG", "25")
    assert bench.group_of(None, "1") is None and bench.group_of("POKEMON_TCG", "") is None


def test_a_run_measures_each_photo_and_summarises(monkeypatch):
    target, other = clean_card(3), clean_card(4)
    index = index_of([("ONE_PIECE_CARD_GAME", "OP01-016", _fingerprints(target)),
                      ("ONE_PIECE_CARD_GAME", "OP01-017", _fingerprints(other))])
    buffer = io.BytesIO()
    photo_of(target).save(buffer, format="JPEG", quality=92)
    rows = [{"run_id": uuid4(), "object_key": "k", "sha256": "0" * 64, "size_bytes": 1, "ai_game": "One Piece",
             "ai_number": "OP01-016", "source_fingerprints": json.dumps([]), "label_number": "OP01-016",
             "label_system": "ONE_PIECE_CARD_GAME"}]

    @contextlib.asynccontextmanager
    async def connection(*args, **kwargs):
        class C:
            async def fetch(self, *a):
                return rows
        yield C()

    async def admin(_):
        return None

    async def provenance(_):
        return True

    async def kept(*_):
        return buffer.getvalue()

    async def ready(*_):
        return index

    monkeypatch.setattr(bench, "user_connection", connection)
    monkeypatch.setattr(bench, "require_platform_admin", admin)
    monkeypatch.setattr(bench, "provenance_ready", provenance)
    monkeypatch.setattr(bench, "read_kept_photo_bytes", kept)
    monkeypatch.setattr(bench, "_index", ready)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    report = asyncio.run(bench.free_path_run(bench.FreePathRun(), request, SimpleNamespace(user_id="u")))
    summary = report["summary"]
    assert report["photos_read"] == 1 and report["next_offset"] is None
    assert summary["crop_glare_filled"]["all"]["ai_card_first"] == 1
    assert summary["crop_glare_filled"]["all"]["seller_card_first"] == 1
    assert summary["crop_finder"]["STRICT"] == 1
    assert set(summary) >= set(bench.VARIANTS)


def test_the_route_is_founder_only_read_only_and_registered_last():
    source = (ROOT / "backend/app/recognition_free_path_benchmark.py").read_text(encoding="utf-8")
    assert "dependencies=[Depends(require_platform_admin_request)]" in source
    assert "readonly_snapshot=True" in source
    lowered = source.casefold()
    assert "insert into" not in lowered and "update tcg." not in lowered and "delete from" not in lowered
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(recognition_free_path_benchmark_router)" in main  # registered; order does not matter
    sql = bench.photos_sql(True)
    assert sql.count("lab.label_provenance is null") == 2 and "k.deleted_at is null" in sql


# --- Alignment search (4 Dec 2026) ---

def smooth_card(seed):
    """A card-like picture: large shapes, so a 16 x 16 difference hash has structure to keep."""
    rng = np.random.default_rng(seed)
    card = Image.new("RGB", (630, 880), (240, 235, 225))
    draw = ImageDraw.Draw(card)
    for _ in range(14):
        x, y = rng.integers(0, 560), rng.integers(0, 800)
        draw.rectangle([x, y, x + rng.integers(60, 260), y + rng.integers(60, 300)],
                       fill=tuple(int(v) for v in rng.integers(0, 255, 3)))
    draw.rectangle([0, 0, 629, 879], outline=(15, 15, 15), width=22)
    return card


def misaligned_photo(card, *, shift=0.03, rotation=2.5):
    frame = Image.new("RGB", (card.width, card.height), (200, 190, 170))
    frame.paste(card.rotate(rotation, resample=Image.Resampling.BILINEAR, fillcolor=(200, 190, 170)),
                (round(shift * card.width), round(shift * card.height)))
    buffer = io.BytesIO()
    frame.save(buffer, format="JPEG", quality=88)
    return buffer.getvalue()


def test_the_alignment_grid_starts_unchanged_and_covers_shift_and_tilt():
    grid = crop.alignment_grid()
    assert grid[0] == (0.0, 0.0, 0.0) and len(grid) == 125
    assert {a[2] for a in grid} == set(crop.ALIGN_ROTATIONS)


def test_alignment_search_lines_a_misaligned_photo_up_with_its_card():
    target, other = smooth_card(11), smooth_card(12)
    index = index_of([("ONE_PIECE_CARD_GAME", "OP01-016", _fingerprints(target)),
                      ("ONE_PIECE_CARD_GAME", "OP01-017", _fingerprints(other))])
    row = {"run_id": uuid4(), "ai_game": "One Piece", "ai_number": "OP01-016", "ai_number_confidence": 0.95}
    result = bench.measure_alignment(index, misaligned_photo(target), row)
    assert result["known_from"] == "AI_CONFIDENT" and result["card_in_index"]
    assert result["true_best"] < result["true_plain"]                  # alignment recovers bits
    assert result["true_best"] < result["nearest_other_at_best"]        # and the card beats the other one
    assert result["best_alignment"] is not None and result["elapsed_ms"] > 0
    assert result["free_pick"]["correct"] is True
    summary = bench.summarise_alignment([result])
    assert summary["card_in_index"] == 1 and summary["true_beats_other_aligned"] == 1


def test_known_card_prefers_the_seller_answer_and_needs_confidence_otherwise():
    seller = {"label_system": "ONE_PIECE_CARD_GAME", "label_number": "OP01-017", "ai_game": "One Piece",
              "ai_number": "OP01-016", "ai_number_confidence": 0.99}
    assert bench.known_group(seller) == (bench.group_of("ONE_PIECE_CARD_GAME", "OP01-017"), "SELLER_ANSWER")
    unsure = {"ai_game": "One Piece", "ai_number": "OP01-016", "ai_number_confidence": 0.5}
    assert bench.known_group(unsure) == (None, None)


def test_group_distance_is_zero_for_the_card_itself_and_none_when_absent():
    card = smooth_card(11)
    index = index_of([("ONE_PIECE_CARD_GAME", "OP01-016", _fingerprints(card))])
    group = bench.group_of("ONE_PIECE_CARD_GAME", "OP01-016")
    assert bench.group_distance(index, _fingerprints(card), group) == 0
    assert bench.group_distance(index, _fingerprints(card), bench.group_of("POKEMON_TCG", "1")) is None


# --- Named owners' kept photos: narrow cross-owner read (4 Dec 2026) ---

OWN = "11111111-1111-4111-8111-111111111111"
TEST_ACCOUNT = "22222222-2222-4222-8222-222222222222"
CUSTOMER = "33333333-3333-4333-8333-333333333333"


def named_run(monkeypatch, owner_ids, allow=(TEST_ACCOUNT,), rows=()):
    calls = []

    class Conn:
        async def fetch(self, sql, *args):
            calls.append((sql, args))
            if sql is bench.OWN_OWNERS_SQL:
                return [{"owner_id": OWN}]
            return list(rows)

        def transaction(self):
            class T:
                async def __aenter__(self):
                    return None

                async def __aexit__(self, *exc):
                    return False
            return T()

    @contextlib.asynccontextmanager
    async def user_connection(*args, **kwargs):
        assert not kwargs.get("readonly_snapshot"), "the read function writes its audit event"
        yield Conn()

    async def admin(_):
        return None

    monkeypatch.setattr(bench, "user_connection", user_connection)
    monkeypatch.setattr(bench, "require_platform_admin", admin)
    monkeypatch.setattr(bench, "get_settings", lambda: SimpleNamespace(benchmark_photo_owner_ids=tuple(allow)))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    result = asyncio.run(bench.named_owner_photos(request, SimpleNamespace(user_id="u"),
                                                  [UUID(v) for v in owner_ids]))
    return result, calls


def test_named_owners_must_be_the_callers_own_or_allow_listed(monkeypatch):
    from fastapi import HTTPException
    rows, calls = named_run(monkeypatch, [OWN, TEST_ACCOUNT])
    assert calls[-1][0] is bench.NAMED_PHOTOS_SQL and [str(v) for v in calls[-1][1][0]] == [OWN, TEST_ACCOUNT]
    with pytest.raises(HTTPException) as refused:
        named_run(monkeypatch, [TEST_ACCOUNT, CUSTOMER])
    assert refused.value.status_code == 403 and CUSTOMER in refused.value.detail
    with pytest.raises(HTTPException):
        named_run(monkeypatch, [TEST_ACCOUNT], allow=())          # empty setting: only your own


def test_seller_answers_from_the_function_still_pass_the_label_policy():
    base = {"label_number": "OP01-016", "label_system": "ONE_PIECE_CARD_GAME"}
    kept = bench.policy_label({**base, "label_outcome": "CORRECTED_BY_SEARCH", "label_provenance": "OUR_SEARCH"})
    assert kept["label_number"] == "OP01-016"
    for blocked in ({"label_outcome": "CONFIRMED_TOP", "label_provenance": "CARDSIGHT_ACCEPTED"},
                    {"label_outcome": "REJECTED_ALL", "label_provenance": None}):
        assert bench.policy_label({**base, **blocked})["label_number"] is None


def test_the_read_function_is_narrow_and_audited():
    sql = (ROOT / "database/migrations/20261205110000_benchmark_kept_photo_read.sql").read_text(encoding="utf-8")
    body = sql.lower()
    assert "security definer" in body and "set search_path to 'pg_catalog'" in body
    assert "tcg.is_platform_admin()" in body and "k.owner_id = any(p_owner_ids)" in body
    assert "cardinality(p_owner_ids) > 10" in body and "k.deleted_at is null" in body
    assert "benchmark_kept_photos_read" in body and "insert into tcg.audit_events" in body
    assert body.count("insert into") == 1 and "update " not in body and "delete from" not in body
    assert "revoke all on function tcg.benchmark_kept_photos(uuid[]) from public" in body
    assert "url" not in body.replace("no link or url", "")


def test_the_allow_list_setting_reads_uuids_and_refuses_anything_else(monkeypatch):
    from app import settings as settings_module
    monkeypatch.setenv("TCG_BENCHMARK_PHOTO_OWNER_IDS", f" {TEST_ACCOUNT.upper()} ,{TEST_ACCOUNT}")
    assert settings_module._uuid_list("TCG_BENCHMARK_PHOTO_OWNER_IDS") == (TEST_ACCOUNT,)
    monkeypatch.setenv("TCG_BENCHMARK_PHOTO_OWNER_IDS", "not-a-uuid")
    with pytest.raises(RuntimeError):
        settings_module._uuid_list("TCG_BENCHMARK_PHOTO_OWNER_IDS")
    monkeypatch.delenv("TCG_BENCHMARK_PHOTO_OWNER_IDS")
    assert settings_module._uuid_list("TCG_BENCHMARK_PHOTO_OWNER_IDS") == ()


def test_no_storage_key_or_link_reaches_the_report(monkeypatch):
    target, other = smooth_card(11), smooth_card(12)
    index = index_of([("ONE_PIECE_CARD_GAME", "OP01-016", _fingerprints(target)),
                      ("ONE_PIECE_CARD_GAME", "OP01-017", _fingerprints(other))])
    row = {"run_id": uuid4(), "owner_id": TEST_ACCOUNT, "object_key": "acct/scan-photos/secret.jpg", "sha256": "0" * 64,
           "size_bytes": 1, "ai_game": "One Piece", "ai_number": "OP01-016", "ai_number_confidence": 0.95,
           "source_fingerprints": [], "label_number": None, "label_system": None}
    result = bench.measure_alignment(index, misaligned_photo(target), row)
    measured = bench.measure_photo(index, misaligned_photo(target), row)
    text = json.dumps([result, measured], default=str)
    assert "secret.jpg" not in text and "scan-photos" not in text and "http" not in text
