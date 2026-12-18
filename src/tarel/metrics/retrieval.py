"""Scoped-metric anchors for workspace search and context packets.

An anchor is a compact, self-contained description of one metric: which existing measure it
names, in which scope, and the aggregation guardrails. When a concept has definitions in several
scopes, every anchor lists the others under ``alternatives`` so an agent sees the conflict
instead of a silently chosen formula. A workspace without metrics yields no anchors, and callers
then leave their payloads exactly as before.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from tarel.metrics.contracts import MetricScope, ScopedMetric
from tarel.metrics.guardrails import metric_guardrails
from tarel.metrics.match import metrics_mentioned
from tarel.runtime import TarelRuntime, resolve_runtime
from tarel.workspaces.scope import ResolvedScope, selected_zone_keys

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
    scope: ResolvedScope,
    query: str,
    *,
    bound_objects: Iterable[tuple[str, str]] = (),
    validated_only: bool = False,
    runtime: TarelRuntime | None = None,
) -> tuple[dict[str, object], ...]:
    """Anchors for metrics the query names whose measure is in ``scope``, then metrics bound to
    ``bound_objects`` (the objects a context packet selected).

    A metric must also fit the requested systems and zones: sharing a physical table does not
    make a zone's business definition valid in another zone the request did not select."""
    active = resolve_runtime(runtime)
    document = active.metric_store().load(scope.workspace)
    if not document.metrics:
        return ()
    states = frozenset({"validated"}) if validated_only else frozenset({"draft", "validated"})
    admits = scope_filter(scope, runtime=active)
    selected = frozenset(bound_objects)

    def located(metric: ScopedMetric) -> tuple[str, str]:
        return (metric.binding.graph, metric.binding.object_id)

    eligible = [
        item for item in sorted(document.metrics, key=lambda metric: metric.id)
        if item.state in states and admits(item.scope, located(item))
    ]
    mentioned = [
        item for item in metrics_mentioned(document.metrics, query, states=states)
        if item in eligible
    ]
    bound = [
        item for item in eligible if located(item) in selected and item not in mentioned
    ]
    chosen = (mentioned + bound)[:MAX_ANCHORS]
    # Alternatives come from every eligible definition, so an alias that matches only one
    # definition of a concept still reveals the competing ones.
    by_concept: dict[str, list[str]] = {}
    for item in eligible:
        by_concept.setdefault(item.concept_key, []).append(item.id)
    return tuple(
        metric_anchor(
            item,
            tuple(other for other in by_concept[item.concept_key] if other != item.id),
        )
        for item in chosen
    )


def scope_filter(
    scope: ResolvedScope, *, runtime: TarelRuntime | None = None
) -> Callable[[MetricScope, tuple[str, str]], bool]:
    """Whether a metric with this declared scope, bound to ``(graph, object_id)``, belongs to a
    request for ``scope``: the object must be in scope, and a system or zone definition must be
    one the request selected. Sharing a physical table does not carry a zone's definition into
    another zone."""
    objects = frozenset((item.graph, item.object_id) for item in scope.objects)
    systems = frozenset(scope.selection.systems)
    zones = (
        selected_zone_keys(
            resolve_runtime(runtime).workspace_store().load(scope.workspace), scope.selection
        )
        if scope.selection.zones
        else frozenset()
    )

    def admits(declared: MetricScope, located: tuple[str, str]) -> bool:
        if located not in objects:
            return False
        if declared.kind == "workspace":
            return True
        if systems and declared.system not in systems:
            return False
        return declared.kind == "system" or not zones or (declared.system, declared.zone) in zones

    return admits
