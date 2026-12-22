"""Closest-name suggestions ("did you mean") for unknown tool and server names.

difflib alone ranks by spelling: asked for ``list_jobs`` it offered ``submit_job``/``get_job``/
``wait_for_job`` but not ``list_queue``. Here a candidate's score combines word overlap (names
split on ``_``/``-``/camelCase, light stemming, a small table of synonyms common in tool names:
list/get/show/status, job/task/queue, stop/cancel/kill, start/run/launch, ...) with the difflib
ratio of the whole names.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable

from .catalog import _stem, _words

MAX_SUGGESTIONS = 3
MIN_SCORE = 0.35
_OVERLAP_WEIGHT = 0.6
_SYNONYM_MATCH = 0.7
_PREFIX_MATCH = 0.6
_TYPO_PENALTY = 0.15
_RELATIVE_CUTOFF = 0.6
_STOPWORDS = frozenset({"a", "an", "and", "by", "for", "from", "in", "of", "on", "or", "the", "to", "with"})

# Interchangeable words in tool names (each line is one group; stems are compared).
_NAME_SYNONYMS = (
    "list get show status describe info fetch read view inspect query",
    "job task queue work run",
    "stop cancel kill abort terminate halt end",
    "start run launch begin spawn submit exec execute",
    "create add new make",
    "delete remove rm del drop destroy purge",
    "update edit modify set change patch",
    "search find lookup locate",
    "wait poll watch block",
    "capacity resource usage",
    "server service host node",
    "file document doc",
    "message msg",
    "image picture img photo",
    "model weights checkpoint",
    "log logs history",
)


def _build() -> dict[str, frozenset[str]]:
    table: dict[str, set[str]] = {}
    for group in _NAME_SYNONYMS:
        stems = {_stem(w) for w in group.split()}
        for stem in stems:
            table.setdefault(stem, set()).update(stems - {stem})
    return {k: frozenset(v) for k, v in table.items()}


_SYNONYMS = _build()


def name_tokens(name: str) -> list[str]:
    """Stemmed words of a tool/server name (``listJobs``, ``list_jobs``, ``list-jobs`` -> list, job)."""
    return [_stem(w) for w in _words(name) if w not in _STOPWORDS]


def _match(word: str, others: list[str]) -> float:
    best = 0.0
    for other in others:
        if word == other:
            return 1.0
        if other in _SYNONYMS.get(word, ()):
            best = max(best, _SYNONYM_MATCH)
        elif min(len(word), len(other)) >= 3 and (word.startswith(other) or other.startswith(word)):
            best = max(best, _PREFIX_MATCH)
    return best


def similarity(a: str, b: str) -> float:
    """0..1: word overlap (with synonyms) combined with the difflib ratio of the lower-cased names
    (or the ratio alone, slightly discounted, when that is higher: misspellings)."""
    ta, tb = name_tokens(a), name_tokens(b)
    overlap = 0.0
    if ta and tb:
        overlap = (sum(_match(w, tb) for w in ta) + sum(_match(w, ta) for w in tb)) / (len(ta) + len(tb))
    ratio = difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()
    # A plain misspelling (``eco`` -> ``echo``) shares no word but is still a close match.
    return max(_OVERLAP_WEIGHT * overlap + (1 - _OVERLAP_WEIGHT) * ratio, ratio - _TYPO_PENALTY)


def suggest(name: str, options: Iterable[str], n: int = MAX_SUGGESTIONS, cutoff: float = MIN_SCORE) -> list[str]:
    """Up to ``n`` options closest to ``name``, best first (ties keep the options' order)."""
    scored = [(similarity(name, option), index, option) for index, option in enumerate(dict.fromkeys(options))]
    scored = [item for item in scored if item[0] >= cutoff and item[2] != name]
    if scored:  # far weaker candidates than the best one are noise
        floor = max(item[0] for item in scored) * _RELATIVE_CUTOFF
        scored = [item for item in scored if item[0] >= floor]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [option for _score, _index, option in scored[:n]]


def did_you_mean(name: str, options: Iterable[str]) -> str:
    """`` Did you mean a or b?`` (empty when nothing is close)."""
    close = suggest(name, options)
    return f" Did you mean {' or '.join(close)}?" if close else ""
