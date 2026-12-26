"""Common Owner JEV feature encoding and scoring. Requires only NumPy."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import re

import numpy as np

DIM = 1 << 17
VERSION = 3
NONE = 0


@dataclass(frozen=True)
class Card:
    shown: str
    known: str
    options: tuple[tuple[str, str, str], ...]
    target: int  # 0 is none, visible buttons start at 1
    project: str
    context: str
    history: tuple[float, ...] = ()

    @property
    def slate(self):
        return tuple(sorted(re.sub(r"\s+", "", label) for label, _, _ in self.options))


def buttons(raw):
    if not isinstance(raw, list) or not raw or not all(isinstance(o, dict) for o in raw):
        return ()
    items = tuple((str(o.get("label") or "").strip()[:80],
                   str(o.get("description") or "").strip()[:240], o.get("action"))
                  for o in raw)
    if (any(not name or action not in ("execute", "record_only") for name, _, action in items)
            or len({name for name, _, _ in items}) != len(items)):
        return ()
    return items


def grams(text):
    text = re.sub(r"\s+", "", text.casefold())
    words = {text[i:i + k] for k in (2, 3) for i in range(len(text) - k + 1)}
    scale = 1 / math.sqrt(max(1, len(words)))
    return {word: scale for word in words}


def executable_options(card):
    """Keep original 1-based positions for scoring and callbacks."""
    return [(i, option) for i, option in enumerate(card.options, 1) if option[2] == "execute"]


def features(card, position, *, preference=False):
    n = len(card.options)
    actions = "".join("E" if a == "execute" else "R" for _, _, a in card.options)
    if position == NONE:
        data = {"none": 1, "set:" + actions: 1, "size:" + str(n): 1}
        data.update({f"prior:{i}": v for i, v in enumerate(card.history)})
        texts = (("summary", card.context[:500]), ("slate", " ".join(x[0] for x in card.options)))
    else:
        name, desc, action = card.options[position - 1]
        if preference:
            # A presentation hint and the default slot are not the user's choice.
            name = re.sub(r"\s*[（(]推荐[)）]\s*$", "", name)
            data = {"length": len(name) / 40}
        else:  # v2 scoring only
            data = {"pos:" + str(position): 1, action: 1,
                    f"{action}:{position == 1}": 1, "length": len(name) / 40}
        texts = (("option", name), ("desc", desc))
    for field, text in texts:
        data.update({field + ":" + key: value for key, value in grams(text).items()})
    return data


def design(cards, stage, dimension):
    group, rows, indices, values = [], [], [], []
    for i, card in enumerate(cards):
        positions = (0, -1) if stage == "respond" else range(1, len(card.options) + 1)
        for pos in positions:
            # The response classifier uses the option set as context and
            # a zero reference logit. Only the ranker sees individual positions.
            data = {} if pos == -1 else features(card, pos, preference=stage == "preference")
            for name, value in data.items():
                h = int.from_bytes(hashlib.blake2s(name.encode(), digest_size=4).digest(), "little")
                rows.append(len(group))
                indices.append(h % dimension)
                values.append(value if h < 2**31 else -value)
            group.append(i)
    lengths = np.bincount(group)
    offsets = np.cumsum(lengths) - lengths
    return (np.array(rows), np.array(indices), np.array(values), np.array(group), offsets)


def logits(x, weights):
    rows, idx, value, group, _ = x
    return np.bincount(rows, weights=weights[idx] * value, minlength=len(group))


def softmax(scores, x):
    group, offsets = x[-2:]
    exp = np.exp(scores - np.maximum.reduceat(scores, offsets)[group])
    return exp / np.add.reduceat(exp, offsets)[group]


def stage_probs(cards, weights, temp, bias, stage):
    x = design(cards, stage, len(weights))
    scores = logits(x, weights) / temp
    scores[x[-1]] += bias
    return np.split(softmax(scores, x), x[-1][1:])


def preference_probabilities(cards, model):
    return stage_probs(cards, model["rank"], float(model["rank_temp"]), 0., "preference")


def unique_winner(probs):
    """Return the zero-based preference winner before any display rounding."""
    winners = np.flatnonzero(np.isclose(probs, probs.max()))
    return int(winners[0]) if len(winners) == 1 else None
