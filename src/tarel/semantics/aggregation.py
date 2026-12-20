"""Map declared aggregation tokens of external semantic layers onto TAREL's shared vocabulary.

Every reader keeps the token verbatim as ``source_aggregation``. When the token names one of the
shared aggregations, the metric also carries an :class:`AggregationRule`; its additivity follows
from the aggregation by the fixed table below and is never inferred from data. Tokens outside the
vocabulary (median, stddev, percentiles, running totals) keep no rule rather than a guessed one.
"""

from __future__ import annotations

from tarel.metric_semantics import AggregationRule

_TOKENS = {
    "average": "AVG",
    "avg": "AVG",
    "count": "COUNT",
    "count_distinct": "COUNT_DISTINCT",
    "count_non_null": "COUNT",
    "countdistinct": "COUNT_DISTINCT",
    "distinct_count": "COUNT_DISTINCT",
    "distinctcount": "COUNT_DISTINCT",
    "first_non_empty": "FIRST_NON_EMPTY",
    "firstnonempty": "FIRST_NON_EMPTY",
    "last_non_empty": "LAST_NON_EMPTY",
    "lastnonempty": "LAST_NON_EMPTY",
    "max": "MAX",
    "maximum": "MAX",
    "mean": "AVG",
    "min": "MIN",
    "minimum": "MIN",
    "none": "NONE",
    "ratio": "RATIO",
    "sum": "SUM",
    "weighted_avg": "WEIGHTED_AVG",
    "weighted_average": "WEIGHTED_AVG",
}
_ADDITIVE = frozenset({"SUM", "COUNT"})
_TIME_ONLY = frozenset({"FIRST_NON_EMPTY", "LAST_NON_EMPTY"})


def normalize_aggregation_token(token: str) -> str:
    return "_".join(token.strip().casefold().replace("-", " ").split())


def aggregation_rule(
    token: str | None,
    *,
    time_aggregation: str | None = None,
) -> AggregationRule | None:
    """The shared rule for a declared token, or ``None`` when the token is outside the vocabulary.

    ``time_aggregation`` describes a declared semi-additive behaviour (for example MetricFlow's
    ``non_additive_dimension``); first/last-non-empty tokens are semi-additive on their own."""
    if token is None:
        return None
    aggregation = _TOKENS.get(normalize_aggregation_token(token))
    if aggregation is None:
        return None
    if aggregation in _TIME_ONLY:
        return AggregationRule("SUM", "semi_additive", time_aggregation=aggregation)
    if time_aggregation is not None and aggregation in _ADDITIVE:
        return AggregationRule(aggregation, "semi_additive", time_aggregation=time_aggregation)
    return AggregationRule(
        aggregation,
        "additive" if aggregation in _ADDITIVE else "non_additive",
    )
