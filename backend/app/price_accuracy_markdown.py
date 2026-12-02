"""Markdown for the price accuracy report, and reading a filled-in sample back."""
from __future__ import annotations

import re

SAMPLE_HEADING = "## Hand-check sample"
SAMPLE_COLUMNS = ("Game", "Language", "Band", "Card", "Set", "Number", "Finish / rarity", "Reference",
                  "Stored value", "Source", "Date", "Cardmarket product",
                  "Real Cardmarket price", "Real eBay UK price", "Notes")
PRODUCTION_WARNING = ("**Built from the live database. The repository is public: do not commit this file "
                      "or its JSON twin.**")


def money(minor):
    return "not measured" if minor is None else f"£{minor / 100:,.2f}"


def count(value):
    return "not measured" if value is None else f"{value:,}"


def percent(value):
    return "nothing to compare" if value is None else f"{value:.1f}%"


def _cell(value):
    text = "" if value is None else str(value)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").strip()


def table(headers, rows):
    if not rows:
        return ["None found.", ""]
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines.extend("| " + " | ".join(_cell(value) for value in row) + " |" for row in rows)
    return lines + [""]


def _card(row):
    return [row.get("name"), row.get("set_name"), row.get("card_number"),
            " / ".join(str(v) for v in (row.get("finish"), row.get("rarity")) if v)]


def _like(row):
    return "yes" if row["like_for_like"] else "no: all-language guide"


def _day(text):
    return text[:10] if text else "none"


def render_markdown(report):
    head = report["headline"]
    out = [f"# Price accuracy report, {report['generated_at'][:10]}", ""]
    if report["data_source"] == "FIXTURE":
        out += ["**Format example built from made-up fixture cards. No figure here is a real price.**", ""]
    else:
        out += [PRODUCTION_WARNING, ""]
    out += [
        "Read-only measurement of the stored reference prices. It changes no price, Market Value, "
        "Store Price or rule. How each figure is counted: `docs/PRICE_ACCURACY_REPORT.md`.", "",
        f"Generated {report['generated_at']} · hand-check seed {report['seed']} · "
        f"{count(head['reference_cards_read'])} reference cards and "
        f"{count(head['storage_file_guides_read'])} storage-file guides read.", "",
        "## Headline", "",
    ]
    out += table(["Measure", "Value"], [
        ["Cards with a price / all cards (coverage receipt)",
         f"{count(head['coverage_priced'])} / {count(head['coverage_total'])}"],
        ["Cards priced at £1 or more", count(head["coverage_priced_at_100_minor_or_more"])],
        ["Current UK eBay asking averages", count(head["current_asking_averages"])],
        ["Expired stored prices", count(head["expired_prices"])],
        ["Prices saved for an identity the card no longer has", count(head["prices_saved_for_a_changed_identity"])],
        ["Cardmarket products priced onto different printings",
         count(head["cardmarket_products_on_different_printings"])],
        ["Cards on a wrongly shared Cardmarket product", count(head["cards_on_a_wrongly_shared_cardmarket_product"])],
        ["Cards whose number prefix is not their set code",
         f"{count(head['set_mismatch_cards'])} ({count(head['set_mismatch_cards_priced'])} priced)"],
        ["Cards with both an eBay average and a Cardmarket guide", count(head["ebay_and_cardmarket_both"])],
        ["of which a non-English card against an all-language guide (not in the shares)",
         count(head["ebay_and_cardmarket_both_other_language_on_all_language_guide"])],
        ["eBay within ±25% of Cardmarket (English cards)", percent(head["ebay_within_25_percent_of_cardmarket"])],
        ["eBay within ±50% of Cardmarket (English cards)", percent(head["ebay_within_50_percent_of_cardmarket"])],
    ])

    coverage = report["coverage"]
    out += ["## 1. Coverage", ""]
    if coverage.get("status") != "MEASURED":
        out += [f"Not measured: {coverage.get('reason', 'no coverage receipt')}", ""]
    else:
        out += [f"From the daily coverage receipt of {coverage.get('receipt_started_at')}, counted by "
                "`coverage_by_line`. Exact: a dated price for the exact printing and language, or the UK "
                "asking-based value. Guide: a Cardmarket guide covering all languages. A card is in one tier.", ""]
        out += table(["Game", "Language", "Cards", "Priced", "Priced £1 or more", "Exact", "Guide", "None", "Counted"],
                     [[line["system_code"], line["language"] or "—", count(line["total"]), count(line["priced"]),
                       count(line["priced_at_100_minor_or_more"]), count(line["exact"]), count(line["guide"]),
                       count(line["none"]), "measured" if line["status"] == "MEASURED" else
                       str(line["status"]).replace("_", " ").lower()] for line in coverage["by_line"]])

    out += ["## 2. Freshness", "",
            "A Cardmarket guide is current for 7 days and until it expires; a UK asking average for 3 days. "
            "\"Identity changed\" counts stored prices saved for a name, set or number the card no longer has; "
            "the app does not show them.", ""]
    out += table(["Game", "Language", "Oldest check", "Newest check", "Guides", "Guides expired",
                  "Asking rows", "Asking current", "Asking expired", "Expired in all", "Identity changed"],
                 [[line["system_code"], line["language"], _day(line["oldest"]), _day(line["newest"]),
                   count(line["guides"]), count(line["guides_expired"]), count(line["asking"]),
                   count(line["asking_current"]), count(line["asking_expired"]), count(line["expired"]),
                   count(line["identity_changed"])] for line in report["freshness"]])

    shared = report["shared_products"]
    out += ["## 3. Shared Cardmarket products", "",
            "One Cardmarket product id whose price is stored on more than one card, in three kinds. "
            "**Different printings** (the problem): two cards take the very same price figure but are not one "
            "printing in two languages, such as a parallel, promo, 1st Edition or alt art on the base card's "
            "product, or two rows that tell nothing apart. **Languages only** (expected): one printing in "
            "several languages on one figure; Cardmarket's guide covers all languages. **Finish fields** "
            "(expected): each card reads its own field of the product (normal and foil). Only different "
            "printings are counted as cards affected.", ""]
    out += table(["Game", "Shared products", "Different printings", "of which current on 2+ cards",
                  "Languages only", "Finish fields", "Cards affected", "Cards affected by language"],
                 [[game["system_code"], count(game["shared_products"]), count(game["different_printing_products"]),
                   count(game["different_printing_current"]), count(game["language_only_products"]),
                   count(game["finish_fields_products"]), count(game["cards_affected"]),
                   ", ".join(f"{language} {number:,}" for language, number
                             in game["cards_affected_by_language"].items())] for game in shared["by_game"]])

    def shared_rows(items):
        rows = []
        for item in items:
            cards = "; ".join(" · ".join(str(v) for v in (
                card["language"], card["name"], card["card_number"], card["finish"], card["rarity"],
                card["price_field"], money(card["value_minor"])) if v) for card in item["examples"])
            rows.append([item["system_code"], item["cardmarket_product_id"], item["cards"],
                         ", ".join(item["differs_by"]) or "nothing stored", cards])
        return rows
    columns = ["Game", "Cardmarket product", "Cards", "Cards differ by", "Cards"]
    out += ["### Different printings on one product (to fix)", ""]
    out += table(columns, shared_rows(shared["worst"]))
    out += ["### One printing in several languages (expected)", ""]
    out += table(columns, shared_rows(shared["language_only"]))
    out += ["### Normal and foil fields of one product (expected)", ""]
    out += table(columns, shared_rows(shared["finish_fields"]))

    mismatch = report["set_mismatch"]
    out += ["## 4. Set mismatch", "",
            "Cards whose collector number starts with one set code (OP02-013) while their set prints another "
            "([OP-01]). Reprints in a later set are genuine, so this is a list to check, not a list of errors. "
            "\"Not checkable\": the number or the set prints no code.", ""]
    out += table(["Game", "Language", "Checked", "Mismatched", "of which priced", "Not checkable"],
                 [[line["system_code"], line["language"], count(line["checked"]), count(line["mismatched"]),
                   count(line["mismatched_priced"]), count(line["not_checkable"])] for line in mismatch["by_line"]])
    out += ["### Largest groups", ""]
    out += table(["Game", "Language", "Set", "Set codes", "Number prefix", "Cards", "Priced", "Highest value",
                  "Example"],
                 [[item["system_code"], item["language"], item["set_name"], ", ".join(item["set_codes"]),
                   item["number_prefix"], count(item["cards"]), count(item["priced"]),
                   money(item["highest_value_minor"]) if item["highest_value_minor"] else "none",
                   f"{item['example']['name']} {item['example']['card_number']}"] for item in mismatch["worst"]])

    compare = report["ebay_vs_cardmarket"]
    out += ["## 5. eBay against Cardmarket", "",
            "Cards with a current UK asking average and a current Cardmarket guide. The asking average includes "
            "postage and Cardmarket does not. \"Held\": the app's own check (more than double and more than £3 "
            "apart) keeps the Cardmarket guide as the shown value. \"Like for like\": no for a non-English "
            "card, whose language-specific eBay average is set against Cardmarket's all-language guide; "
            "those lines are shown but left out of the headline shares.", ""]
    out += table(["Game", "Language", "Like for like", "Both", "Within ±25%", "Within ±50%", "Held by the app"],
                 [[line["system_code"], line["language"], _like(line), count(line["both"]),
                   f"{count(line['within_25'])} ({percent(line['share_within_25'])})",
                   f"{count(line['within_50'])} ({percent(line['share_within_50'])})",
                   count(line["held_by_app_check"])] for line in compare["by_line"]])
    out += ["### Largest disagreements", ""]
    out += table(["Game", "Language", "Like for like", "Card", "Set", "Number", "Finish / rarity", "eBay average",
                  "Sellers", "Cardmarket", "Difference", "Held"],
                 [[row["system_code"], row["language"], _like(row), *_card(row), money(row["ebay_minor"]),
                   row["sellers"], money(row["cardmarket_minor"]), f"{row['difference_percent']:+.1f}%",
                   "yes" if row["held_by_app_check"] else "no"] for row in compare["largest_disagreements"]])

    out += ["## 6. Highest prices to check", "",
            "The highest current values in each game. Magic, Yu-Gi-Oh! and Lorcana cards are stored in "
            "catalogue files, so they are named by their Cardmarket product id.", ""]
    for game in report["outliers"]:
        out += [f"### {game['system_code']}", ""]
        out += table(["Language", "Card", "Set", "Number", "Finish / rarity", "Value", "Source", "Date",
                      "Cardmarket product"],
                     [[row["language"], *_card(row), money(row["value_minor"]), row["source"], row["date"],
                       ", ".join(row["cardmarket_product_ids"])] for row in game["top"]])

    out += [SAMPLE_HEADING, "",
            f"Up to 20 cards per game across four value bands, chosen by seed {report['seed']} (the same seed "
            "picks the same cards). Fill in the last three columns: the real Near Mint price of the exact "
            "version in pounds, or leave a cell empty when there is none. Then score it with "
            "`--score` (see `docs/PRICE_ACCURACY_REPORT.md`).", ""]
    out += table(SAMPLE_COLUMNS, [
        [row["system_code"], row["language"], row["band"], *_card(row), row["reference"],
         money(row["stored_value_minor"]), row["source"], row["date"],
         ", ".join(row["cardmarket_product_ids"]), "", "", ""] for row in report["hand_check_sample"]])
    return "\n".join(out).rstrip() + "\n"


_SPLIT = re.compile(r"(?<!\\)\|")


def _pence(text):
    """Pence from a hand-typed price ("£1,234.50", "12", "0.8"); None when empty or not a price."""
    text = text.replace("£", "").replace(",", "").replace("GBP", "").strip()
    if not re.fullmatch(r"[0-9]+(\.[0-9]{1,2})?", text):
        return None
    pounds, _, pence = text.partition(".")
    value = int(pounds) * 100 + int((pence + "00")[:2])
    return value or None


def parse_sample(markdown):
    """The hand-check table of a report, as rows ``score_sample`` accepts."""
    lines = markdown.splitlines()
    try:
        start = lines.index(SAMPLE_HEADING)
    except ValueError:
        raise ValueError("No hand-check sample table in this file") from None
    rows, header = [], None
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        if not line.startswith("|"):
            continue
        cells = [cell.strip().replace("\\|", "|").replace("\\\\", "\\") for cell in _SPLIT.split(line)[1:-1]]
        if header is None:
            if tuple(cells) != SAMPLE_COLUMNS:
                raise ValueError("The hand-check table columns were changed")
            header = cells
            continue
        if all(set(cell) <= set("-: ") for cell in cells):
            continue
        if len(cells) != len(header):
            raise ValueError("A hand-check row has the wrong number of columns")
        row = dict(zip(header, cells))
        rows.append({"system_code": row["Game"], "language": row["Language"], "band": row["Band"],
                     "name": row["Card"], "reference": row["Reference"],
                     "stored_value_minor": _pence(row["Stored value"]),
                     "real_cardmarket_minor": _pence(row["Real Cardmarket price"]),
                     "real_ebay_uk_minor": _pence(row["Real eBay UK price"])})
    if header is None:
        raise ValueError("No hand-check sample table in this file")
    return rows
