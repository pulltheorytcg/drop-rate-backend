"""The grader's own image of a slab becomes its photo, with its source (owner slab test, 5 Dec 2026)."""
from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from pathlib import Path

from app import api
from app import inventory_reference_media as reference_media
from app import slab_official_photo as photo
from app.grading_certificates import parse_ace_certificate_page

ROOT = Path(__file__).resolve().parents[1]
ACE = parse_ace_certificate_page("590532", (ROOT / "tests/fixtures/ace_cert_590532.html").read_text(encoding="utf-8"))
CATALOGUE_NAME = "Nico Robin (Premium Card Collection -ONE PIECE FILM RED Edition-)"
FRONT = "https://collectible-images.ams3.cdn.digitaloceanspaces.com/public/collectible/590532/590532_front.webp"


def test_the_ace_image_is_kept_with_its_source_for_the_matching_card_only():
    row = photo.photo_row(ACE, card_name=CATALOGUE_NAME, card_number="OP01-017", grade="10")
    assert row["public_source_url"] == FRONT and row["source_provider"] == "ACE"
    assert row["provider_asset_id"] == "ace-certificate:590532:front"
    assert row["source_reference"] == "ACE certificate 590532 official record: https://acegrading.com/cert/590532"
    assert "not a storefront or marketplace licence" in row["rights_basis"]
    assert row["alt_text"].startswith(f"{CATALOGUE_NAME} · OP01-017 · ACE 10") and row["media_language"] == "English"
    # A mistyped certificate naming another card, an unverified record or another host: nothing is saved.
    assert photo.photo_row(ACE, card_name="Monkey.D.Luffy", card_number="OP01-017", grade="10") is None
    assert photo.photo_row(ACE, card_name=CATALOGUE_NAME, card_number="OP05-119", grade="10") is None
    assert photo.photo_row(ACE.model_copy(update={"verified": False}), card_name=CATALOGUE_NAME,
                           card_number="OP01-017", grade="10") is None
    assert photo.photo_row(ACE.model_copy(update={"front_image_url": "https://evil.test/590532_front.webp"}),
                           card_name=CATALOGUE_NAME, card_number="OP01-017", grade="10") is None
    assert photo.photo_row(ACE.model_copy(update={"front_image_url": FRONT.replace("590532", "590533")}),
                           card_name=CATALOGUE_NAME, card_number="OP01-017", grade="10") is None


def test_graders_without_a_documented_official_image_keep_the_current_state():
    for grader in ("BGS", "CGC", "TAG"):
        record = ACE.model_copy(update={"provider": grader})
        assert photo.official_front_image(record) is None
    assert photo.SUPPORTED == ("PSA", "ACE")


def test_the_saved_row_is_the_one_the_owner_collection_already_shows_as_a_certificate_image():
    sql = " ".join(photo.INSERT_SQL.split())
    for value in ("'INVENTORY_ITEM', 'IMAGE', 'FRONT', 'GRADED_SLAB'", "'OFFICIAL_PROVIDER'",
                  "'INTERNAL_REFERENCE_ONLY', 'VERIFIED'", "'APPROVED'", "'ACTIVE'"):
        assert value in sql, value
    assert "where not exists" in sql                                   # one photo per certificate and item
    shown = " ".join(reference_media.MEDIA_SQL.split())
    for rule in ("ma.rights_tier='INTERNAL_REFERENCE_ONLY'", "ma.source_type='OFFICIAL_PROVIDER'",
                 "ma.capture_context='GRADED_SLAB'", "position(btrim(i.certificate_number) in ma.source_reference)>0",
                 "position(btrim(i.certificate_number) in ma.provider_asset_id)>0"):
        assert rule in shown, rule
    row = photo.photo_row(ACE, card_name=CATALOGUE_NAME, card_number="OP01-017", grade="10")
    assert "590532" in row["source_reference"] and "590532" in row["provider_asset_id"]


class _Connection:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchval(self, sql, *args):
        if self.fail:
            raise RuntimeError("constraint")
        self.calls.append((sql, args))
        return "media-1"


def test_saving_never_fails_the_add():
    ok, broken = _Connection(), _Connection(fail=True)
    saved = asyncio.run(photo.save_official_slab_photo(ok, owner_id="o", inventory_id="i", user_id="u", record=ACE,
                                                       card_name=CATALOGUE_NAME, card_number="OP01-017", grade="10"))
    assert saved == {"saved": True, "reason": None, "source": "ACE", "source_url": FRONT}
    assert ok.calls[0][1][:6] == ("o", "i", "ACE", ok.calls[0][1][3], "ace-certificate:590532:front", FRONT)
    failed = asyncio.run(photo.save_official_slab_photo(broken, owner_id="o", inventory_id="i", user_id="u",
                                                        record=ACE, card_name=CATALOGUE_NAME,
                                                        card_number="OP01-017", grade="10"))
    assert failed == {"saved": False, "reason": "SAVE_FAILED"}


def test_the_slab_add_saves_the_photo_and_the_image_route_can_fetch_it():
    source = (ROOT / "backend/app/owner_portal_api.py").read_text(encoding="utf-8")
    add = source[source.index("async def owner_graded_certificate_intake"):source.index("def rejected_candidate_blocks_intake")]
    assert add.index("Graded inventory creation could not be verified") < add.index("save_official_slab_photo(")
    assert 'response["slab_photo"] = slab_photo' in add
    assert api._inventory_image_source_allowed(FRONT)
    assert not api._inventory_image_direct_browser_allowed(FRONT)       # proxied, never loaded directly
    js = (ROOT / "backend/app/static/app.js").read_text(encoding="utf-8")
    assert re.search(r"Official \$\{item\.grading_company\.toUpperCase\(\)\} slab photo", js)
