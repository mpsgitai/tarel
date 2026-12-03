"""Pure workspace transformations and graph-reference validation."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Protocol, TypeVar

from tarel.graph.contracts import GraphDocument, GraphNode
from tarel.relationships.core import RelationshipFailure, resolve_field
from tarel.workspaces.contracts import (
    Area,
    SchemaReference,
    WorkspaceDocument,
    WorkspaceFailure,
    WorkspaceRelationship,
    WorkspaceRelationshipEndpoint,
    WorkspaceSystem,
    Zone,
    ZoneMember,
    validate_workspace,
)


class _Named(Protocol):
    @property
    def name(self) -> str: ...


_NamedType = TypeVar("_NamedType", bound=_Named)


@dataclass(frozen=True, slots=True)
class ResolvedZoneObject:
    graph: str
    area: str
    namespace: str
    name: str
    label: str
    type: str
    object_id: str

    def to_dict(self) -> dict[str, str]:
        return {
            "area": self.area,
            "graph": self.graph,
            "label": self.label,
            "name": self.name,
            "namespace": self.namespace,
            "object_id": self.object_id,
            "type": self.type,
        }


@dataclass(frozen=True, slots=True)
class DanglingReference:
    """A central reference whose target a published graph no longer contains."""

    kind: str
    workspace: str
    owner: str
    graph: str
    object_id: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {
            "detail": self.detail,
            "graph": self.graph,
            "kind": self.kind,
            "object_id": self.object_id,
            "owner": self.owner,
            "workspace": self.workspace,
        }


@dataclass(frozen=True, slots=True)
class ResolvedZone:
    workspace: str
    system: str
    zone: str
    description: str | None
    objects: tuple[ResolvedZoneObject, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "description": self.description,
            "objects": [item.to_dict() for item in self.objects],
            "system": self.system,
            "workspace": self.workspace,
            "zone": self.zone,
        }


def create_workspace(name: str, *, description: str | None = None) -> WorkspaceDocument:
    workspace = WorkspaceDocument(name=name, description=description)
    validate_workspace(workspace)
    return workspace


def define_system(
    workspace: WorkspaceDocument,
    name: str,
    *,
    graph_names: tuple[str, ...],
    graphs: Mapping[str, GraphDocument],
    description: str | None = None,
) -> WorkspaceDocument:
    existing = _optional_system(workspace, name)
    system = WorkspaceSystem(
        name=name,
        graphs=tuple(sorted(graph_names)),
        areas=existing.areas if existing else (),
        zones=existing.zones if existing else (),
        description=description,
    )
    updated = _replace_system(workspace, system)
    validate_workspace(updated)
    validate_system_references(system, graphs)
    return updated


def define_area(
    workspace: WorkspaceDocument,
    system_name: str,
    name: str,
    *,
    schemas: tuple[SchemaReference, ...],
    graphs: Mapping[str, GraphDocument],
    description: str | None = None,
) -> WorkspaceDocument:
    system = require_system(workspace, system_name)
    area = Area(
        name=name,
        schemas=tuple(sorted(schemas, key=lambda item: (item.graph, item.namespace))),
        description=description,
    )
    updated_system = replace(
        system,
        areas=_replace_named(system.areas, area),
    )
    updated = _replace_system(workspace, updated_system)
    validate_workspace(updated)
    validate_system_references(updated_system, graphs)
    return updated


def define_zone(
    workspace: WorkspaceDocument,
    system_name: str,
    name: str,
    *,
    object_references: tuple[str, ...],
    graphs: Mapping[str, GraphDocument],
    description: str | None = None,
) -> WorkspaceDocument:
    system = require_system(workspace, system_name)
    members = tuple(
        sorted(
            (_resolve_object_reference(reference, graphs) for reference in object_references),
            key=lambda item: (item.graph, item.object_id),
        )
    )
    zone = Zone(name=name, members=members, description=description)
    updated_system = replace(system, zones=_replace_named(system.zones, zone))
    updated = _replace_system(workspace, updated_system)
    validate_workspace(updated)
    validate_system_references(updated_system, graphs)
    return updated


def add_workspace_relationship(
    workspace: WorkspaceDocument,
    *,
    source_reference: str | tuple[str, ...],
    target_reference: str | tuple[str, ...],
    graphs: Mapping[str, GraphDocument],
    reason: str,
    validated: bool = False,
) -> tuple[WorkspaceDocument, WorkspaceRelationship]:
    """Persist one explicit join whose endpoints may belong to different graphs."""
    source_references = (
        (source_reference,) if isinstance(source_reference, str) else tuple(source_reference)
    )
    target_references = (
        (target_reference,) if isinstance(target_reference, str) else tuple(target_reference)
    )
    return add_workspace_relationship_fields(
        workspace,
        source_references=source_references,
        target_references=target_references,
        graphs=graphs,
        reason=reason,
        validated=validated,
    )


def add_workspace_relationship_fields(
    workspace: WorkspaceDocument,
    *,
    source_references: tuple[str, ...],
    target_references: tuple[str, ...],
    graphs: Mapping[str, GraphDocument],
    reason: str,
    validated: bool = False,
) -> tuple[WorkspaceDocument, WorkspaceRelationship]:
    """Persist one explicit single- or multi-field join across workspace graphs."""
    if not reason.strip():
        raise WorkspaceFailure(
            "missing_relationship_reason",
            "A workspace relationship requires a non-empty reason.",
        )
    if not 1 <= len(source_references) <= 8 or len(source_references) != len(target_references):
        raise WorkspaceFailure(
            "invalid_relationship_fields",
            "A workspace relationship requires one to eight ordered source/target field pairs.",
        )
    source = _resolve_workspace_fields(source_references, graphs)
    target = _resolve_workspace_fields(target_references, graphs)
    if source == target or (
        source.graph == target.graph
        and source.object_id == target.object_id
        and any(
            src_field.casefold() == tgt_field.casefold()
            for src_field, tgt_field in zip(source.fields, target.fields, strict=True)
        )
    ):
        raise WorkspaceFailure(
            "invalid_relationship_pair",
            "Workspace relationship endpoints must be different fields.",
        )
    pair_key = frozenset((_endpoint_key(source), _endpoint_key(target)))
    if any(
        frozenset((_endpoint_key(item.source), _endpoint_key(item.target))) == pair_key
        for item in workspace.relationships
    ):
        raise WorkspaceFailure(
            "relationship_exists",
            "A workspace relationship already exists for these fields.",
        )
    digest = hashlib.sha256(
        "\n".join(sorted(pair_key)).encode("utf-8")
    ).hexdigest()[:20]
    relationship = WorkspaceRelationship(
        id=f"rel-{digest}",
        source=source,
        target=target,
        state="validated" if validated else "draft",
        origin="human",
        reason=reason.strip(),
    )
    updated = replace(
        workspace,
        relationships=tuple(
            sorted((*workspace.relationships, relationship), key=lambda item: item.id)
        ),
    )
    validate_workspace(updated)
    validate_workspace_references(updated, graphs)
    return updated, relationship


def decide_workspace_relationship(
    workspace: WorkspaceDocument,
    relationship_id: str,
    *,
    state: str,
    reason: str,
) -> tuple[WorkspaceDocument, WorkspaceRelationship]:
    if state not in {"validated", "rejected"}:
        raise WorkspaceFailure(
            "invalid_relationship_state",
            f"Unsupported workspace relationship state: {state}",
        )
    if not reason.strip():
        raise WorkspaceFailure(
            "missing_relationship_reason",
            "A workspace relationship decision requires a non-empty reason.",
        )
    selected = next(
        (item for item in workspace.relationships if item.id == relationship_id),
        None,
    )
    if selected is None:
        raise WorkspaceFailure(
            "relationship_not_found",
            f"Workspace relationship not found: {relationship_id}",
        )
    updated_relationship = replace(selected, state=state, reason=reason.strip())
    updated = replace(
        workspace,
        relationships=tuple(
            updated_relationship if item.id == relationship_id else item
            for item in workspace.relationships
        ),
    )
    validate_workspace(updated)
    return updated, updated_relationship


def parse_schema_reference(reference: str) -> SchemaReference:
    graph, separator, namespace = reference.partition(":")
    if not separator or not graph or not namespace:
        raise WorkspaceFailure(
            "invalid_schema_reference",
            f"Schema reference must use GRAPH:NAMESPACE: {reference}",
        )
    return SchemaReference(graph=graph, namespace=namespace)


def require_system(workspace: WorkspaceDocument, name: str) -> WorkspaceSystem:
    system = _optional_system(workspace, name)
    if system is None:
        raise WorkspaceFailure(
            "system_not_found",
            f"System not found in workspace {workspace.name}: {name}",
        )
    return system


def resolve_zone(
    workspace: WorkspaceDocument,
    system_name: str,
    zone_name: str,
    *,
    graphs: Mapping[str, GraphDocument],
) -> ResolvedZone:
    system = require_system(workspace, system_name)
    validate_system_references(system, graphs)
    zone = next((item for item in system.zones if item.name == zone_name), None)
    if zone is None:
        raise WorkspaceFailure(
            "zone_not_found",
            f"Zone not found in system {system_name}: {zone_name}",
        )

    schema_areas = _schema_areas(system)
    objects: list[ResolvedZoneObject] = []
    for member in sorted(zone.members, key=lambda item: (item.graph, item.object_id)):
        node = graphs[member.graph].node_by_id().get(member.object_id)
        if node is None:
            continue
        namespace = str(node.metadata["namespace"])
        objects.append(
            ResolvedZoneObject(
                graph=member.graph,
                area=schema_areas[(member.graph, namespace)],
                namespace=namespace,
                name=str(node.metadata["name"]),
                label=node.label,
                type=node.type,
                object_id=node.id,
            )
        )
    return ResolvedZone(
        workspace=workspace.name,
        system=system.name,
        zone=zone.name,
        description=zone.description,
        objects=tuple(objects),
    )


def validate_system_references(
    system: WorkspaceSystem,
    graphs: Mapping[str, GraphDocument],
) -> None:
    for graph_name in system.graphs:
        graph = graphs.get(graph_name)
        if graph is None:
            raise WorkspaceFailure("graph_not_found", f"Graph not found: {graph_name}")
        if graph.name != graph_name:
            raise WorkspaceFailure(
                "graph_name_mismatch",
                f"Loaded graph {graph.name} does not match reference {graph_name}.",
            )

    schema_areas = _schema_areas(system)
    namespaces_by_graph: dict[str, set[str]] = {}
    for graph_name, namespace in schema_areas:
        graph = graphs[graph_name]
        if graph_name not in namespaces_by_graph:
            namespaces_by_graph[graph_name] = _graph_namespaces(graph)
        if namespace not in namespaces_by_graph[graph_name]:
            if graph.sync_origin() is not None:
                continue
            raise WorkspaceFailure(
                "schema_not_found",
                f"Schema not found in graph {graph_name}: {namespace}",
            )

    # A graph can occur in thousands of zone memberships. Build its index once
    # for this validation only; later requests must still inspect fresh graphs.
    nodes_by_graph: dict[str, dict[str, GraphNode]] = {}
    for zone in system.zones:
        for member in zone.members:
            graph = graphs[member.graph]
            if member.graph not in nodes_by_graph:
                nodes_by_graph[member.graph] = graph.node_by_id()
            node = nodes_by_graph[member.graph].get(member.object_id)
            if node is None and graph.sync_origin() is not None:
                continue
            if node is None or node.type not in {"table", "view"}:
                raise WorkspaceFailure(
                    "zone_member_not_found",
                    f"Zone {zone.name} references an unknown table or view in graph "
                    f"{member.graph}: {member.object_id}",
                )
            namespace = _node_namespace(node)
            if (member.graph, namespace) not in schema_areas:
                raise WorkspaceFailure(
                    "zone_schema_unassigned",
                    f"Assign {member.graph}:{namespace} to an area before adding "
                    f"{node.label} to zone {zone.name}.",
                )


def validate_workspace_references(
    workspace: WorkspaceDocument,
    graphs: Mapping[str, GraphDocument],
) -> None:
    for system in workspace.systems:
        validate_system_references(system, graphs)
    for relationship in workspace.relationships:
        for endpoint in (relationship.source, relationship.target):
            graph = graphs.get(endpoint.graph)
            if graph is None:
                raise WorkspaceFailure(
                    "graph_not_found",
                    f"Graph not found: {endpoint.graph}",
                )
            node = graph.node_by_id().get(endpoint.object_id)
            if graph.sync_origin() is not None and (
                node is None or missing_fields(graph, endpoint)
            ):
                continue
            if node is None or node.type not in {"table", "view"}:
                raise WorkspaceFailure(
                    "relationship_object_not_found",
                    f"Workspace relationship {relationship.id} references an unknown object "
                    f"in {endpoint.graph}: {endpoint.object_id}",
                )
            available = {
                field.label.casefold()
                for field in graph.nodes
                if field.type == "field" and field.metadata.get("object_id") == node.id
            }
            for field_name in endpoint.fields:
                if field_name.casefold() not in available:
                    raise WorkspaceFailure(
                        "relationship_field_not_found",
                        f"Workspace relationship {relationship.id} references an unknown field "
                        f"on {endpoint.graph}:{node.label}: {field_name}",
                    )


def dangling_references(
    workspace: WorkspaceDocument,
    graphs: Mapping[str, GraphDocument],
) -> tuple[DanglingReference, ...]:
    """Everything central in ``workspace`` that points into a published graph at nothing.

    The statements stay as they are, including a human ``validated``: only the people who made them
    may change them, and the object can come back.
    """
    found: list[DanglingReference] = []

    def note(kind: str, owner: str, graph: str, object_id: str, detail: str) -> None:
        found.append(DanglingReference(kind, workspace.name, owner, graph, object_id, detail))

    published = {name: item for name, item in graphs.items() if item.sync_origin() is not None}
    known_ids = {name: {node.id for node in item.nodes} for name, item in published.items()}
    for system in workspace.systems:
        for area in system.areas:
            for schema in area.schemas:
                graph = published.get(schema.graph)
                if graph is not None and schema.namespace not in _graph_namespaces(graph):
                    note("area_schema", area.name, schema.graph, "", schema.namespace)
        for zone in system.zones:
            for member in zone.members:
                graph = published.get(member.graph)
                if graph is not None and member.object_id not in known_ids[member.graph]:
                    note("zone_member", zone.name, member.graph, member.object_id, "")
    for relationship in workspace.relationships:
        for endpoint in (relationship.source, relationship.target):
            graph = published.get(endpoint.graph)
            if graph is None:
                continue
            if endpoint.object_id not in known_ids[endpoint.graph]:
                note("relationship_object", relationship.id, endpoint.graph, endpoint.object_id, "")
                continue
            for field_name in missing_fields(graph, endpoint):
                note(
                    "relationship_field",
                    relationship.id,
                    endpoint.graph,
                    endpoint.object_id,
                    field_name,
                )
    return tuple(found)


def referenced_graphs(workspace: WorkspaceDocument) -> frozenset[str]:
    """The graphs of this workspace something central points into, without reading any of them."""
    members = {name for system in workspace.systems for name in system.graphs}
    pointed_at: set[str] = set()
    for system in workspace.systems:
        pointed_at.update(schema.graph for area in system.areas for schema in area.schemas)
        pointed_at.update(member.graph for zone in system.zones for member in zone.members)
    for relationship in workspace.relationships:
        pointed_at.update((relationship.source.graph, relationship.target.graph))
    return frozenset(pointed_at & members)


def missing_fields(
    graph: GraphDocument, endpoint: WorkspaceRelationshipEndpoint,
) -> tuple[str, ...]:
    available = {
        node.label.casefold()
        for node in graph.nodes
        if node.type == "field" and node.metadata.get("object_id") == endpoint.object_id
    }
    return tuple(item for item in endpoint.fields if item.casefold() not in available)


def _resolve_object_reference(
    reference: str,
    graphs: Mapping[str, GraphDocument],
) -> ZoneMember:
    graph_name, separator, label = reference.partition(":")
    if not separator or not graph_name or not label:
        raise WorkspaceFailure(
            "invalid_object_reference",
            f"Object reference must use GRAPH:NAMESPACE.OBJECT: {reference}",
        )
    graph = graphs.get(graph_name)
    if graph is None:
        raise WorkspaceFailure("graph_not_found", f"Graph not found: {graph_name}")
    matches = [
        node for node in graph.nodes if node.type in {"table", "view"} and node.label == label
    ]
    if len(matches) != 1:
        raise WorkspaceFailure(
            "object_not_found",
            f"Table or view not found in graph {graph_name}: {label}",
        )
    return ZoneMember(graph=graph_name, object_id=matches[0].id)


def _resolve_workspace_fields(
    references: tuple[str, ...],
    graphs: Mapping[str, GraphDocument],
) -> WorkspaceRelationshipEndpoint:
    resolved = tuple(_resolve_workspace_field(reference, graphs) for reference in references)
    owners = {(item.graph, item.object_id) for item in resolved}
    if len(owners) != 1:
        raise WorkspaceFailure(
            "invalid_relationship_fields",
            "All fields on one side of a workspace relationship must belong to one object.",
        )
    fields = tuple(item.fields[0] for item in resolved)
    if len({field.casefold() for field in fields}) != len(fields):
        raise WorkspaceFailure(
            "invalid_relationship_fields",
            "Workspace relationship field lists cannot contain duplicates.",
        )
    return WorkspaceRelationshipEndpoint(
        graph=resolved[0].graph,
        object_id=resolved[0].object_id,
        fields=fields,
    )


def _resolve_workspace_field(
    reference: str,
    graphs: Mapping[str, GraphDocument],
) -> WorkspaceRelationshipEndpoint:
    graph_name, separator, field_reference = reference.partition(":")
    if not separator or not graph_name or not field_reference:
        raise WorkspaceFailure(
            "invalid_field_reference",
            f"Workspace field reference must use GRAPH:NAMESPACE.OBJECT.FIELD: {reference}",
        )
    graph = graphs.get(graph_name)
    if graph is None:
        raise WorkspaceFailure("graph_not_found", f"Graph not found: {graph_name}")
    try:
        resolved = resolve_field(graph, field_reference)
    except RelationshipFailure as exc:
        raise WorkspaceFailure(exc.code, str(exc)) from exc
    return WorkspaceRelationshipEndpoint(
        graph=graph_name,
        object_id=resolved.object_node.id,
        fields=(resolved.field_node.label,),
    )


def _endpoint_key(endpoint: WorkspaceRelationshipEndpoint) -> str:
    return "\x1f".join((endpoint.graph, endpoint.object_id, *endpoint.fields))


def _graph_namespaces(graph: GraphDocument) -> set[str]:
    return {
        str(node.metadata["namespace"])
        for node in graph.nodes
        if node.type in {"table", "view"} and node.metadata.get("namespace") is not None
    }


def _node_namespace(node: GraphNode) -> str:
    namespace = node.metadata.get("namespace")
    if not isinstance(namespace, str) or not namespace:
        raise WorkspaceFailure(
            "invalid_graph_object",
            f"Graph object has no namespace: {node.id}",
        )
    return namespace


def _schema_areas(system: WorkspaceSystem) -> dict[tuple[str, str], str]:
    return {
        (schema.graph, schema.namespace): area.name
        for area in system.areas
        for schema in area.schemas
    }


def _optional_system(workspace: WorkspaceDocument, name: str) -> WorkspaceSystem | None:
    return next((item for item in workspace.systems if item.name == name), None)


def _replace_system(
    workspace: WorkspaceDocument,
    system: WorkspaceSystem,
) -> WorkspaceDocument:
    return replace(
        workspace,
        systems=_replace_named(workspace.systems, system),
    )


def _replace_named(
    items: tuple[_NamedType, ...],
    replacement: _NamedType,
) -> tuple[_NamedType, ...]:
    retained = [item for item in items if item.name != replacement.name]
    return tuple(sorted((*retained, replacement), key=lambda item: item.name))
