"""Static checks of scoped metrics against the current workspace and graphs; no SQL runs."""

from __future__ import annotations

from collections.abc import Mapping

from tarel.graph.contracts import GraphDocument
from tarel.graph.revision import object_schema_revision
from tarel.metrics.contracts import ScopedMetric, ScopedMetricDocument
from tarel.metrics.reports import MetricCheckReport, MetricDiagnostic
from tarel.metrics.resolve import object_fields, scope_extent
from tarel.workspaces.contracts import WorkspaceDocument


def check_metrics(
    document: ScopedMetricDocument,
    workspace: WorkspaceDocument,
    graphs: Mapping[str, GraphDocument],
) -> MetricCheckReport:
    """Report drift and gaps; ``graphs`` holds every bound graph that still exists."""
    diagnostics: list[MetricDiagnostic] = []
    for metric in document.metrics:
        if metric.state == "rejected":
            continue
        diagnostics.extend(_check_one(metric, workspace, graphs))
    return MetricCheckReport(
        workspace=document.workspace,
        metrics=len(document.metrics),
        drafts=sum(1 for item in document.metrics if item.state == "draft"),
        diagnostics=tuple(diagnostics),
    )


def _check_one(
    metric: ScopedMetric,
    workspace: WorkspaceDocument,
    graphs: Mapping[str, GraphDocument],
) -> list[MetricDiagnostic]:
    found: list[MetricDiagnostic] = []

    def report(code: str, severity: str, message: str) -> None:
        found.append(MetricDiagnostic(code, severity, metric.id, message))

    binding = metric.binding
    extent = scope_extent(workspace, metric.scope)
    if extent is None:
        report("metric_scope_missing", "error", f"{metric.scope.label} no longer exists.")
    elif not extent.allows(binding.graph, binding.object_id):
        report(
            "metric_object_outside_scope",
            "error",
            f"{binding.object_label} in {binding.graph} is no longer part of {metric.scope.label}.",
        )
    graph = graphs.get(binding.graph)
    if graph is None:
        report("metric_graph_missing", "error", f"Graph {binding.graph} does not exist.")
        return found
    node = graph.node_by_id().get(binding.object_id)
    if node is None or node.type not in ("table", "view"):
        report(
            "metric_object_missing",
            "error",
            f"{binding.object_label} no longer exists in graph {binding.graph}.",
        )
        return found
    fields = object_fields(graph, binding.object_id)
    names = {item.label for item in fields}
    missing = [item for item in binding.referenced_fields if item not in names]
    if missing:
        report(
            "metric_field_missing",
            "error",
            f"{binding.object_label} no longer has field(s): {', '.join(missing)}.",
        )
    current = object_schema_revision(fields)
    if (
        not missing
        and binding.object_schema_hash is not None
        and current is not None
        and current != binding.object_schema_hash
    ):
        report(
            "metric_object_schema_changed",
            "warning",
            f"The field schema of {binding.object_label} changed since the metric was pinned; "
            "confirm the description still holds and pin it again.",
        )
    rule = metric.aggregation
    if rule.default_aggregation == "RATIO" and len(binding.fields) < 2 and not rule.ratio_hint:
        report(
            "ratio_without_hint",
            "warning",
            "A ratio bound to one field needs a ratio_hint that names its components.",
        )
    return found
