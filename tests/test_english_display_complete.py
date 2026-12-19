"""Every Japanese printing shows English text (owner decision 19 Dec 2026: "That should be 100%.
That's just a translation job").

Fallback tiers after the exact sources: the reviewed translation table, the same Japanese text named
elsewhere in the library, then set name + number. Each is recorded with its own basis, an exact source
always wins, and nothing but display text changes.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from app import english_display as ed

OP, FW, PKM = "ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_FUSION_WORLD", "POKEMON_TCG"
NATIVE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def jp(system, provider_id, name, number, set_id="s", provider=None, rarity="Common", language="Japanese"):
    provider = provider or {OP: "Punk Records", FW: "Bandai Official", PKM: "TCGdex"}[system]
    return {"provider": provider, "system_code": system, "language": language, "provider_id": provider_id,
            "set_id": set_id, "name": name, "card_number": number, "number_key": number.split("/")[0],
            "rarity": rarity, "local_id": number.split("/")[0]}


def jset(system, set_id, name, provider=None):
    provider = provider or {OP: "Punk Records", FW: "Bandai Official", PKM: "TCGdex"}[system]
    return {"provider": provider, "system_code": system, "language": "Japanese", "set_id": set_id, "name": name}


def en(system, provider_id, name, number):
    return {"system_code": system, "provider_id": provider_id, "name": name, "card_number": number,
            "number_key": number.split("/")[0]}


def table(cards=(), sets=()):
    return {"cards": {(r["provider"], r["system_code"], "Japanese", r["provider_id"]): {**r, "language": "Japanese"}
                      for r in cards},
            "sets": {(r["provider"], r["system_code"], "Japanese", r["set_id"]): {**r, "language": "Japanese"}
                     for r in sets}}


def by_id(plan):
    return {row["provider_id"]: row for row in plan["cards"]}


LUFFY = {"provider": "Bandai Official", "system_code": OP, "provider_id": "P-132", "original": "モンキー・Ｄ・ルフィ",
         "english": "Monkey.D.Luffy", "derivation": "LIBRARY_ENGLISH_SAME_CHARACTER"}


# --- the shipped table ------------------------------------------------------------------------------

def test_the_shipped_table_loads_and_every_row_is_clean_english():
    loaded = ed.load_translations()
    raw = json.loads(ed.TRANSLATIONS_PATH.read_text(encoding="utf-8"))
    assert raw["rule"] == "REVIEWED_TRANSLATION" and raw["reviewed"] == "2026-12-19"
    assert len(loaded["cards"]) == len(raw["cards"]) >= 669 and len(loaded["sets"]) == 10
    for row in [*raw["cards"], *raw["sets"]]:
        assert not NATIVE.search(row["english"]) and row["original"] and row["derivation"] in raw["derivations"]
    # the 66 One Piece / Fusion World printings with no English printing are all there
    bandai = [r for r in raw["cards"] if r["system_code"] in (OP, FW)]
    assert len(bandai) == 66
    # vintage machine-translated names are read back to the official English card
    vintage = {r["provider_id"]: r["english"] for r in raw["cards"] if r["system_code"] == PKM}
    assert vintage["neo1-001"] == "Oddish" and vintage["neo4-022"] == "Dark Typhlosion"
    assert vintage["PMCG5-074"] == "Charity" and vintage["neo2-023"] == "Unown I"
    assert {r["set_id"]: r["english"] for r in raw["sets"]}["PMCG6"] == "Challenge from the Darkness"


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(rule="X"),
    lambda p: p["cards"][0].update(english="モンキー"),
    lambda p: p["cards"][0].pop("original"),
    lambda p: p["cards"].append(dict(p["cards"][0])),
    lambda p: p.update(cards="nope"),
])
def test_a_malformed_table_is_refused_whole(tmp_path, mutate):
    payload = {"rule": "REVIEWED_TRANSLATION", "reviewed": "2026-12-19", "cards": [dict(LUFFY, language="Japanese")],
               "sets": []}
    mutate(payload)
    path = tmp_path / "t.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        ed.load_translations(path)


def test_a_missing_table_means_no_reviewed_rows_not_a_crash(monkeypatch, tmp_path):
    monkeypatch.setattr(ed, "TRANSLATIONS_PATH", tmp_path / "missing.json")
    ed.reviewed_translations.cache_clear()
    try:
        assert ed.reviewed_translations() == {"cards": {}, "sets": {}}
    finally:
        ed.reviewed_translations.cache_clear()


# --- the tiers ---------------------------------------------------------------------------------------

def test_reviewed_translation_names_a_printing_no_exact_source_names():
    card = jp(OP, "P-132", "モンキー・Ｄ・ルフィ", "P-132", "550901", provider="Bandai Official")
    row = by_id(ed.build_plan([card], [], [], [], translations=table([LUFFY])))["P-132"]
    assert (row["name_en"], row["name_basis"], row["exact_basis"]) == (
        "Monkey.D.Luffy", "REVIEWED_TRANSLATION", "ENGLISH_PRINTING_ABSENT")
    assert row["source_name"] == "モンキー・Ｄ・ルフィ"  # the original stays what it was read from


def test_an_exact_source_always_wins_over_the_table():
    card = jp(OP, "P-132", "モンキー・Ｄ・ルフィ", "P-132", "550901", provider="Bandai Official")
    plan = ed.build_plan([card], [], [en(OP, "P-132", "Monkey D. Luffy (Promo)", "P-132")], [],
                         translations=table([LUFFY]))
    row = by_id(plan)["P-132"]
    assert (row["name_en"], row["name_basis"]) == ("Monkey D. Luffy (Promo)", "LIBRARY_SAME_PRINTING_ID")
    assert "exact_basis" not in row


def test_a_table_row_for_other_text_is_not_used():
    card = jp(OP, "P-132", "モンキー・D・ルフィ（別）", "P-132", "550901", provider="Bandai Official")
    row = by_id(ed.build_plan([card], [], [], [], translations=table([LUFFY])))["P-132"]
    assert row["name_basis"] != "REVIEWED_TRANSLATION"


def test_two_japanese_printings_of_one_card_stay_distinct_rows():
    cards = [jp(OP, "P-080", "モンキー・D・ルフィ", "P-080", "550901"),
             jp(OP, "P-080_p1", "モンキー・D・ルフィ", "P-080", "550901")]
    rows = [dict(LUFFY, provider="Punk Records", provider_id=pid, original="モンキー・D・ルフィ") for pid in ("P-080", "P-080_p1")]
    plan = ed.build_plan(cards, [], [], [], translations=table(rows))
    assert [r["provider_id"] for r in plan["cards"]] == ["P-080", "P-080_p1"]
    assert {r["language"] for r in plan["cards"]} == {"Japanese"}
    assert {r["name_basis"] for r in plan["cards"]} == {"REVIEWED_TRANSLATION"}


SPECIES = [("ピカチュウ", "Pikachu"), ("ライチュウ", "Raichu"), ("イーブイ", "Eevee"), ("ミュウ", "Mew"), ("ゼニガメ", "Squirtle")]


def read_set(set_id, trainer, english):
    """A set whose provider names pass the cross-check: five species to compare, one trainer at 006."""
    cards = [jp(PKM, f"{set_id}-{i + 1}", ja, f"{i + 1:03d}/10", set_id) for i, (ja, _) in enumerate(SPECIES)]
    cards.append(jp(PKM, f"{set_id}-6", trainer, "006/10", set_id))
    names = {f"{i + 1:03d}": name for i, (_, name) in enumerate(SPECIES)} | {"006": english}
    return cards, {"names": names, "english_listed": False}


def test_same_japanese_text_named_exactly_elsewhere_names_the_reprint():
    cards, published = read_set("A", "ふしぎなアメ", "Rare Candy")
    cards.append(jp(PKM, "B-9", "ふしぎなアメ", "009/10", "B"))
    rows = by_id(ed.build_plan(cards, [], [], [], {"A": published}, translations=table()))
    assert rows["A-6"]["name_basis"] == "CARDTRADER_JAPANESE_EXPANSION_NUMBER"
    assert (rows["B-9"]["name_en"], rows["B-9"]["name_basis"]) == ("Rare Candy", "LIBRARY_SAME_JAPANESE_NAME")
    assert rows["B-9"]["exact_basis"] == "SOURCE_NOT_READ"


def test_same_text_given_two_english_names_elsewhere_is_not_used():
    a, published_a = read_set("A", "ボスの指令", "Boss's Orders (Ghetsis)")
    c, published_c = read_set("C", "ボスの指令", "Boss's Orders (Lysandre)")
    cards = a + c + [jp(PKM, "B-9", "ボスの指令", "009/10", "B")]
    rows = by_id(ed.build_plan(cards, [jset(PKM, "B", "謎のセット")], [], [], {"A": published_a, "C": published_c},
                               translations=table()))
    assert rows["A-6"]["name_basis"] == rows["C-6"]["name_basis"] == "CARDTRADER_JAPANESE_EXPANSION_NUMBER"
    assert rows["B-9"]["name_basis"] == "UNIDENTIFIED_SET_AND_NUMBER"
    assert rows["B-9"]["name_en"] == "B 009/10"  # no English set name either: the set id, never Japanese


def test_last_resort_is_the_english_set_name_and_number_and_is_listed():
    plan = ed.build_plan([jp(PKM, "PMCG9-001", "謎のカード", "001/10", "PMCG1")], [jset(PKM, "PMCG1", "拡張パック")],
                         [], [], translations=table(sets=[{"provider": "TCGdex", "system_code": PKM, "set_id": "PMCG1",
                                                            "original": "拡張パック", "english": "Expansion Pack",
                                                            "derivation": "CARDTRADER_EXPANSION_NAME"}]))
    assert by_id(plan)["PMCG9-001"]["name_en"] == "Expansion Pack 001/10"
    assert plan["sets"][0]["name_basis"] == "REVIEWED_TRANSLATION"
    assert plan["report"]["unidentified"] == ["PMCG9-001"] and plan["report"]["unidentified_count"] == 1


def test_a_latin_name_the_table_corrects_is_shown_properly():
    raw = {"provider": "TCGdex", "system_code": PKM, "provider_id": "neo2-025", "original": "d",
           "english": "Unown D", "derivation": "CARDTRADER_ENGLISH_NAME_SAME_EXPANSION"}
    row = by_id(ed.build_plan([jp(PKM, "neo2-025", "d", "", "neo2")], [], [], [], translations=table([raw])))["neo2-025"]
    assert (row["name_en"], row["name_basis"]) == ("Unown D", "REVIEWED_TRANSLATION")
    # a plain Latin name with no table row is left as it is (no row written)
    row = by_id(ed.build_plan([jp(PKM, "x", "Bayleef", "", "neo1")], [], [], [], translations=table()))["x"]
    assert (row["name_en"], row["name_basis"]) == (None, "ALREADY_ENGLISH")


def test_reviewed_expansion_name_stands_when_its_cross_check_could_not_run():
    plan = ed.build_plan([], [jset(PKM, "SM6", "禁断の光")], [], [], translations=table())
    assert (plan["sets"][0]["name_en"], plan["sets"][0]["name_basis"]) == ("Forbidden Light", "REVIEWED_TRANSLATION")


def test_korean_rows_are_not_given_fallback_names():
    row = by_id(ed.build_plan([jp(PKM, "k-1", "피카츄", "001/10", "K1", language="Korean")], [], [], [],
                              translations=table()))["k-1"]
    assert row["name_en"] is None


def test_the_shipped_table_brings_every_listed_printing_to_english():
    raw = json.loads(ed.TRANSLATIONS_PATH.read_text(encoding="utf-8"))
    cards = [jp(r["system_code"], r["provider_id"], r["original"], "001", "x", provider=r["provider"]) for r in raw["cards"]]
    plan = ed.build_plan(cards, [], [], [])
    assert all(r["name_en"] or r["name_basis"] == "ALREADY_ENGLISH" for r in plan["cards"])
    assert all(not NATIVE.search(r["name_en"] or "") for r in plan["cards"])
    assert plan["report"]["unidentified_count"] == 0


# --- writing it ------------------------------------------------------------------------------------

def test_a_fallback_made_while_the_source_was_down_never_replaces_a_stored_exact_name():
    card = jp(PKM, "SV9-094", "アイリスの闘志", "094/100", "SV9")
    plan = ed.build_plan([card], [], [], [], {}, translations=table())
    assert by_id(plan)["SV9-094"]["exact_basis"] == "SOURCE_NOT_READ"
    exact = {("TCGdex", PKM, "Japanese", "SV9-094"): {"name_en": "Iris's Fighting Spirit", "source_name": "アイリスの闘志",
                                                      "name_basis": "CARDTRADER_JAPANESE_EXPANSION_NUMBER"}}
    assert ed.changes(plan, exact, {})[0] == []
    # nothing stored, or only an earlier fallback: the fallback is written (and rewritten idempotently)
    assert [r["provider_id"] for r in ed.changes(plan, {}, {})[0]] == ["SV9-094"]
    earlier = {("TCGdex", PKM, "Japanese", "SV9-094"): {"name_en": "SV9 094/100", "source_name": "アイリスの闘志",
                                                        "name_basis": "UNIDENTIFIED_SET_AND_NUMBER"}}
    assert [r["provider_id"] for r in ed.changes(plan, earlier, {})[0]] == ["SV9-094"]
    assert ed.changes(plan, {}, {}) == ed.changes(plan, {}, {})


def test_a_set_whose_names_are_fallbacks_is_asked_again_until_the_exact_source_answers():
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    card = jp(PKM, "SV9-094", "アイリスの闘志", "094/100", "SV9")
    key = ("TCGdex", PKM, "Japanese", "SV9-094")
    fresh = {"source_name": "アイリスの闘志", "resolved_at": now - timedelta(days=1)}
    assert ed.sets_to_read([card], {key: {**fresh, "name_basis": "CARDTRADER_JAPANESE_EXPANSION_NUMBER"}},
                           now=now.timestamp()) == []
    for basis in ed.FALLBACK_BASES:
        assert ed.sets_to_read([card], {key: {**fresh, "name_basis": basis}}, now=now.timestamp()) == ["SV9"]
