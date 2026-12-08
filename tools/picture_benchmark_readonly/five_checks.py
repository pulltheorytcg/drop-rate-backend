"""The owner's five checks (Plan 25 D2 addendum, 8 Dec 2026): is this candidate printing the card in the photo?

Each check returns AGREE / DISAGREE / UNREAD (could not read) with its evidence:
  name     the free reader's name and lower text against the printing's name;
  number   the collector numbers read against the printing's number;
  type     card kind words and the rarity code printed beside the number, against the printing's card type
           (card library evidence) and rarity;
  set      where the set is printed: the number's set prefix (One Piece, Dragon Ball Masters / Fusion World), the
           set total after the slash and a printed set code (Pokemon), against the printing's set;
  picture  the photo against our stock picture of THAT printing, compared with every other printing of the number.

Where each is read and what the catalogue lacks, per game (GAMES below):
- One Piece: name at the bottom (lower cut); number bottom right with the rarity after it (C/UC/R/SR/SEC/L/P/SP);
  kind word above the name (LEADER/CHARACTER/EVENT/STAGE). The set prefix is part of the number; a reprint
  (PRB-01/02, starter decks) keeps the original number, so the set of a reprint is never readable from text:
  the picture (border, stamp) has to separate it. Card type in the library: yes (evidence.card_type).
- Dragon Ball Super Masters: name in the top band; number with rarity (BT18-043UC); kind (BATTLE/LEADER/EXTRA/
  UNISON, Z-…). Pre-release and booster printings share the number and the artwork: only a stamp separates them,
  which the picture check sees only when the stock picture shows it. Card type in the library: yes.
- Dragon Ball Super Fusion World: name lower half; number FB07-010 / FS / FP / SB / E; kind (LEADER/BATTLE/EXTRA).
  Card type in the library: no (catalogue gap); rarity missing on most library rows.
- Pokemon: name in the top band; number nnn/ttt bottom left with the set code (e.g. sv3, M2a) beside it on
  newer cards; kind words Trainer/Energy (Pokemon cards carry none). The set total is the set check. Every
  library printing shares its artwork across finishes (evidence.shared_finish_artwork), so the picture can never
  separate Normal from Reverse Holo; card type in the library: no (catalogue gap).
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping, Sequence

AGREE, DISAGREE, UNREAD = "AGREE", "DISAGREE", "UNREAD"
CHECKS = ("name", "number", "type", "set", "picture")
PICTURE_MARGIN = 0.08       # the production picture margin (distinct + ORB)
PICTURE_FLOOR = 0.50

GAMES: dict[str, dict[str, Any]] = {
    "ONE_PIECE_CARD_GAME": {"kinds": ("LEADER", "CHARACTER", "EVENT", "STAGE", "DON"),
                            "rarities": ("SEC", "SR", "SP", "UC", "C", "R", "L", "P"), "set": "number_prefix"},
    "DRAGON_BALL_SUPER_MASTERS": {"kinds": ("Z-LEADER", "Z-BATTLE", "Z-EXTRA", "LEADER", "BATTLE", "EXTRA", "UNISON"),
                                  "rarities": ("SCR", "SPR", "SR", "UC", "C", "R", "PR"), "set": "number_prefix"},
    "DRAGON_BALL_SUPER_FUSION_WORLD": {"kinds": ("LEADER", "BATTLE", "EXTRA"),
                                       "rarities": ("SCR", "SR", "UC", "C", "R", "L", "PR"), "set": "number_prefix"},
    "POKEMON_TCG": {"kinds": ("TRAINER", "ENERGY", "SUPPORTER", "ITEM", "STADIUM"),
                    "rarities": (), "set": "total_and_code"},
}


def _upper(text: object) -> str:
    return str(text or "").upper()


def _key(text: object) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


RARITY_NAMES = {"COMMON": "C", "UNCOMMON": "UC", "RARE": "R", "SUPERRARE": "SR", "SECRETRARE": "SEC", "SECRET": "SEC",
                "LEADER": "L", "PROMO": "P", "PROMOTION": "P", "SPECIAL": "SP", "SPECIALRARE": "SPR", "SPECIALCARD": "SP",
                "SCR": "SCR", "SECRETRARECARD": "SCR"}


def rarity_code(value: object) -> str:
    """"Super Rare" / "SR" / "sr" -> "SR"."""
    compact = re.sub(r"[^A-Z]", "", _upper(value))
    return RARITY_NAMES.get(compact, compact)


def check_number(reads: Sequence[str], number: object, same_number: Callable) -> dict[str, Any]:
    if not reads:
        return {"verdict": UNREAD, "evidence": "no number read"}
    if any(same_number(read, number) or same_number(number, read) for read in reads):
        return {"verdict": AGREE, "evidence": f"read {', '.join(reads[:3])}"}
    return {"verdict": DISAGREE, "evidence": f"read {', '.join(reads[:3])}"}


def _cjk(text: object) -> bool:
    return any("\u3040" <= ch <= "\u30ff" or "\u4e00" <= ch <= "\u9fff" for ch in str(text or ""))


def name_language_gap(name: object, language: object) -> bool:
    """The stored name is not in the card's own language (Japanese card with a Latin name, or the reverse)."""
    lang = str(language or "").strip().lower()
    if not name or lang not in ("japanese", "english"):
        return False
    return (lang == "japanese") != _cjk(name)


def check_name(text: str, name: object, name_agrees: Callable, other_names: Sequence[str] = (),
               language: object = None) -> dict[str, Any]:
    """AGREE when the printing's name is in the read text. DISAGREE only on evidence: the text holds ANOTHER card's
    name for the same number. A name simply not found (noisy text, another script) is UNREAD, not a disagreement.
    Compared in the card's own language: a Japanese printing needs a Japanese read (today's reader reads Latin
    only), and a printing whose stored name is not in its language is reported as a catalogue gap."""
    if not name:
        return {"verdict": UNREAD, "evidence": "printing has no name"}
    if name_language_gap(name, language):
        return {"verdict": UNREAD, "evidence": f"catalogue gap: the {language} printing's name is stored as {name}"}
    if str(language or "").strip().lower() == "japanese" and not _cjk(text):
        return {"verdict": UNREAD, "evidence": "Japanese card: no Japanese text read (the reader reads Latin)"}
    if name_agrees(text, [str(name)]):
        return {"verdict": AGREE, "evidence": str(name)}
    mine = _key(name)
    rival = next((other for other in other_names if _key(other) and _key(other) != mine and mine not in _key(other)
                  and _key(other) not in mine and name_agrees(text, [other])), None)
    if rival:
        return {"verdict": DISAGREE, "evidence": f"read text holds {rival}, not {name}"}
    return {"verdict": UNREAD, "evidence": "name not found in the read text"}


def read_rarity(strip_text: str, number: object, rarities: Sequence[str]) -> str | None:
    """The rarity code printed straight after the number (BT18-043UC, OP06-119 SR)."""
    if not rarities or not number:
        return None
    digits = re.escape(_upper(number)).replace(r"\-", r"[-‐–—]?")
    found = re.search(digits + r"[\s|]*(" + "|".join(sorted(rarities, key=len, reverse=True)) + r")\b", _upper(strip_text))
    return found.group(1) if found else None


def check_type(text: str, strip_text: str, game: str, number: object, rarity: object, card_type: object) -> dict[str, Any]:
    spec = GAMES.get(game or "", {})
    # The kind is printed as its own capitalised word ("CHARACTER", "BATTLE"); the same word inside rules text
    # ("your Characters") is not it, so only an all-capital word on its own counts.
    kinds = [k for k in spec.get("kinds", ()) if re.search(r"(?<![A-Za-z])" + re.escape(k) + r"(?![A-Za-z])", str(text or ""))]
    read_r = read_rarity(strip_text, number, spec.get("rarities", ()))
    have_kind, have_rarity = bool(card_type), bool(rarity)
    agree = disagree = False
    evidence = []
    if kinds and have_kind:
        hit = any(_upper(card_type).replace(" ", "") == k.replace(" ", "") or k in _upper(card_type) for k in kinds)
        agree |= hit
        disagree |= not hit
        evidence.append(f"kind read {kinds[0]} vs {card_type}")
    elif game == "POKEMON_TCG" and kinds and not have_kind:
        evidence.append(f"kind read {kinds[0]}; no card type in the catalogue")
    if read_r and have_rarity:
        hit = rarity_code(read_r) == rarity_code(rarity)
        agree |= hit
        disagree |= not hit
        evidence.append(f"rarity read {read_r} vs {rarity}")
    if disagree:
        return {"verdict": DISAGREE, "evidence": "; ".join(evidence)}
    if agree:
        return {"verdict": AGREE, "evidence": "; ".join(evidence)}
    return {"verdict": UNREAD, "evidence": "; ".join(evidence) or "no kind or rarity read, or none in the catalogue"}


def set_code(set_id: object, set_name: object) -> str:
    """OP06 / PRB02 / BT18 / sv3 …: the printing's set code from the library's set_id, else the [..] in its name."""
    text = str(set_id or "")
    if not text:
        bracket = re.search(r"\[([A-Za-z]+)-?(\d+[a-z]?)\]", str(set_name or ""))
        text = f"{bracket.group(1)}{bracket.group(2)}" if bracket else ""
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def check_set(game: str, reads: Sequence[str], strip_text: str, number: object, set_id: object,
              set_name: object) -> dict[str, Any]:
    code = set_code(set_id, set_name)
    how = GAMES.get(game or "", {}).get("set")
    if how == "number_prefix":
        prefix = re.sub(r"[^A-Z0-9]", "", _upper(number).split("-")[0])
        read_prefixes = {re.sub(r"[^A-Z0-9]", "", _upper(r).split("-")[0]) for r in reads if "-" in str(r)}
        if not read_prefixes:
            return {"verdict": UNREAD, "evidence": "no set prefix read"}
        if not code:
            return {"verdict": UNREAD, "evidence": "printing has no set code"}
        if code == prefix:
            return ({"verdict": AGREE, "evidence": f"read {sorted(read_prefixes)} = set {code}"} if prefix in read_prefixes
                    else {"verdict": DISAGREE, "evidence": f"read {sorted(read_prefixes)} vs set {code}"})
        reprint_mark = code[:3] in _upper(strip_text).replace("-", "")
        return ({"verdict": AGREE, "evidence": f"reprint mark {code} read"} if reprint_mark
                else {"verdict": UNREAD, "evidence": f"printing is from {code}, which keeps the number {prefix}: not printed as text"})
    if how == "total_and_code":
        totals = {str(r).split("/")[1].lstrip("0") for r in reads if "/" in str(r) and str(r).split("/")[1]}
        want = str(number or "").split("/")[1].lstrip("0") if "/" in str(number or "") else ""
        if code and re.search(r"\b" + re.escape(code) + r"\b", re.sub(r"[^A-Z0-9 ]", " ", _upper(strip_text))):
            return {"verdict": AGREE, "evidence": f"set code {code} read"}
        if totals and want:
            return ({"verdict": AGREE, "evidence": f"total /{want} read"} if want in totals
                    else {"verdict": DISAGREE, "evidence": f"totals {sorted(totals)} vs /{want}"})
        return {"verdict": UNREAD, "evidence": "no set total or code read"}
    return {"verdict": UNREAD, "evidence": "no set rule for this game"}


def picture_scores(card, refs: Sequence[Mapping[str, Any]], pictures: Mapping[str, bytes], embedder, art_crop,
                   cache: dict | None = None) -> dict[str, dict[str, float]]:
    """Whole-card and art similarity of the photo to every reference picture, keyed by image URL."""
    import io  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415
    whole_vec, art_vec = embedder.embed(card), embedder.embed(art_crop(card))
    cache = cache if cache is not None else {}
    out = {}
    for ref in refs:
        url = ref.get("image_url")
        if not url or url in out:
            continue
        if url not in cache:
            blob = pictures.get(url)
            if blob is None:
                continue
            with Image.open(io.BytesIO(blob)) as raw:
                picture = raw.convert("RGB")
                cache[url] = (embedder.embed(picture), embedder.embed(art_crop(picture)))
        whole, art = cache[url]
        out[url] = {"whole": float(whole @ whole_vec), "art": float(art @ art_vec)}
    return out


def check_picture(url: object, scores: Mapping[str, Mapping[str, float]], margin: float = PICTURE_MARGIN,
                  floor: float = PICTURE_FLOOR) -> dict[str, Any]:
    """AGREE: this printing's picture leads every other printing of the number by the margin (art region; the
    whole card when it is the only one) and clears the floor. DISAGREE: another printing leads it by the margin,
    or it is under the floor. UNREAD: no picture, or too close to call (shared or near-identical artwork)."""
    if not url or url not in scores:
        return {"verdict": UNREAD, "evidence": "no stock picture for this printing"}
    mine = scores[url]
    others = [s for u, s in scores.items() if u != url]
    if mine["whole"] < floor - 0.10:
        return {"verdict": DISAGREE, "evidence": f"whole {mine['whole']:.2f} under the floor"}
    if not others:
        return ({"verdict": AGREE, "evidence": f"only printing; whole {mine['whole']:.2f}"} if mine["whole"] >= floor
                else {"verdict": UNREAD, "evidence": f"only printing; whole {mine['whole']:.2f} near the floor"})
    best_other = max(s["art"] for s in others)
    lead = mine["art"] - best_other
    if lead >= margin and mine["whole"] >= floor:
        return {"verdict": AGREE, "evidence": f"art leads the next printing by {lead:.2f}", "lead": round(lead, 3)}
    if lead <= -margin:
        return {"verdict": DISAGREE, "evidence": f"another printing leads by {-lead:.2f}", "lead": round(lead, 3)}
    return {"verdict": UNREAD, "evidence": f"within {abs(lead):.2f} of another printing", "lead": round(lead, 3)}


def five_checks(printing: Mapping[str, Any], *, game: str, reads: Sequence[str], strip_text: str, name_text: str,
                scores: Mapping[str, Mapping[str, float]], same_number: Callable, name_agrees: Callable,
                other_names: Sequence[str] = ()) -> dict[str, Any]:
    text = f"{name_text} | {strip_text}"
    return {"name": check_name(text, printing.get("name"), name_agrees, other_names, printing.get("language")),
            "number": check_number(reads, printing.get("number"), same_number),
            "type": check_type(text, strip_text, game, printing.get("number"), printing.get("rarity"), printing.get("card_type")),
            "set": check_set(game, reads, strip_text, printing.get("number"), printing.get("set_id"), printing.get("set_name")),
            "picture": check_picture(printing.get("image_url"), scores)}


def combination(checks: Mapping[str, Mapping[str, Any]]) -> str:
    """5/5, or e.g. "4/5 (set unread)", "3/5 (type, set unread)", "picture disagrees"."""
    verdicts = {name: checks[name]["verdict"] for name in CHECKS}
    disagree = [n for n, v in verdicts.items() if v == DISAGREE]
    unread = [n for n, v in verdicts.items() if v == UNREAD]
    agree = sum(1 for v in verdicts.values() if v == AGREE)
    label = f"{agree}/5"
    if unread:
        label += f" ({', '.join(unread)} unread)"
    if disagree:
        label += f" [{', '.join(disagree)} disagree]"
    return label


def five_check_verified(checks: Mapping[str, Mapping[str, Any]], margin: float = PICTURE_MARGIN) -> bool:
    """The separate label tier: all five agree and the picture leads every other printing by the margin."""
    picture = checks["picture"]
    return all(checks[n]["verdict"] == AGREE for n in CHECKS) and (picture.get("lead") is None or picture["lead"] >= margin)
