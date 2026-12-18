"""Plain-English aggregation guardrails derived from a scoped metric.

One function produces the sentences that ``metric show``, the context compiler and the browser
display, so a reader and an agent see the same rule.
"""

from __future__ import annotations

from tarel.metrics.contracts import ScopedMetric


def metric_guardrails(metric: ScopedMetric) -> tuple[str, ...]:
    rule, binding = metric.aggregation, metric.binding
    measure = ", ".join(binding.fields)
    lines: list[str] = []
    if rule.additivity == "semi_additive":
        lines.append(
            f"Semi-additive over {binding.time_field}: use {rule.time_aggregation} across time "
            f"and {rule.default_aggregation} only across other dimensions; "
            f"never {rule.default_aggregation} {measure} over several {binding.time_field} values."
        )
    elif rule.additivity == "non_additive":
        recompute = f": {rule.ratio_hint}" if rule.ratio_hint else ""
        lines.append(
            f"Non-additive: do not SUM or AVG stored {measure} values; "
            f"recompute from components{recompute}."
        )
    elif rule.ratio_hint:
        lines.append(f"Calculation hint: {rule.ratio_hint}.")
    if rule.default_aggregation == "WEIGHTED_AVG":
        lines.append(f"Weighted average: weight {measure} by {binding.weight_field}.")
    elif rule.time_aggregation == "WEIGHTED_AVG":
        lines.append(
            f"Weighted average over time: weight {measure} by {binding.weight_field}."
        )
    if binding.currency_field:
        lines.append(
            f"Group or filter by {binding.currency_field} before aggregating {measure}; "
            "never add amounts in different currencies."
        )
    if rule.sign_convention:
        lines.append(f"Sign convention: {rule.sign_convention}.")
    lines.extend(f"Caveat: {item}" for item in metric.caveats)
    lines.extend(f"Fan-out risk: {item}" for item in metric.fanout_warnings)
    if metric.authority == "deprecated":
        lines.append("Deprecated: prefer the canonical metric for this concept.")
    elif metric.authority == "raw_input":
        lines.append("Raw input: needs further source logic before it is a reporting figure.")
    if metric.state == "draft":
        lines.append("Draft: not reviewed by a human yet.")
    return tuple(lines)
