"""CTC helpers in numpy (no torch at run time): greedy decode and the log-likelihood of a given text.

Used by the number reader: the free read is the greedy decode most strips agree on; the
constrained read ("does this card show 057/217?") is the best log-likelihood over strips.
"""
from __future__ import annotations

import numpy as np


def log_softmax(x: np.ndarray, axis: int = -1) -> np.ndarray:
    m = x.max(axis=axis, keepdims=True)
    y = x - m
    return y - np.log(np.exp(y).sum(axis=axis, keepdims=True))


def greedy(logits: np.ndarray, charset: str) -> str:
    """(T, C) logits, class 0 the blank -> text."""
    best = logits.argmax(-1)
    out, prev = [], 0
    for t in best.tolist():
        if t != 0 and t != prev:
            out.append(charset[t - 1])
        prev = t
    return "".join(out)


def loglik(logp: np.ndarray, target: list[int]) -> np.ndarray:
    """Log P(target | strip) for every strip. logp: (V, T, C) log-probabilities, class 0 the blank;
    target: class indices (>= 1). Returns (V,)."""
    V, T, _ = logp.shape
    if not target:
        return logp[:, :, 0].sum(1)
    ext = [0]
    for c in target:
        ext += [c, 0]
    S = len(ext)
    ext = np.array(ext)
    neg = -1e30
    alpha = np.full((V, S), neg)
    alpha[:, 0] = logp[:, 0, 0]
    alpha[:, 1] = logp[:, 0, ext[1]]
    # s-2 skip allowed where ext[s] is a label different from ext[s-2]
    skip = np.zeros(S, bool)
    skip[2:] = (ext[2:] != 0) & (ext[2:] != ext[:-2])
    for t in range(1, T):
        a1 = np.concatenate([np.full((V, 1), neg), alpha[:, :-1]], 1)
        a2 = np.concatenate([np.full((V, 2), neg), alpha[:, :-2]], 1)
        a2 = np.where(skip[None], a2, neg)
        m = np.maximum(np.maximum(alpha, a1), a2)
        alpha = m + np.log(np.exp(alpha - m) + np.exp(a1 - m) + np.exp(a2 - m)) + logp[:, t, ext]
    last = np.stack([alpha[:, -1], alpha[:, -2]], 1)
    m = last.max(1)
    return m + np.log(np.exp(last - m[:, None]).sum(1))
