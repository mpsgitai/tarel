"""Find scoped metrics by term without choosing between competing definitions."""

from __future__ import annotations

import re
from collections.abc import Iterable

from tarel.metrics.contracts import MetricScope, ScopedMetric

_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def slugify(value: str, separator: str = "_") -> str:
    """Lowercase words joined by ``separator``: ``"Net Revenue (EUR)"`` -> ``net_revenue_eur``."""
    return separator.join(_WORD.findall(value.casefold()))


def in_scope(metric: ScopedMetric, scope: MetricScope | None) -> bool:
    return scope is None or scope.contains(metric.scope)


def match_term(
    metrics: Iterable[ScopedMetric],
    term: str,
    *,
    scope: MetricScope | None = None,
    include_rejected: bool = False,
) -> tuple[ScopedMetric, ...]:
    """Every metric whose ID, concept key, name or synonym is ``term``; never just the best one."""
    folded = term.strip().casefold()
    key = slugify(term)
    matches = []
    for metric in metrics:
        if not include_rejected and metric.state == "rejected":
            continue
        if not in_scope(metric, scope):
            continue
        names = (metric.name, *metric.synonyms)
        if metric.id == folded or (
            key and (metric.concept_key == key or any(slugify(item) == key for item in names))
        ):
            matches.append(metric)
    return tuple(sorted(matches, key=_order))


def metrics_mentioned(
    metrics: Iterable[ScopedMetric],
    query: str,
    *,
    scope: MetricScope | None = None,
    states: frozenset[str] = frozenset({"draft", "validated"}),
) -> tuple[ScopedMetric, ...]:
    """Metrics whose name, concept or synonym occurs as whole words in a free-text query."""
    words = _WORD.findall(query.casefold())
    if not words:
        return ()
    matches = []
    for metric in metrics:
        if metric.state not in states or not in_scope(metric, scope):
            continue
        phrases = (metric.name, metric.concept_key, *metric.synonyms)
        if any(_contains(words, _WORD.findall(item.casefold())) for item in phrases):
            matches.append(metric)
    return tuple(sorted(matches, key=_order))


def distinct_scopes(metrics: Iterable[ScopedMetric]) -> int:
    return len({metric.scope.key for metric in metrics})


def _contains(words: list[str], phrase: list[str]) -> bool:
    size = len(phrase)
    return bool(size) and any(words[index:index + size] == phrase for index in range(len(words)))


def _order(metric: ScopedMetric) -> tuple[str, int, tuple[str, str, str], str]:
    authority = ("canonical", "operational", "alternative", "raw_input", "deprecated")
    return (metric.concept_key, authority.index(metric.authority), metric.scope.key, metric.id)
