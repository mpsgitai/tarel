"""Scoped-metric anchors for workspace search and context packets.

An anchor is a compact, self-contained description of one metric: which existing measure it
names, in which scope, and the aggregation guardrails. When a concept has definitions in several
scopes, every anchor lists the others under ``alternatives`` so an agent sees the conflict
instead of a silently chosen formula. A workspace without metrics yields no anchors, and callers
then leave their payloads exactly as before.
"""

from __future__ import annotations

from collections.abc import Iterable

from tarel.metrics.contracts import ScopedMetric
from tarel.metrics.guardrails import metric_guardrails
from tarel.metrics.match import metrics_mentioned
from tarel.runtime import TarelRuntime, resolve_runtime

MAX_ANCHORS = 12


def metric_anchor(metric: ScopedMetric, alternatives: tuple[str, ...] = ()) -> dict[str, object]:
    binding = metric.binding
    rule = {key: value for key, value in metric.aggregation.to_dict().items() if value is not None}
    payload: dict[str, object] = {
        "id": metric.id,
        "name": metric.name,
        "concept_key": metric.concept_key,
        "scope": metric.scope.label,
        "authority": metric.authority,
        "state": metric.state,
        "measure": f"{binding.graph}:{binding.object_label}.{','.join(binding.fields)}",
        "aggregation": rule,
        "guardrails": list(metric_guardrails(metric)),
    }
    if metric.grain:
        payload["grain"] = metric.grain
    if alternatives:
        payload["alternatives"] = list(alternatives)
    return payload


def workspace_metric_anchors_use_case(
    workspace: str,
    query: str,
    *,
    scope_objects: Iterable[tuple[str, str]],
    bound_objects: Iterable[tuple[str, str]] = (),
    validated_only: bool = False,
    runtime: TarelRuntime | None = None,
) -> tuple[dict[str, object], ...]:
    """Anchors for metrics the query names whose measure is in scope, then metrics bound to
    ``bound_objects`` (the objects a context packet selected)."""
    document = resolve_runtime(runtime).metric_store().load(workspace)
    if not document.metrics:
        return ()
    states = frozenset({"validated"}) if validated_only else frozenset({"draft", "validated"})
    in_scope = frozenset(scope_objects)
    selected = frozenset(bound_objects)

    def located(metric: ScopedMetric) -> tuple[str, str]:
        return (metric.binding.graph, metric.binding.object_id)

    mentioned = [
        item for item in metrics_mentioned(document.metrics, query, states=states)
        if located(item) in in_scope
    ]
    bound = [
        item for item in sorted(document.metrics, key=lambda metric: metric.id)
        if item.state in states and located(item) in selected and item not in mentioned
    ]
    chosen = (mentioned + bound)[:MAX_ANCHORS]
    by_concept: dict[str, list[str]] = {}
    for item in chosen:
        by_concept.setdefault(item.concept_key, []).append(item.id)
    return tuple(
        metric_anchor(
            item,
            tuple(other for other in by_concept[item.concept_key] if other != item.id),
        )
        for item in chosen
    )
