"""The number-and-language rerank stage: reorder the picture model's top candidates using what was read
off the card (plan 21, after library search, before decide.py).

    new score = picture score
                - lang_penalty   when the reader is sure of the language (>= lang_conf) and the
                                 candidate is printed in another language
                + num_bonus      when the free number read (>= num_votes strips agree) is the
                                 candidate's printed number
                + fit_bonus      when the constrained read says the card shows the candidate's
                                 number (log-likelihood >= fit_min)

Optionally (inject_votes), cards whose number is the free read are pulled in from the whole library
even if the picture model ranked them outside its top 20; they enter with their own picture score
(cosine of the look's signature against theirs), so a number alone never names a card.

Every weight is chosen on the tuning split (measure.py). The rule only reorders: it never proves a
printing (decide.py still answers ARTWORK unless the device's text reader proves one), and a
language read never moves an English candidate into a Japanese answer (CLAUDE.md section 9): with
split_languages the artwork groups never mix languages.

numpy + standard library; the readers are behind readers.py.
"""
from __future__ import annotations

import sys
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine.textmatch import normalise_number  # noqa: E402
from rerank.readers import LanguageGuess, NumberRead  # noqa: E402


@dataclass(frozen=True)
class Params:
    lang_conf: float = 1.01        # > 1 = language never used
    lang_penalty: float = 0.0
    num_votes: int = 10 ** 9       # huge = free read never used
    num_bonus: float = 0.0
    fit_min: float = 0.0
    fit_bonus: float = 0.0
    inject_votes: int = 10 ** 9    # huge = never pull cards in by number
    # the games whose candidates the readers may move: today's readers were trained on Pokémon cards only
    # (on One Piece the language classifier was wrong 11 times in 20 sure reads on the tuning split)
    games: tuple = ("POKEMON_TCG",)

    def to_json(self) -> dict:
        return asdict(self)


OFF = Params()


@lru_cache(maxsize=200_000)
def number_key(number: str | None) -> str | None:
    if not number:
        return None
    k = normalise_number(number)
    return k or None


def rerank(idx, scores, cards: list[dict], lang: LanguageGuess | None, num: NumberRead | None, p: Params,
           number_index: dict | None = None, signature: np.ndarray | None = None,
           library_signatures: np.ndarray | None = None, keep: int | None = None):
    """(idx, scores) reordered, best first, same length as given (or `keep`).

    cards: the library's cards.json rows; number_index: {number_key: [row, ...]} (for injecting);
    signature / library_signatures: the look's unit signature and the library's (for injecting)."""
    idx = [int(i) for i in idx]
    base = [float(s) for s in scores]
    keep = keep or len(idx)
    want_lang = None
    if lang is not None and lang.language and lang.confidence >= p.lang_conf:
        want_lang = lang.library_language()
    read_key = number_key(num.text) if (num is not None and num.text and num.votes >= p.num_votes) else None

    if (num is not None and num.text and num.votes >= p.inject_votes and number_index is not None
            and signature is not None and library_signatures is not None):
        k = number_key(num.text)
        extra = [r for r in number_index.get(k, []) if r not in set(idx) and cards[r].get("system_code") in p.games]
        if extra:
            sims = library_signatures[extra] @ np.asarray(signature, np.float32)
            idx += extra
            base += [float(s) for s in sims]

    out = []
    for i, s in zip(idx, base):
        c = cards[i]
        new = s
        if c.get("system_code") not in p.games:
            out.append((new, i))
            continue
        if want_lang is not None and c.get("language") != want_lang:
            new -= p.lang_penalty
        if read_key is not None and number_key(c.get("number")) == read_key:
            new += p.num_bonus
        if p.fit_bonus and num is not None and num.fits:
            ll = num.fits.get(c.get("number"))
            if ll is not None and ll >= p.fit_min:
                new += p.fit_bonus
        out.append((new, i))
    out.sort(key=lambda t: -t[0])
    out = out[:keep]
    return np.array([i for _, i in out], np.int64), np.array([s for s, _ in out], np.float32)


def build_number_index(cards: list[dict]) -> dict:
    index: dict = {}
    for r, c in enumerate(cards):
        k = number_key(c.get("number"))
        if k:
            index.setdefault(k, []).append(r)
    return index
