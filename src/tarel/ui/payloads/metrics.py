"""Scoped metrics for the browser: one read payload and the two edit requests.

Metrics belong to a workspace, so a single-graph session reports ``enabled: false`` and the
browser shows nothing. The payload is read from the metric store and the bound graphs only; it
never asks the object projection for more than the browser already loaded.
"""

from __future__ import annotations

from typing import Any

from tarel.graph.application import load_graph_use_case
from tarel.metric_semantics import ADDITIVITY, AGGREGATIONS
from tarel.metrics.application import (
    describe_metrics,
    list_metrics_use_case,
    pin_metric_use_case,
    unpin_metric_use_case,
)
from tarel.metrics.contracts import AUTHORITIES
from tarel.metrics.resolve import resolve_scope
from tarel.metrics.retrieval import scope_filter
from tarel.runtime import TarelRuntime
from tarel.ui._parse import optional_string, require_string, string_list
from tarel.ui.contracts import UIFailure
from tarel.workspaces.application import load_workspace_use_case
from tarel.workspaces.scope import ResolvedScope

_PIN_FIELDS = frozenset({
    "revision", "name", "graph", "object_id", "fields", "system", "zone",
    "default_aggregation", "additivity", "time_aggregation", "time_field", "currency_field",
    "weight_field", "unit", "ratio_hint", "sign_convention", "authority", "grain",
    "description", "caveats",
})


def browser_metrics(
    scope: ResolvedScope | None, *, editable: bool, runtime: TarelRuntime | None
) -> dict[str, object]:
    """The metrics the session's scope admits, with guardrails. The browser matches objects by
    ``binding.graph`` and ``binding.object_id`` because node IDs differ between view modes."""
    if scope is None:
        return {"enabled": False, "editable": False, "metrics": []}
    workspace = scope.workspace
    listing = list_metrics_use_case(workspace, runtime=runtime)
    admits = scope_filter(scope, runtime=runtime)
    visible = tuple(
        item for item in listing.metrics
        if admits(item.scope, (item.binding.graph, item.binding.object_id))
    )
    metrics = []
    for match in describe_metrics(visible, runtime=runtime):
        metric = match.metric
        metrics.append({
            **metric.to_dict(),
            "scope_label": metric.scope.label,
            "guardrails": list(match.guardrails),
            "effective_grain": match.effective_grain,
            "grain_source": match.grain_source,
        })
    return {
        "enabled": True,
        "editable": editable,
        "workspace": workspace,
        "revision": listing.revision,
        "metrics": metrics,
        "vocabulary": {
            "aggregations": list(AGGREGATIONS),
            "additivity": list(ADDITIVITY),
            "authorities": list(AUTHORITIES),
        },
    }


def pin_browser_metric(
    scope: ResolvedScope, payload: dict[str, Any], *, runtime: TarelRuntime | None
) -> dict[str, object]:
    """A human pin from the quick-pin drawer; it starts as a draft like ``metric pin``. The
    object and the declared system or zone must lie in the session's scope."""
    workspace = scope.workspace
    unknown = set(payload) - _PIN_FIELDS
    if unknown:
        names = ", ".join(sorted(unknown))
        raise UIFailure("invalid_request", f"Unsupported metric fields: {names}")
    graph = require_string(payload, "graph")
    object_id = require_string(payload, "object_id")
    node = load_graph_use_case(graph, runtime=runtime).node_by_id().get(object_id)
    if node is None:
        raise UIFailure("object_not_found", f"Object not found in {graph}: {object_id}", status=404)
    system, zone = optional_string(payload.get("system")), optional_string(payload.get("zone"))
    declared = resolve_scope(
        load_workspace_use_case(workspace, runtime=runtime), system=system, zone=zone
    )
    if not scope_filter(scope, runtime=runtime)(declared, (graph, object_id)):
        raise _outside_session()
    change = pin_metric_use_case(
        workspace,
        name=require_string(payload, "name"),
        object_ref=f"{graph}:{node.label}",
        fields=string_list(payload, "fields"),
        default_aggregation=require_string(payload, "default_aggregation"),
        additivity=require_string(payload, "additivity"),
        system=system,
        zone=zone,
        time_aggregation=optional_string(payload.get("time_aggregation")),
        time_field=optional_string(payload.get("time_field")),
        currency_field=optional_string(payload.get("currency_field")),
        weight_field=optional_string(payload.get("weight_field")),
        unit=optional_string(payload.get("unit")),
        ratio_hint=optional_string(payload.get("ratio_hint")),
        sign_convention=optional_string(payload.get("sign_convention")),
        authority=optional_string(payload.get("authority")) or "operational",
        grain=optional_string(payload.get("grain")),
        description=optional_string(payload.get("description")) or "",
        caveats=string_list(payload, "caveats"),
        expected_revision=require_string(payload, "revision"),
        runtime=runtime,
    )
    return change.to_dict()


def unpin_browser_metric(
    scope: ResolvedScope, payload: dict[str, Any], *, runtime: TarelRuntime | None
) -> dict[str, object]:
    if set(payload) - {"id", "revision"}:
        raise UIFailure("invalid_request", "An unpin request carries only id and revision.")
    metric_id = require_string(payload, "id")
    metric = next(
        (
            item for item in list_metrics_use_case(scope.workspace, runtime=runtime).metrics
            if item.id == metric_id
        ),
        None,
    )
    admits = scope_filter(scope, runtime=runtime)
    if metric is not None and not admits(
        metric.scope, (metric.binding.graph, metric.binding.object_id)
    ):
        raise _outside_session()
    change = unpin_metric_use_case(
        scope.workspace,
        metric_id,
        expected_revision=require_string(payload, "revision"),
        runtime=runtime,
    )
    return change.to_dict()


def _outside_session() -> UIFailure:
    return UIFailure(
        "metric_outside_scope",
        "This metric or object lies outside the scope this browser session was started with.",
        status=403,
    )
