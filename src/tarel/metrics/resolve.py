"""Resolve metric scopes against a workspace and metric bindings against a graph."""

from __future__ import annotations

from dataclasses import dataclass

from tarel.errors import unknown_name_error
from tarel.graph.contracts import GraphDocument, GraphNode
from tarel.metrics.contracts import MetricFailure, MetricScope
from tarel.workspaces.contracts import WorkspaceDocument, WorkspaceSystem

_OBJECT_TYPES = frozenset({"table", "view"})


@dataclass(frozen=True, slots=True)
class ScopeExtent:
    """The graphs a scope covers and, for a zone, exactly which objects."""

    graphs: tuple[str, ...]
    objects: frozenset[tuple[str, str]] | None = None

    def allows(self, graph: str, object_id: str) -> bool:
        if graph not in self.graphs:
            return False
        return self.objects is None or (graph, object_id) in self.objects


def resolve_scope(
    workspace: WorkspaceDocument,
    *,
    system: str | None = None,
    zone: str | None = None,
) -> MetricScope:
    """``--system``/``--zone`` as a scope; a zone without a system must be unique."""
    if system is None and zone is None:
        return MetricScope("workspace")
    if zone is None:
        _require_system(workspace, system or "")
        return MetricScope("system", system=system)
    if system is not None:
        owner = _require_system(workspace, system)
        if not any(item.name == zone for item in owner.zones):
            raise unknown_name_error(
                MetricFailure,
                "metric_scope_not_found",
                f"Zone not found in system {system}: {zone}",
                param="zone",
                value=zone,
                accepted=(item.name for item in owner.zones),
                noun="zone",
            )
        return MetricScope("zone", system=system, zone=zone)
    owners = [item.name for item in workspace.systems if any(z.name == zone for z in item.zones)]
    if not owners:
        raise unknown_name_error(
            MetricFailure,
            "metric_scope_not_found",
            f"Zone not found in workspace {workspace.name}: {zone}",
            param="zone",
            value=zone,
            accepted=(z.name for item in workspace.systems for z in item.zones),
            noun="zone",
        )
    if len(owners) > 1:
        raise MetricFailure(
            "metric_zone_ambiguous",
            f"Zone {zone} exists in several systems: {', '.join(sorted(owners))}",
            hint="Pass --system to choose one.",
            retryable=True,
            details={"systems": sorted(owners), "zone": zone},
        )
    return MetricScope("zone", system=owners[0], zone=zone)


def scope_extent(workspace: WorkspaceDocument, scope: MetricScope) -> ScopeExtent | None:
    """What the scope covers today, or ``None`` when its system or zone no longer exists."""
    if scope.kind == "workspace":
        return ScopeExtent(tuple(sorted({g for item in workspace.systems for g in item.graphs})))
    system = next((item for item in workspace.systems if item.name == scope.system), None)
    if system is None:
        return None
    if scope.kind == "system":
        return ScopeExtent(tuple(sorted(system.graphs)))
    zone = next((item for item in system.zones if item.name == scope.zone), None)
    if zone is None:
        return None
    return ScopeExtent(
        tuple(sorted(system.graphs)),
        frozenset((member.graph, member.object_id) for member in zone.members),
    )


def parse_object_reference(reference: str) -> tuple[str, str]:
    """``GRAPH:NAMESPACE.OBJECT`` as ``(graph, label)``; the same form ``workspace zone`` uses."""
    graph, separator, label = reference.partition(":")
    if not separator or not graph or not label:
        raise MetricFailure(
            "invalid_metric_binding",
            f"Object reference must use GRAPH:NAMESPACE.OBJECT: {reference}",
            retryable=True,
        )
    return graph, label


def resolve_object(graph: GraphDocument, label: str) -> GraphNode:
    objects = [node for node in graph.nodes if node.type in _OBJECT_TYPES]
    return _unique(
        objects,
        label,
        code="metric_object_not_found",
        noun="object",
        where=f"graph {graph.name}",
    )


def object_fields(graph: GraphDocument, object_id: str) -> tuple[GraphNode, ...]:
    return tuple(
        node
        for node in graph.nodes
        if node.type == "field" and node.metadata.get("object_id") == object_id
    )


def resolve_field(graph: GraphDocument, object_node: GraphNode, name: str) -> str:
    """The field's exact name on the object; case-insensitive only when that is unique."""
    fields = object_fields(graph, object_node.id)
    return _unique(
        list(fields), name, code="metric_field_not_found", noun="field", where=object_node.label
    ).label


def _unique(nodes: list[GraphNode], label: str, *, code: str, noun: str, where: str) -> GraphNode:
    exact = [node for node in nodes if node.label == label]
    if len(exact) == 1:
        return exact[0]
    folded = [node for node in nodes if node.label.casefold() == label.casefold()]
    if len(folded) == 1:
        return folded[0]
    if len(exact) > 1 or len(folded) > 1:
        raise MetricFailure(
            f"metric_{noun}_ambiguous",
            f"Several {noun}s in {where} match {label!r}.",
            retryable=True,
            details={"matches": sorted(node.label for node in (exact or folded))},
        )
    raise unknown_name_error(
        MetricFailure,
        code,
        f"{noun.title()} not found in {where}: {label}",
        param=noun,
        value=label,
        accepted=(node.label for node in nodes),
        noun=noun,
    )


def _require_system(workspace: WorkspaceDocument, name: str) -> WorkspaceSystem:
    system = next((item for item in workspace.systems if item.name == name), None)
    if system is None:
        raise unknown_name_error(
            MetricFailure,
            "metric_scope_not_found",
            f"System not found in workspace {workspace.name}: {name}",
            param="system",
            value=name,
            accepted=(item.name for item in workspace.systems),
            noun="system",
        )
    return system
