"""Replay inputs for R7c (12 Dec 2026, R7c live part 2): deterministic, generated from a fixed seed.

Each case is what the bench stores for one scan before R7c decides (scan_bench.run, "vector_data"): the reader's nearest
list (url, sim), the library rows those URLs belong to, today's text candidates with their picture similarities, rule
4's union rows, the whole read text, and today's free answer (or none). They exercise every branch the scored decision
has: exact, look-alike, one-digit, last-digits, prefix-only and OCR-tail number reads; contradicting clean numbers;
names read whole, with letters dropped, or not at all; the true card inside and outside the top 60 and the top 200;
URLs the library does not hold; text candidates with no picture; same names across numbers; and today answering.

tests/fixtures/r7c_golden.json holds, per case, the decision the SCORED bench code (c1c8389) made on these inputs, and
a digest of the inputs, so a change to this generator cannot pass silently. Nothing here is a real scan: the bench
never writes a scan's read text out (and test-side scans are never looked at).
"""
from __future__ import annotations

import hashlib
import json
import random
from typing import Any

SEED = 20261212
CASES = 240
GAMES = {
    "ONE_PIECE_CARD_GAME": {"prefixes": ["OP05", "OP06", "OP07", "EB01", "ST10"], "kind": "prefixed"},
    "DRAGON_BALL_SUPER_MASTERS": {"prefixes": ["BT18", "BT20", "SD21"], "kind": "prefixed"},
    "DRAGON_BALL_SUPER_FUSION_WORLD": {"prefixes": ["FB01", "FB02", "FB03"], "kind": "prefixed"},
    "POKEMON_TCG": {"totals": ["187", "091", "198", "165"], "kind": "fraction"},
}
NAMES = ["Monkey.D.Luffy", "Roronoa Zoro", "Nami", "Jewelry Bonney", "Trafalgar Law", "Kyros", "Charizard ex",
         "Pikachu", "Gardevoir ex", "Son Goku", "Vegeta", "Mijorin, North Galaxy Warrior", "Frieza", "Sabo",
         "Portgas.D.Ace", "Eustass Kid", "Mewtwo", "Gengar", "Trunks", "Piccolo", "Shanks", "Yamato", "Uta",
         "Iono", "Miraidon ex", "Koby", "Garp", "Bulma", "Gohan", "Lucario"]
SYLLABLES = ["zeph", "kar", "mol", "tri", "vex", "dul", "ser", "quin", "bra", "lio", "nax", "gor"]
LOOKALIKE = {"0": "8", "8": "6", "6": "5", "3": "8", "1": "7", "4": "9", "5": "6", "7": "1", "9": "4", "2": "7"}


def _number(game: str, rng: random.Random) -> str:
    spec = GAMES[game]
    if spec["kind"] == "fraction":
        total = rng.choice(spec["totals"])
        return f"{rng.randint(1, int(total) + 20):03d}/{total}"
    return f"{rng.choice(spec['prefixes'])}-{rng.randint(1, 120):03d}"


def catalogue(rng: random.Random) -> dict[str, list[dict[str, Any]]]:
    """Per game, about 330 printings: 150 numbers, one to three printings each, names shared across numbers."""
    out: dict[str, list[dict[str, Any]]] = {}
    for game in GAMES:
        rows, seen = [], set()
        while len(seen) < 150:
            number = _number(game, rng)
            if number in seen:
                continue
            seen.add(number)
            # a fifth of the cards have a name no other number shares (a name-only read can then lead: rule 6)
            name = rng.choice(NAMES) if rng.random() < 0.8 else (
                rng.choice(SYLLABLES).title() + rng.choice(SYLLABLES) + " " + rng.choice(SYLLABLES).title() + "ron")
            for p in range(rng.choice((1, 1, 2, 3))):
                pid = f"{game[:2].lower()}-{number.replace('/', '_')}-p{p}"
                rows.append({"provider": "lib", "provider_id": pid, "name": name + (" (Parallel)" if p == 2 else ""),
                             "card_number": number, "number": number, "language": rng.choice(("en", "en", "ja")),
                             "image_url": f"https://img.example/{pid}.png",
                             "set_id": number.split("-")[0] if "-" in number else f"sv{number.split('/')[1]}",
                             "rarity": rng.choice(("C", "R", "SR", None)), "system_code": game})
        out[game] = rows
    return out


def _drop_letters(name: str, rng: random.Random, n: int) -> str:
    letters = list(name)
    for _ in range(min(n, max(0, len(letters) - 3))):
        letters.pop(rng.randrange(1, len(letters)))
    return "".join(letters)


def _number_read(number: str, mode: str, rng: random.Random) -> str:
    prefix, sep, digits = number.partition("-") if "-" in number else ("", "", number)
    if mode == "exact":
        return number
    if mode == "lookalike":
        i = rng.randrange(len(number))
        ch = number[i]
        return number[:i] + LOOKALIKE.get(ch, ch) + number[i + 1:]
    if mode == "one_off":
        i = max(i for i, ch in enumerate(number) if ch.isdigit())
        return number[:i] + str((int(number[i]) + 3) % 10) + number[i + 1:]
    if mode == "tail" and sep:
        return f"{prefix}-{digits}{rng.randint(0, 9)}"
    if mode == "last_digits":
        core = digits.split("/")[0]
        return f"{rng.choice('#X%')}{core}{rng.choice('#X')}"
    if mode == "prefix_only" and sep:
        return f"{prefix} {rng.choice(('ROMANCE', 'DAWN', 'LEADER'))}"
    if mode == "spaced" and sep:
        return f"{prefix} {digits}"
    return ""


def case(rng: random.Random, lib: dict[str, list[dict[str, Any]]], n: int) -> dict[str, Any]:
    game = rng.choice(list(GAMES))
    rows = lib[game]
    true = rng.choice(rows)
    same_card = [r for r in rows if r["card_number"] == true["card_number"]]
    others = [r for r in rows if r["card_number"] != true["card_number"]]
    rng.shuffle(others)
    # The reader's nearest list: k = 200 (fewer for a small gallery), the true printings at a chosen rank or absent.
    rank = rng.choice((0, 0, 1, 2, 5, 12, 30, 59, 60, 61, 90, 150, 199, 200, 260, None))
    order = others[:200]
    if rank is not None:
        for j, r in enumerate(same_card):
            order.insert(min(len(order), rank + j), r)
    order = order[:200]
    sim = rng.uniform(0.62, 0.86)
    nearest, url_rows = [], {}
    for r in order:
        nearest.append({"url": r["image_url"], "sim": round(sim, 4)})
        sim -= rng.choice((0.0, 0.0001, 0.0004, 0.001, 0.002))
        if rng.random() > 0.04:                       # a few library URLs the fingerprint table does not hold
            url_rows[r["image_url"]] = r
    # The read: name (whole / letters dropped / another card's / none), number (many forms), set code, noise.
    name_mode = rng.choice(("whole", "whole", "dropped", "other", "none", "jp_none"))
    name_read = {"whole": true["name"].split(" (")[0], "dropped": _drop_letters(true["name"].split(" (")[0], rng, 2),
                 "other": rng.choice(NAMES), "none": "", "jp_none": "ルフィ"}[name_mode]
    number_mode = rng.choice(("exact", "exact", "exact", "lookalike", "one_off", "tail", "last_digits", "prefix_only",
                              "spaced", "none", "contradict", "contradict_other_kind"))
    pieces = [name_read]
    if number_mode == "contradict":
        pieces.append(rng.choice(others)["card_number"])
    elif number_mode == "contradict_other_kind":
        pieces.append("045/198" if "-" in true["card_number"] else "OP06-045")
    else:
        pieces.append(_number_read(true["card_number"], number_mode, rng))
    if rng.random() < 0.4:
        pieces.append(true["set_id"])
    if rng.random() < 0.3:
        pieces.append(rng.choice(("BANDAI", "©Nintendo", "ONE PIECE", "DRAGON BALL", "Basic Pokémon", "HP 120")))
    if rng.random() < 0.2:                          # a second clean number elsewhere on the card
        pieces.append(rng.choice(rows)["card_number"])
    text = " | ".join(p for p in pieces if p)
    # Today's text candidates: printings of a read number and of a long read word (any game), some with no picture.
    from app import r7c  # noqa: PLC0415 - the module under test only supplies the regexes the bench used
    everything = [r for g in lib.values() for r in g]
    text_cands = []
    for raw in pieces[1:2]:
        for r in everything:
            if raw and r7c._to_digits(r["card_number"]) == r7c._to_digits(raw):
                text_cands.append({**r, "source": "text_number"})
    words = sorted({w for w in __import__("re").findall(r"[A-Za-z]{5,}", name_read)}, key=len, reverse=True)[:3]
    for r in everything:
        if words and any(w.lower() in str(r["name"]).lower() for w in words) and len(text_cands) < 60:
            text_cands.append({**r, "source": "text_name"})
    text_sims = {r["image_url"]: (None if rng.random() < 0.1 else round(rng.uniform(0.55, 0.88), 4)) for r in text_cands}
    # Rule 4's union, as scan_bench computes it for the game: clean numbers' printings, then clean name lines' rows.
    union: list[dict[str, Any]] = []
    for clean in sorted(r7c.clean_numbers(text))[:4]:
        want = r7c.lookup_forms(clean)
        union += [r for r in rows if r["card_number"] in (want, want.zfill(7))]
    names = {}
    for r in rows:
        names.setdefault(r7c.base_name(r["name"]), [])
        if len(names[r7c.base_name(r["name"])]) < 40:
            names[r7c.base_name(r["name"])].append(r)
    for key in r7c.clean_name_lines(text, lambda k: k in names):
        union += names[key]
    union = union[:80]
    for r in union:
        if r["image_url"] not in text_sims and rng.random() > 0.05:
            text_sims[r["image_url"]] = round(rng.uniform(0.55, 0.88), 4)
    today = None
    if rng.random() < 0.2:
        today = {"number": true["card_number"], "name": true["name"]}
    return {"run": f"case{n:04d}", "game": game, "text": text, "nearest": nearest, "url_rows": url_rows,
            "text_cands": text_cands, "text_sims": text_sims, "union_rows": union, "today": today,
            "truth": {"number": true["card_number"], "name": true["name"]}}


def cases() -> list[dict[str, Any]]:
    rng = random.Random(SEED)
    lib = catalogue(rng)
    return [case(rng, lib, n) for n in range(CASES)]


def digest(all_cases: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(all_cases, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def decision_form(chosen: Any) -> Any:
    """What a decision is compared on: today, silent, or the chosen printing's identity and source."""
    if chosen is None:
        return None
    if chosen.get("today"):
        return "today"
    return {k: chosen.get(k) for k in ("number", "name", "provider_id", "image_url", "source", "vrank")}
