"""Japanese One Piece printings from Bandai's Japanese card list, for what Punk Records lacks (6 Dec 2026)."""
import asyncio
from datetime import date

import pytest

from app import one_piece_japanese_official as jp
from app.reference_feeds import ReferenceFeedError

SELECTOR = """<select>
<option value="550118">ブースターパック 神の支配【OP-18】</option>
<option value="550117">ブースターパック 世界最強の戦士【OP-17】</option>
<option value="550116">ブースターパック 決戦の刻【OP-16】</option>
<option value="550115">ブースターパック 神の島の冒険【OP-15】</option>
<option value="550030">スタートデッキEX ルフィ&amp;エース【ST-30】</option>
<option value="550901">プロモーションカード</option>
</select>"""


def card(number, printing, name="モンキー・Ｄ・ルフィ", rarity="SR"):
    return f"""<dl class="modalCol" id="{printing}"><dt>
      <div class="infoCol"><span>{number}</span> | <span>{rarity}</span> | <span>CHARACTER</span></div>
      <div class="cardName">{name}</div></dt>
      <dd><div class="frontCol"><img class="lazy" src="/images/cardlist/dummy.gif"
        data-src="../images/cardlist/card/{printing}.png?261124" alt="{name}"></div></dd></dl>"""


def checklist(*cards, count=None):
    return f'<div class="countCol">{count if count is not None else len(cards)}件HIT</div>' + "".join(cards)


RECORD = {"source_url": "https://www.onepiece-cardgame.com/cardlist/?series=550116"}


def test_the_selector_gives_boosters_from_op16_and_the_promotion_cards_only():
    series = jp.series_options(SELECTOR)
    assert [(s["set_id"], s["code"]) for s in series] == [
        ("550116", "OP16"), ("550117", "OP17"), ("550118", "OP18"), ("550901", "")]


def test_cards_are_read_with_japanese_names_and_official_pictures():
    cards = jp.japanese_cards(checklist(card("OP16-015", "OP16-015"), card("OP16-015", "OP16-015_p1")), RECORD)
    assert [(c["provider_id"], c["card_number"], c["rarity"]) for c in cards] == [
        ("OP16-015", "OP16-015", "SR"), ("OP16-015_p1", "OP16-015", "SR")]
    assert cards[0]["name"] == "モンキー・Ｄ・ルフィ"
    assert cards[0]["image_url"] == "https://www.onepiece-cardgame.com/images/cardlist/card/OP16-015.png"
    assert cards[1]["evidence"]["art_treatment"] == "Parallel" and cards[0]["evidence"]["picture_sample_marked"]


def test_an_incomplete_or_foreign_checklist_is_refused():
    with pytest.raises(ReferenceFeedError):
        jp.japanese_cards(checklist(card("OP16-015", "OP16-015"), count=2), RECORD)
    with pytest.raises(ReferenceFeedError):  # the picture is another card's
        jp.japanese_cards(checklist(card("OP16-015", "OP16-016")), RECORD)
    with pytest.raises(ReferenceFeedError):
        jp.japanese_cards(checklist(card("OP16-15", "OP16-15")), RECORD)


def test_release_dates_are_read_from_text_or_the_date_pictures_alt():
    assert jp.release_date('<p class="text text-date">2026年5月30日[土]発売</p>') == date(2026, 5, 30)
    assert jp.release_date('<img src="images/mv/date.webp" alt="2026年8月22日 土 発売">') == date(2026, 8, 22)
    with pytest.raises(ReferenceFeedError):
        jp.release_date("<p>近日発売</p>")


class Feeds:
    def __init__(self, pages):
        self.pages, self.asked = pages, []

    async def get_text(self, url):
        self.asked.append(url)
        return self.pages[url]


def pages(op18_date="2026年11月21日[土]発売"):
    base = "https://www.onepiece-cardgame.com/"
    return {
        base + "products/op16.html": "<p>2026年5月30日[土]発売</p>",
        base + "products/op17.html": '<meta http-equiv="refresh" content="0; URL=./boosters/op17/">',
        base + "products/boosters/op17/": '<img alt="2026年8月22日 土 発売">',
        base + "products/op18.html": f"<p>{op18_date}</p>",
        # The OP-16 checklist is also the page whose series selector lists the others.
        base + "cardlist/?series=550116": SELECTOR + checklist(card("OP16-015", "OP16-015")),
        base + "cardlist/?series=550117": checklist(card("OP17-001", "OP17-001")),
        base + "cardlist/?series=550118": checklist(card("OP18-001", "OP18-001")),
        base + "cardlist/?series=550901": checklist(card("P-159", "P-159"), card("P-001", "P-001")),
    }


def test_the_feed_follows_the_product_redirect_and_skips_unreleased_boosters():
    feeds = Feeds(pages())
    groups = asyncio.run(jp.japanese_feed(feeds, today=date(2026, 12, 6)))
    assert [(r["set_id"], r["release_date"], r["language"], r["provider"]) for r, _ in groups] == [
        ("550116", "2026-05-30", "Japanese", "Bandai Official"), ("550117", "2026-08-22", "Japanese", "Bandai Official"),
        ("550118", "2026-11-21", "Japanese", "Bandai Official"), ("550901", None, "Japanese", "Bandai Official")]
    later = asyncio.run(jp.japanese_feed(Feeds(pages()), today=date(2026, 9, 1)))
    assert "550118" not in [r["set_id"] for r, _ in later]


def test_a_redirect_off_the_product_pages_is_refused():
    bad = pages()
    bad["https://www.onepiece-cardgame.com/products/op17.html"] = (
        '<meta http-equiv="refresh" content="0; URL=https://example.test/x">')
    with pytest.raises(ReferenceFeedError):
        asyncio.run(jp.japanese_feed(Feeds(bad), today=date(2026, 12, 6)))


class Connection:
    def __init__(self, punk=(), here=()):
        self.punk, self.here = set(punk), set(here)

    async def fetch(self, sql, ids):
        held = self.punk if sql is jp.PUNK_SQL else self.here
        return [{"provider_id": i} for i in ids if i in held]


def test_printings_punk_records_has_are_never_saved_twice():
    groups = asyncio.run(jp.japanese_feed(Feeds(pages()), today=date(2026, 12, 6)))
    result = asyncio.run(jp.plan(Connection(punk={"P-001"}, here={"OP16-015"}), groups))
    promo = next(s for s in result["per_set"] if s["set_id"] == "550901")
    assert (promo["read"], promo["punk_records_has"], promo["to_save"], promo["new"]) == (2, 1, 1, 1)
    op16 = next(s for s in result["per_set"] if s["set_id"] == "550116")
    assert (op16["to_save"], op16["already_here"], op16["new"]) == (1, 1, 0)
    kept = {c["provider_id"] for _, cards in result["keep"] for c in cards}
    assert "P-001" not in kept and "P-159" in kept
    assert result["read"] == 5 and result["punk_records_has"] == 1 and result["new"] == 3


def test_founder_only_routes_and_apply_needs_the_confirm_word():
    from pydantic import ValidationError
    assert any("require_platform_admin_request" in str(d.dependency) for d in jp.router.dependencies)
    with pytest.raises(ValidationError):
        jp.JapaneseApply(confirm="ADD_DON_CARDS")
    jp.JapaneseApply(confirm="ADD_ONE_PIECE_JAPANESE")
