"""The reference library in memory, and the search (plan 21b section 7.1).

Loads a library built by index/build_index.py (signatures.f16 + cards.json + manifest.json) and
answers "which reference cards look most like this crop?" with one matrix multiply: exact cosine
top-k, no special index (42,755 x 384 at v20261201).

Near twins (reprints, the English and Japanese printings of the same art, parallels with the same
picture) score almost the same against any crop, so picking one of them would be a guess.
`twin_groups` puts every candidate whose own signature is within T_twin of a stronger candidate's
into that candidate's artwork group. decide.py then measures the gap against the best *other*
group, and an ARTWORK answer carries the whole group (every printing shown as its own row), never a
guessed printing (CLAUDE.md section 9).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

try:
    from .decide import Candidate
except ImportError:  # pragma: no cover
    from decide import Candidate  # type: ignore

DIM = 384


@dataclass
class Library:
    signatures: np.ndarray        # (n, 384) float32, unit rows
    cards: list[dict]
    version: str = ""
    split_languages: bool = False   # True (with the language rerank): a group never mixes English and Japanese

    @classmethod
    def load(cls, folder: Path) -> "Library":
        folder = Path(folder)
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        dim = int(manifest.get("signature_length", DIM))
        raw = np.fromfile(folder / "signatures.f16", dtype=np.float16)
        cards = json.loads((folder / "cards.json").read_text(encoding="utf-8"))
        if raw.size != len(cards) * dim:
            raise ValueError(f"signatures.f16 holds {raw.size} numbers; expected {len(cards)} x {dim}")
        sig = raw.reshape(len(cards), dim).astype(np.float32)
        return cls(sig, cards, manifest.get("version", folder.name))

    def __post_init__(self):
        self.index = {c["ref_key"]: i for i, c in enumerate(self.cards)}

    def search(self, queries: np.ndarray, k: int = 20) -> tuple[np.ndarray, np.ndarray]:
        """Top-k (indices, scores) per query row, best first. Queries must be unit length."""
        q = np.atleast_2d(np.asarray(queries, dtype=np.float32))
        scores = q @ self.signatures.T
        k = min(k, scores.shape[1])
        part = np.argpartition(-scores, k - 1, axis=1)[:, :k]
        rows = np.arange(q.shape[0])[:, None]
        order = np.argsort(-scores[rows, part], axis=1)
        idx = part[rows, order]
        return idx, scores[rows, idx]

    def twin_groups(self, idx: list[int] | np.ndarray, t_twin: float) -> list[int]:
        """Artwork group per candidate (index of the strongest candidate in its group).

        Greedy in score order: a candidate joins the first stronger group leader it is within
        t_twin of (signature against signature); otherwise it leads a new group. Leader-based, so
        twins never chain into one long group."""
        idx = list(int(i) for i in idx)
        if not idx:
            return []
        sig = self.signatures[idx]
        sim = sig @ sig.T
        group = [-1] * len(idx)
        leaders: list[int] = []
        lang = [self.cards[i].get("language") for i in idx]
        for j in range(len(idx)):
            for lead in leaders:
                if sim[j, lead] >= t_twin and not (self.split_languages and lang[j] != lang[lead]):
                    group[j] = lead
                    break
            else:
                leaders.append(j)
                group[j] = j
        return group

    def candidates(self, idx, scores, t_twin: float, top: int = 10) -> list[Candidate]:
        """decide.Candidate list for one query: the top results, each with its artwork group.

        Twins of a shown candidate that sit just outside `top` are kept too, so a group is never
        cut in half by the list length."""
        groups = self.twin_groups(idx, t_twin)
        shown_groups = {groups[j] for j in range(min(top, len(idx)))}
        out = []
        for j, (i, s) in enumerate(zip(idx, scores)):
            if j < top or groups[j] in shown_groups:
                card = self.cards[int(i)]
                out.append(Candidate(card["ref_key"], float(s), f"g{int(idx[groups[j]])}",
                                     card.get("number", ""), card.get("name", "")))
        return out
