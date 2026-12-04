"""Owner decision 4 Dec 2026: One Piece and Dragon Ball accept a Cardmarket file up to 7 days old.

Cardmarket's public files were not regenerated after 2 Dec 2026 02:41. A
dated all-language guide is shown with its own file date (as for Magic,
Yu-Gi-Oh! and Lorcana, owner decision A1); past 7 days it lapses as before.
Sealed and Pokemon keep the 3-day limit.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import sealed_market

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 5, 3, 0, tzinfo=timezone.utc)


class Client:
    def __init__(self, created_at):
        self.body = json.dumps({"version": 1, "createdAt": created_at,
                                "priceGuides": [{"idProduct": 690368, "avg": 2.12}]}).encode()

    @asynccontextmanager
    async def stream(self, method, url):
        class Response:
            def raise_for_status(self):
                return None

            async def aiter_bytes(inner):
                yield self.body
        yield Response()


def fetch(created_at, **kwargs):
    return asyncio.run(sealed_market.download(Client(created_at), "priceGuide/price_guide_18.json",
                                              rows_key="priceGuides", now=NOW, **kwargs))


def test_the_2_december_file_is_accepted_for_one_piece_and_dragon_ball_on_5_december():
    rows, stamp = fetch("2026-12-02T02:41:04+0100", max_age=sealed_market.GUIDE_FILE_MAX_AGE)
    assert "690368" in rows and stamp == datetime(2026, 12, 2, 1, 41, 4, tzinfo=timezone.utc)
    # The guide lives 7 days from the file's own date: 9 Dec 01:41 UTC, then lapses.
    assert sealed_market.guide_expiry(stamp, NOW) == datetime(2026, 12, 9, 1, 41, 4, tzinfo=timezone.utc)


def test_past_7_days_the_file_is_still_refused():
    with pytest.raises(ValueError, match="not current"):
        fetch("2026-11-27T02:41:04+0100", max_age=sealed_market.GUIDE_FILE_MAX_AGE)


def test_sealed_and_pokemon_keep_the_3_day_limit():
    assert sealed_market.GUIDE_FILE_MAX_AGE == timedelta(days=7)
    with pytest.raises(ValueError, match="not current"):
        fetch("2026-12-02T02:41:04+0100")          # default max_age: 3 days
    for name in ("sealed_market.py", "pokemon_catalogue_market.py"):
        assert "GUIDE_FILE_MAX_AGE" not in (ROOT / "backend/app" / name).read_text(encoding="utf-8") \
            or name == "sealed_market.py"
    sealed = (ROOT / "backend/app/sealed_market.py").read_text(encoding="utf-8")
    assert "max_age=GUIDE_FILE_MAX_AGE" not in sealed


@pytest.mark.parametrize("name, game_id", [("one_piece_market.py", "18"), ("dragon_ball_market.py", "13")])
def test_one_piece_and_dragon_ball_use_the_7_day_file_and_expiry(name, game_id):
    text = (ROOT / "backend/app" / name).read_text(encoding="utf-8")
    for path in (f"productList/products_singles_{game_id}.json", f"productList/products_nonsingles_{game_id}.json",
                 f"priceGuide/price_guide_{game_id}.json"):
        assert f"download(client,'{path}'," in text
        line = text.split(f"download(client,'{path}',", 1)[1].split(")", 1)[0]
        assert "max_age=GUIDE_FILE_MAX_AGE" in line, path
    assert "guide_expiry(observed,now) if quote" in text
    # A reference without a quote keeps its one-day check expiry.
    assert "else now+timedelta(days=1)" in text


def test_every_screen_hides_a_guide_older_than_7_days():
    browser = (ROOT / "backend/app/catalogue_browser.py").read_text(encoding="utf-8")
    assert "m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()" in browser
    display = (ROOT / "backend/app/static/reference-value-display.js").read_text(encoding="utf-8")
    assert "maxAge = 7 * 86400000" in display and "expires <= observed + maxAge" in display
    valuations = (ROOT / "backend/app/cardmarket_valuations.py").read_text(encoding="utf-8")
    assert "MAX_AGE = timedelta(days=7)" in valuations
