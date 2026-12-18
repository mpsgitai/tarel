"""Measure fields that could become scoped metrics; read-only and never persisted."""

from __future__ import annotations

from collections.abc import Mapping

from tarel.graph.contracts import GraphDocument, GraphNode
from tarel.metrics.contracts import ScopedMetricDocument
from tarel.metrics.reports import MetricCandidate
from tarel.metrics.resolve import ScopeExtent


def measure_candidates(
    document: ScopedMetricDocument,
    extent: ScopeExtent,
    graphs: Mapping[str, GraphDocument],
    *,
    limit: int,
) -> tuple[tuple[MetricCandidate, ...], int]:
    """Annotated measures in scope that no metric binds, largest tables first."""
    bound = {
        (item.binding.graph, item.binding.object_id, name)
        for item in document.metrics
        for name in item.binding.fields
    }
    ranked: list[tuple[int, str, str, MetricCandidate]] = []
    for graph_name in extent.graphs:
        graph = graphs.get(graph_name)
        if graph is None:
            continue
        objects = graph.node_by_id()
        for node in graph.nodes:
            candidate = _candidate(graph_name, node, objects, extent, bound)
            if candidate is None:
                continue
            rows = objects[candidate.object_id].metadata.get("row_count")
            size = rows if isinstance(rows, int) and not isinstance(rows, bool) else -1
            ranked.append((-size, candidate.object_label, candidate.field, candidate))
    ranked.sort(key=lambda item: (item[0], item[3].graph, item[1], item[2]))
    shown = tuple(item[3] for item in ranked[:limit])
    return shown, len(ranked) - len(shown)


def _candidate(
    graph_name: str,
    node: GraphNode,
    objects: Mapping[str, GraphNode],
    extent: ScopeExtent,
    bound: set[tuple[str, str, str]],
) -> MetricCandidate | None:
    annotation = node.annotation
    if node.type != "field" or annotation is None:
        return None
    if annotation.role != "measure" or annotation.state == "rejected":
        return None
    object_id = node.metadata.get("object_id")
    if not isinstance(object_id, str) or object_id not in objects:
        return None
    if not extent.allows(graph_name, object_id) or (graph_name, object_id, node.label) in bound:
        return None
    return MetricCandidate(
        graph=graph_name,
        object_id=object_id,
        object_label=objects[object_id].label,
        field=node.label,
        annotation_state=annotation.state,
        description=annotation.description,
    )
