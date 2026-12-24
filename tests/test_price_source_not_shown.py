"""Collectors and sellers see the figure only, never where a price came from.

Owner decision of 19 Dec 2026 (docs/PRICING_RULES.md): "if a card's worth 24.99, it should only
say 24.99. It shouldn't say Cardmarket EU guide. It shouldn't say eBay or anything like that", for
every product on the system. Later the same day: "whenever we've got the price, you're attaching a
date to it as well. It doesn't need a date. You just need the price." The source and the date stay
recorded in the API payload, the database and the founder screens; these tests pin both halves.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import card_pages as cp
from app import grading_worth, inventory_reference_values, price_index, set_guides, store_blog
from app.r2_first_service import SOURCE_ATTRIBUTION
from app.recognition import _value_note

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend" / "app" / "static"

# Every script owner.html serves that is not a founder-only screen, plus the scan and
# catalogue scripts shared with the founder dashboard. Founder files (founder-*.js,
# pricing-health-widget.js, reference-value-source.js, market-*.js, app.js, dashboard-shell.js)
# keep the source and are deliberately not listed.
COLLECTOR_SELLER_FILES = (
    "account-experience.js", "book-community-artwork.js", "book-ebay-context.js", "catalogue-browser-entry.js",
    "catalogue-browser.js", "catalogue-title-art.js", "collector-worlds.js", "display-names.js", "finish-pick.js",
    "grading-marker.js", "hub-experience.js", "hub-session.js", "inventory-groups.js", "owner-books.js",
    "owner-collectibles.js", "owner-fulfill-wizard.js", "owner-fulfillment.js", "owner-imports.js",
    "owner-inventory.js", "owner-labels.js", "owner-portal.js", "owner-quick-sell.js", "owner-scan-launch.js",
    "owner-wanted.js", "owner-sale-pictures.js", "order-labels.js", "psa-scan-check.js", "reference-library.js", "reference-value-display.js",
    "scan-photos.js", "scan-sell.js", "scan-wanted.js", "scanner-flow.js", "scanner-instant.js",
    "slab-barcode-fallback.js", "slab-picture.js", "workspace-shell.js", "owner.html", "owner-join.html",
    "join.html", "seller-hub-launch.html",
)

# Words that name a price source, or the labels the screens used before 19 Dec 2026. Mixed case on
# purpose: internal codes (CARDMARKET_BULK_SINGLES, EBAY_OFFICIAL_BROWSE) stay, because the source
# must remain recorded and the screens still branch on it.
PRICE_SOURCE_WORDING = re.compile(
    r"Cardmarket|TCGplayer|TCGCSV(?!_)|CardTrader|PokéWallet"
    r"|eBay[^\"'`]{0,24}\b(?:asking|sold|prices?|evidence|valuation|guide)\b"
    r"|\b(?:asking|sold)\b[^\"'`]{0,24}\beBay\b"
    r"|EU guide|UK sold|UK asking|UK eBay|price guide|all languages\b(?!\")"
    r"|\bEstimate(?:\s*[:·(]|d from)|guide estimate|labelled guides|Guide £|guide value"
    r"|Drop Rate (?:price|pricing|estimate|UK/EU estimate)"
)
LITERAL = re.compile(r"\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`")
# eBay as a place to sell, and a third party's listing or picture credit: not a price source.
ALLOWED = (
    "eBay listing photo",                       # credit on a third party's listing picture
    "Sold on eBay", "sold on eBay",             # a sale made on the eBay channel
    "Any live eBay or Shopify listing",
    "/^(?:Value|Drop Rate UK\\/EU estimate):",  # strips an old label from a value; shows nothing
)


def _shown_text(path: Path) -> list[tuple[int, str]]:
    """String literals on code lines of a script, or the visible text of a page."""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".html":
        text = re.sub(r"<script\b.*?</script>|<style\b.*?</style>|<!--.*?-->", " ", text, flags=re.S)
        return [(0, chunk.strip()) for chunk in re.split(r"<[^>]+>", text) if chunk.strip()]
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith(("//", "*", "/*")):
            continue
        found.extend((number, literal.group(0)) for literal in LITERAL.finditer(line))
    return found


@pytest.mark.parametrize("name", COLLECTOR_SELLER_FILES)
def test_collector_and_seller_files_carry_no_price_source_wording(name: str) -> None:
    path = STATIC / name
    assert path.is_file(), f"{name} is listed as a collector/seller file but does not exist"
    offences = []
    for number, shown in _shown_text(path):
        cleaned = shown
        for phrase in ALLOWED:
            cleaned = cleaned.replace(phrase, "")
        match = PRICE_SOURCE_WORDING.search(cleaned)
        if match:
            offences.append(f"{name}:{number}: {match.group(0)!r} in {shown[:140]}")
    assert not offences, "\n".join(offences)


def test_every_script_the_seller_page_serves_is_either_listed_or_a_founder_screen() -> None:
    served = set(re.findall(r'src="/assets/([^"?]+\.js)', (STATIC / "owner.html").read_text(encoding="utf-8")))
    founder = {name for name in served if name.startswith("founder-")} | {
        "pricing-health-widget.js", "reference-value-source.js", "device-store.js"}
    vendor = {name for name in served if name.startswith("vendor/")}
    unlisted = served - set(COLLECTOR_SELLER_FILES) - founder - vendor
    assert not unlisted, f"decide whether these show prices to sellers and list them: {sorted(unlisted)}"


def test_the_check_itself_catches_the_old_labels() -> None:
    for old in ("Estimate: £0.12 · Cardmarket EU guide, all languages", "UK asking average: ", "eBay asking prices",
                "Market value (UK sold, near mint): ", "Cardmarket price guide", " · UK sold reference",
                "Based on eBay asking prices", "Drop Rate price", "Drop Rate estimate", "TCGplayer US context",
                "comparisons are estimated from Cardmarket data", "Compare sold listings on eBay UK"):
        assert PRICE_SOURCE_WORDING.search(old), old
    for kept in ("Sync to eBay", "eBay fee £0.00", "Prepare for eBay", "All languages", "Estimated",
                 "Estimate based on your currently cleared, unreserved balance.", "£24.99"):
        assert not PRICE_SOURCE_WORDING.search(kept), kept


def test_founder_screens_still_name_the_source() -> None:
    founder = (STATIC / "reference-value-source.js").read_text(encoding="utf-8")
    assert '"Estimate: " + range + " · Cardmarket EU guide"' in founder and '"UK asking average: "' in founder
    main = (ROOT / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    owner = (STATIC / "owner.html").read_text(encoding="utf-8")
    for page in (main, owner):
        assert page.index("/assets/reference-value-display.js") < page.index("/assets/reference-value-source.js")
    assert main.index("/assets/reference-value-source.js") < main.index("/assets/market-value-column.js")
    assert "DropRateReferenceSource.text(item" in (STATIC / "app.js").read_text(encoding="utf-8")
    assert "DropRateReferenceSource.description(item)" in (STATIC / "market-value-column.js").read_text(encoding="utf-8")
    assert "DropRateReferenceSource.text(item,money)" in (STATIC / "founder-accounts.js").read_text(encoding="utf-8")


def test_the_source_stays_recorded_in_the_payload() -> None:
    # Only the displayed words changed: the API still says what the value is and where it is from.
    assert inventory_reference_values.ESTIMATE_LABEL == "Estimate · Cardmarket EU guide"
    assert "Cardmarket EU guide" in inventory_reference_values.ESTIMATE_REASON
    assert inventory_reference_values.GUIDE == "CATALOGUE_CARDMARKET_V1"
    assert inventory_reference_values.SOLD == "CATALOGUE_EBAY_V4"
    source = (ROOT / "backend" / "app" / "r2_first_cardmarket.py").read_text(encoding="utf-8")
    assert 'basis_condition="Raw · Cardmarket EU guide, all languages"' in source
    assert "CARDMARKET_BULK_SINGLES" in source


NO_SOURCE = re.compile(r"Cardmarket|eBay|TCGplayer|CardTrader", re.I)


def test_scan_notes_and_grading_words_name_no_source() -> None:
    when = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
    notes = [
        _value_note({"market_value_minor": None, "source_kind": "PROVIDER", "last_price_at": when}),
        _value_note({"market_value_minor": None, "source_kind": "CATALOGUE", "last_catalogue_price_at": when,
                     "last_catalogue_price_method": "CATALOGUE_EBAY_V4"}),
        _value_note({"market_value_minor": None, "source_kind": "CATALOGUE", "last_catalogue_price_at": when,
                     "last_catalogue_price_method": "CATALOGUE_CARDMARKET_V1"}),
        _value_note({"market_value_minor": None, "source_kind": "PROVIDER", "reference_selection": None}),
        _value_note({"market_value_minor": None, "source_kind": "CATALOGUE"}),
    ]
    assert all(note and not NO_SOURCE.search(note) for note in notes)
    assert notes[0] == notes[1] == notes[2] == (
        "No current price: the last price for this printing is from 1 Nov 2026, more than 7 days ago.")
    assert _value_note({"market_value_minor": 35}) is None  # a priced card gets no note at all
    assert grading_worth.BASIS_LABEL == "UK asking prices for graded copies, not sold prices"
    words = re.findall(r'reason\s*[=:]\s*\(?\s*f?"([^"]+)"', Path(grading_worth.__file__).read_text(encoding="utf-8"))
    assert len(words) >= 5 and not [text for text in words if NO_SOURCE.search(text)]


def _page_card(price: dict | None) -> dict:
    return {"key": "k1", "provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
            "provider_id": "OP99-001", "name": "Card", "name_en": "Card", "number": "OP99-001", "rarity": "Rare",
            "set_id": "OP99", "set_name_en": "BOOSTER PACK -TEST SET- [OP-99]", "price": price, "stock": []}


@pytest.mark.parametrize("price", [
    {"market_value_minor": 2499, "source": "EBAY_ASKING", "label": "eBay asking · 5 sellers", "seller_count": 5,
     "checked_at": datetime(2026, 12, 12, tzinfo=timezone.utc)},
    {"market_value_minor": 2499, "source": "CARDMARKET", "label": "Cardmarket", "seller_count": None, "checked_at": None},
    {"market_value_minor": 2499, "source": "CARDMARKET", "label": "Cardmarket · eBay asking held: it disagrees",
     "seller_count": None, "checked_at": None},
])
def test_public_card_page_text_shows_the_price_only(price: dict) -> None:
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    fields = cp.card_fields(_page_card(price), set_gid=None, related=[], now=now)
    text = " | ".join(str(value) for value in fields.values())
    assert fields["price_gbp"] == "24.99" and fields["price_checked"]  # the structured date stays
    assert fields["price_basis"] == "" and fields["price_sellers"] == ""
    assert "UK price: £24.99." in fields["intro"]
    for shown in (fields["intro"], fields["seo_description"], fields["seo_title"]):
        assert not PRICE_DATE.search(shown), shown
    assert not NO_SOURCE.search(text) and "asking" not in text and "sellers" not in text


def test_a_public_card_page_without_a_price_still_says_so() -> None:
    fields = cp.card_fields(_page_card(None), set_gid=None, related=[], now=datetime(2026, 12, 19, tzinfo=timezone.utc))
    assert fields["price_gbp"] == "" and "enough UK price evidence" in json.dumps(fields)


def test_public_posts_and_guides_name_no_source() -> None:
    for rule in (store_blog.RULE, price_index.RULE):
        assert rule and not NO_SOURCE.search(rule) and "asking" not in rule
    for module in (store_blog, price_index, set_guides):
        shown = [literal for number, literal in _shown_text(Path(module.__file__))
                 if re.search(r"Cardmarket|eBay", literal) and not re.fullmatch(r"[\"'][A-Za-z_ ·()\\\\d+]*[\"']", literal)]
        assert not shown, (module.__name__, shown)


def test_catalogue_credits_keep_licences_and_drop_price_sources() -> None:
    notices = (STATIC / "catalogue-source-notices.txt").read_text(encoding="utf-8")
    assert not re.search(r"Cardmarket|eBay|price guide|price-guide|guide price", notices, re.I)
    # Conditions of using catalogue data and pictures stay, word for word.
    for kept in ("MTGJSON — MIT LICENSE", "Copyright © 2018 – Present, Zach Halpern",
                 "The above copyright notice and this permission notice shall be included in all",
                 "CARD COLLECTOR CAPITAL — CC BY 4.0", "https://creativecommons.org/licenses/by/4.0/",
                 "CARD COLLECTOR CAPITAL — 2026 TOPPS HERITAGE — CC BY 4.0", "https://lorcast.com/docs/api",
                 "https://ygoprodeck.com/api-guide/", "(https://scryfall.com), unmodified and credited"):
        assert kept in notices, kept
    for provider, attribution in SOURCE_ATTRIBUTION.items():
        assert not re.search(r"Cardmarket|eBay|prices? from", json.dumps(attribution)), provider
    assert "Scryfall (scryfall.com)" in SOURCE_ATTRIBUTION["mtgjson"]["coverage"]
    assert SOURCE_ATTRIBUTION["mtgjson"]["label"] == "MTGJSON · MIT"


def test_book_asking_words_name_no_marketplace_or_country() -> None:
    source = (ROOT / "backend" / "app" / "catalogue_display_prices.py").read_text(encoding="utf-8")
    block = source[source.index("'status':'ASKING_REFERENCE'"):source.index("market_value_source='SHARED_BOOK_ASKING'")]
    assert "'label':'Asking, not sold','basis':'Asking'" in block
    assert "'reason':'Middle of up to three current listings for this exact ISBN; not a sold price.'" in block
    assert not re.search(r"eBay|\bUK\b|\bUS\b|Cardmarket", block)
    assert "market_value_source='SHARED_BOOK_ASKING'" in source  # the origin code is untouched


def test_pricing_rules_record_the_decision() -> None:
    rules = (ROOT / "docs" / "PRICING_RULES.md").read_text(encoding="utf-8")
    assert "## Owner decision of 19 Dec 2026: show the figure only, never the source" in rules
    assert rules.index("19 Dec 2026: show the figure only") < rules.index("## Owner decision of 28 Nov 2026")
    assert "The source stays recorded." in rules and "Founder and admin screens name the source" in rules


def test_drop_rate_estimate_is_a_bare_figure_for_collectors_and_labelled_for_founders() -> None:
    # Owner decisions of 19 Dec 2026: collectors and sellers see "£0.42"; the payload, the database and
    # founder screens keep that it is a Drop Rate estimate, its method and its confidence.
    from app import drop_rate_estimates as dre
    display = (STATIC / "reference-value-display.js").read_text(encoding="utf-8")
    assert "if (figure) return money(figure.estimate_minor);" in display
    assert "marketMinor(item)" in display and "drop_rate_estimate" not in display[display.index("marketMinor(item)"):
                                                                               display.index("compactText(item, money)")]
    founder = (STATIC / "reference-value-source.js").read_text(encoding="utf-8")
    assert '"Drop Rate estimate: "' in founder and '" confidence"' in founder and "figure.label" in founder
    for name in ("catalogue-browser.js", "scanner-flow.js"):
        assert "money(figure.estimate_minor)" in (STATIC / name).read_text(encoding="utf-8"), name
    assert all(label.startswith("Drop Rate estimate") for label in dre.LABELS.values())
    shown = dre.payload({"estimate_minor": 42, "low_minor": 30, "high_minor": 55, "method": "COHORT_MEDIAN",
                         "evidence_class": "SET_RARITY_PEERS", "confidence": "MEDIUM"})
    assert shown["is_estimate"] is True and shown["use"] == "DISPLAY_ONLY_NOT_A_MARKET_PRICE"


# Owner decision of 19 Dec 2026 (later the same day): no date beside a price. A date, "Checked",
# "Updated", "as of", "Last known" or a relative time.
PRICE_DATE = re.compile(
    r"\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d\d-\d\d|\b\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b"
    r"|\b(?:Checked|Updated|[Aa]s of|Last known|[Pp]riced on)\b|\(checked\b|\bchecked (?:on )?\d"
    r"|\b(?:days?|weeks?|hours?) ago\b")
# Dates that are not a price's date, shown on collector and seller screens: an import's age.
NOT_A_PRICE_DATE = {("owner-imports.js", '"1 day ago"'), ("owner-imports.js", "`${days} days ago`"),
                    ("owner-imports.js", "`${Math.floor(days / 7)} weeks ago`")}
DATE_CALL = re.compile(r"toLocale(?:Date)?String\(|shortDate\(|formatDate\(|ownerMoverDate\(")
MONEY_CALL = re.compile(r"\b(?:money|formatMoney|price|gbp|pounds)\(")


def test_the_date_check_catches_the_old_wording() -> None:
    for old in ("£9.00 · 02/12/2026", "£4.20 · 3 Dec 2026", "Checked 18 Dec", "Last known £3.00",
                "UK price: £24.99 (checked 2026-12-18).", "Updated 01/12/2026", "£1.00 · 2 days ago",
                "Historical value · Last known 08/10/2026", "as of 18 Dec"):
        assert PRICE_DATE.search(old), old
    for kept in ("£24.99", "£9.00–£12.00", "Historical value", "Out of date: £3.00 across 2 cards (last known)",
                 "Nothing is taken off sale automatically."):
        assert not PRICE_DATE.search(kept), kept


@pytest.mark.parametrize("name", COLLECTOR_SELLER_FILES)
def test_collector_and_seller_files_put_no_date_beside_a_price(name: str) -> None:
    path = STATIC / name
    offences = [f"{name}:{number}: {shown[:140]}" for number, shown in _shown_text(path)
                if PRICE_DATE.search(shown) and (name, shown) not in NOT_A_PRICE_DATE]
    if path.suffix == ".js":
        # A line that formats a price and a date together is a dated price.
        offences += [f"{name}:{number}: {line.strip()[:140]}"
                     for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                     if MONEY_CALL.search(line) and DATE_CALL.search(line)]
    assert not offences, "\n".join(offences)


def test_shared_value_text_has_no_date_and_founder_text_keeps_it() -> None:
    display = (STATIC / "reference-value-display.js").read_text(encoding="utf-8")
    body = display[display.index("  lastKnownText(ref, money) {"):]
    assert "return money(amount);" in body[:body.index("  text(item, money) {")]
    assert "description() {" in display and 'return "";' in display[display.index("description() {"):]
    assert "toLocaleDateString" not in display
    founder = (STATIC / "reference-value-source.js").read_text(encoding="utf-8")
    assert '"Last known " + money(ref.last_known_minor) + date' in founder
    assert '"Evidence checked " + time.toLocaleDateString("en-GB")' in founder
    assert '"computed " + time.toLocaleDateString("en-GB")' in founder


@pytest.mark.parametrize("system_code", ["POKEMON_TCG", "ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_FUSION_WORLD"])
def test_public_card_page_estimate_and_observed_price_carry_no_date(system_code: str, monkeypatch) -> None:
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    observed = {**_page_card({"market_value_minor": 2499, "source": "EBAY_ASKING", "label": "x", "seller_count": 5,
                              "checked_at": datetime(2026, 12, 12, tzinfo=timezone.utc)}), "system_code": system_code}
    fields = cp.card_fields(observed, set_gid=None, related=[], now=now)
    assert "UK price: £24.99." in fields["intro"] and not PRICE_DATE.search(fields["intro"])
    assert fields["price_checked"] == "2026-12-12"
    # A Drop Rate estimate shown on a public page (its own switch) is the bare figure too.
    monkeypatch.setattr(cp, "page_amount", lambda card: 42)
    estimated = {**_page_card(None), "system_code": system_code,
                 "drop_rate_estimate": {"estimate_minor": 42, "computed_at": "2026-12-18T07:00:00+00:00"}}
    fields = cp.card_fields(estimated, set_gid=None, related=[], now=now)
    assert "UK price: £0.42." in fields["intro"] and not PRICE_DATE.search(fields["intro"])
    assert fields["price_checked"] == "" and fields["price_gbp"] == ""


def test_pricing_rules_record_the_no_date_decision() -> None:
    rules = (ROOT / "docs" / "PRICING_RULES.md").read_text(encoding="utf-8")
    heading = "## Owner decision of 19 Dec 2026 (later the same day): no date beside a price"
    assert heading in rules and rules.index(heading) < rules.index("## Owner decision of 28 Nov 2026")
    assert "It doesn't need a date. You just need the price." in rules
    assert "The date stays where it was shown before" not in rules
