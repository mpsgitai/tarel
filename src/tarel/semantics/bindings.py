"""Conservative bindings from normalized semantics to stable TAREL graph IDs.

Datasets bind by their declared source at three tiers (``catalog.namespace.name``,
``namespace.name``, ``name``); more than one match at a tier is reported as ambiguous with its
candidates and stays unbound. Inside a bound object a field binds when its expression is exactly
one column whose name matches one graph field, first exactly (case-insensitive) and then after
normalization (case, spaces, underscores). A human override applies only to the graph it names.
"""

from __future__ import annotations

import re
from dataclasses import replace

from tarel.graph.contracts import GraphDocument, GraphEdge, GraphNode
from tarel.semantics.contracts import SemanticBindingOverride
from tarel.semantics.dependencies import identifier_parts, sole_column
from tarel.semantics.model import (
    SemanticDataset,
    SemanticDependency,
    SemanticDiagnostic,
    SemanticField,
    SemanticModel,
    SemanticRelationship,
)

_NORMALIZE = re.compile(r"[^0-9a-z]+")
BINDING_DIAGNOSTIC_CODES = frozenset(
    {
        "binding_override_invalid",
        "dataset_binding_ambiguous",
        "dataset_not_bound",
        "field_computed",
        "field_not_bound",
        "relationship_binding_ambiguous",
        "relationship_not_bound",
        "relationship_target_external",
        "semantic_import_unbound",
    }
)
_OBJECT_TYPES = frozenset({"table", "view"})


def normalized_name(value: str) -> str:
    return _NORMALIZE.sub("", value.casefold())


def unbind_semantic_models(models: tuple[SemanticModel, ...]) -> tuple[SemanticModel, ...]:
    return tuple(
        replace(
            model,
            datasets=tuple(
                replace(
                    dataset,
                    graph_node_id=None,
                    binding_evidence=None,
                    fields=tuple(
                        replace(
                            field,
                            graph_node_id=None,
                            binding_evidence=None,
                            dependencies=_unbound(field.dependencies),
                        )
                        for field in dataset.fields
                    ),
                )
                for dataset in model.datasets
            ),
            metrics=tuple(
                replace(metric, dependencies=_unbound(metric.dependencies))
                for metric in model.metrics
            ),
            relationships=tuple(
                replace(item, graph_edge_id=None, binding_evidence=None)
                for item in model.relationships
            ),
        )
        for model in models
    )


def bind_semantic_models(
    models: tuple[SemanticModel, ...],
    graph: GraphDocument | None,
    diagnostics: list[SemanticDiagnostic],
    overrides: tuple[SemanticBindingOverride, ...] = (),
) -> tuple[SemanticModel, ...]:
    models = unbind_semantic_models(models)
    if graph is None:
        diagnostics.append(
            SemanticDiagnostic(
                level="info",
                code="semantic_import_unbound",
                message="No graph was selected; bind the import later with `tarel semantic bind`.",
                source_reference="/",
            )
        )
        return models
    return _Binder(graph, overrides, diagnostics).bind(models)


class _Binder:
    def __init__(
        self,
        graph: GraphDocument,
        overrides: tuple[SemanticBindingOverride, ...],
        diagnostics: list[SemanticDiagnostic],
    ) -> None:
        self.graph = graph
        self.diagnostics = diagnostics
        self.nodes = graph.node_by_id()
        self.edges = {edge.id: edge for edge in graph.edges}
        self.objects = tuple(node for node in graph.nodes if node.type in _OBJECT_TYPES)
        self.fields_by_object: dict[str, list[GraphNode]] = {}
        for node in graph.nodes:
            if node.type == "field":
                owner = str(node.metadata.get("object_id") or "")
                self.fields_by_object.setdefault(owner, []).append(node)
        self.overrides = {
            item.target_id: item for item in overrides if item.graph_name == graph.name
        }

    def bind(self, models: tuple[SemanticModel, ...]) -> tuple[SemanticModel, ...]:
        bound: list[SemanticModel] = []
        for model in models:
            datasets = tuple(self._dataset(item) for item in model.datasets)
            by_name = {item.name: item for item in datasets}
            metrics = tuple(
                replace(
                    metric,
                    dependencies=self._dependencies(metric.dependencies, by_name),
                )
                for metric in model.metrics
            )
            datasets = tuple(
                replace(
                    dataset,
                    fields=tuple(
                        replace(
                            field,
                            dependencies=self._dependencies(field.dependencies, by_name),
                        )
                        for field in dataset.fields
                    ),
                )
                for dataset in datasets
            )
            relationships = tuple(
                self._relationship(item, by_name) for item in model.relationships
            )
            bound.append(
                replace(
                    model,
                    datasets=datasets,
                    metrics=metrics,
                    relationships=relationships,
                )
            )
        return tuple(bound)

    def _dataset(self, dataset: SemanticDataset) -> SemanticDataset:
        override = self.overrides.get(dataset.id)
        if override is not None:
            node = self._override_node(override, _OBJECT_TYPES, dataset.source_reference)
            if node is None:
                return dataset
            return self._fields(
                replace(dataset, graph_node_id=node.id, binding_evidence="override")
            )
        matches = self.match_object(dataset.source)
        if len(matches) == 1:
            return self._fields(
                replace(dataset, graph_node_id=matches[0].id, binding_evidence="exact")
            )
        if matches:
            self.diagnostics.append(
                SemanticDiagnostic(
                    level="warning",
                    code="dataset_binding_ambiguous",
                    message=(
                        f"{len(matches)} graph objects match source {dataset.source}; "
                        "choose one with `tarel semantic bind --target`."
                    ),
                    source_reference=dataset.source_reference,
                    candidates=tuple(sorted(node.id for node in matches)),
                )
            )
        else:
            self.diagnostics.append(
                SemanticDiagnostic(
                    level="warning",
                    code="dataset_not_bound",
                    message=f"No graph object matches source: {dataset.source}",
                    source_reference=dataset.source_reference,
                )
            )
        return dataset

    def match_object(self, source: str) -> list[GraphNode]:
        """Objects matching the first tier that matches at all; empty when none does."""
        parts = identifier_parts(source)
        if not parts:
            return []
        tiers = (
            ".".join(parts).casefold(),
            ".".join(parts[-2:]).casefold() if len(parts) >= 2 else "",
            parts[-1].casefold(),
        )
        for index, expected in enumerate(tiers):
            if not expected:
                continue
            matches = [
                node for node in self.objects if _object_names(self.graph, node)[index] == expected
            ]
            if matches:
                return matches
        return []

    def _fields(self, dataset: SemanticDataset) -> SemanticDataset:
        assert dataset.graph_node_id is not None
        candidates = self.fields_by_object.get(dataset.graph_node_id, [])
        fields: list[SemanticField] = []
        for field in dataset.fields:
            override = self.overrides.get(field.id)
            if override is not None:
                node = self._override_node(override, frozenset({"field"}), field.source_reference)
                fields.append(
                    replace(field, graph_node_id=node.id, binding_evidence="override")
                    if node is not None
                    else field
                )
                continue
            column = _field_column(field)
            node, evidence = _match_column(column, candidates) if column else (None, None)
            if node is None:
                self.diagnostics.append(
                    SemanticDiagnostic(
                        level="warning" if column else "info",
                        code="field_not_bound" if column else "field_computed",
                        message=(
                            "No graph field matches the single-column expression of "
                            f"{dataset.name}.{field.name}"
                            if column
                            else f"{dataset.name}.{field.name} is computed; it binds through "
                            "its dependencies only"
                        ),
                        source_reference=field.source_reference,
                    )
                )
                fields.append(field)
            else:
                fields.append(replace(field, graph_node_id=node.id, binding_evidence=evidence))
        return replace(dataset, fields=tuple(fields))

    def _dependencies(
        self,
        dependencies: tuple[SemanticDependency, ...],
        datasets: dict[str, SemanticDataset],
    ) -> tuple[SemanticDependency, ...]:
        resolved: list[SemanticDependency] = []
        for item in dependencies:
            if item.kind != "column":
                resolved.append(item)
                continue
            parts = identifier_parts(item.reference)
            # ``analytics.orders.order_total`` may name the dataset ``analytics.orders``.
            dataset = (
                datasets.get(".".join(parts[:-1])) or datasets.get(parts[-2])
                if len(parts) >= 2
                else None
            )
            if dataset is None or dataset.graph_node_id is None:
                resolved.append(item)
                continue
            node, _evidence = _match_column(
                parts[-1], self.fields_by_object.get(dataset.graph_node_id, [])
            )
            resolved.append(replace(item, graph_node_id=node.id) if node else item)
        return tuple(resolved)

    def _relationship(
        self,
        relationship: SemanticRelationship,
        datasets: dict[str, SemanticDataset],
    ) -> SemanticRelationship:
        override = self.overrides.get(relationship.id)
        if override is not None:
            if override.graph_id is None:
                return relationship
            if override.graph_id not in self.edges:
                self._invalid_override(override, relationship.source_reference)
                return relationship
            return replace(
                relationship,
                graph_edge_id=override.graph_id,
                binding_evidence="override",
            )
        source = self._endpoint(relationship.from_dataset, datasets, relationship)
        target = self._endpoint(relationship.to_dataset, datasets, relationship)
        if source is None or target is None:
            self.diagnostics.append(
                SemanticDiagnostic(
                    level="warning",
                    code="relationship_not_bound",
                    message="Semantic relationship endpoints are not both bound to graph objects.",
                    source_reference=relationship.source_reference,
                )
            )
            return relationship
        from_columns = _columns(relationship.from_dataset, relationship.from_fields, datasets)
        to_columns = _columns(relationship.to_dataset, relationship.to_fields, datasets)
        forward = [
            edge for edge in self.graph.edges
            if _edge_matches(edge, source, target, from_columns, to_columns)
        ]
        backward = [
            edge for edge in self.graph.edges
            if _edge_matches(edge, target, source, to_columns, from_columns)
        ]
        matching = forward or backward
        if len(matching) == 1:
            return replace(relationship, graph_edge_id=matching[0].id, binding_evidence="exact")
        self.diagnostics.append(
            SemanticDiagnostic(
                level="warning",
                code="relationship_not_bound" if not matching else "relationship_binding_ambiguous",
                message=(
                    "No declared graph relationship matches the semantic relationship; "
                    "TAREL does not invent a foreign key."
                    if not matching
                    else "Multiple graph relationships match the semantic relationship."
                ),
                source_reference=relationship.source_reference,
                candidates=tuple(sorted(edge.id for edge in matching)),
            )
        )
        return relationship

    def _endpoint(
        self,
        name: str,
        datasets: dict[str, SemanticDataset],
        relationship: SemanticRelationship,
    ) -> str | None:
        dataset = datasets.get(name)
        if dataset is not None:
            return dataset.graph_node_id
        matches = self.match_object(name)
        self.diagnostics.append(
            SemanticDiagnostic(
                level="info",
                code="relationship_target_external",
                message=(
                    f"Relationship endpoint {name} is not defined in this import; "
                    "it binds by graph object name only."
                ),
                source_reference=relationship.source_reference,
                candidates=tuple(sorted(node.id for node in matches)) if len(matches) > 1 else (),
            )
        )
        return matches[0].id if len(matches) == 1 else None

    def _override_node(
        self,
        override: SemanticBindingOverride,
        types: frozenset[str],
        source_reference: str,
    ) -> GraphNode | None:
        if override.graph_id is None:
            return None
        node = self.nodes.get(override.graph_id)
        if node is None or node.type not in types:
            self._invalid_override(override, source_reference)
            return None
        return node

    def _invalid_override(self, override: SemanticBindingOverride, source_reference: str) -> None:
        self.diagnostics.append(
            SemanticDiagnostic(
                level="warning",
                code="binding_override_invalid",
                message=(
                    f"Binding override for {override.target_id} names {override.graph_id}, "
                    f"which graph {self.graph.name} no longer has with a matching type."
                ),
                source_reference=source_reference,
            )
        )


def _object_names(graph: GraphDocument, node: GraphNode) -> tuple[str, str, str]:
    namespace = str(node.metadata.get("namespace") or "")
    name = str(node.metadata.get("name") or node.label.rsplit(".", 1)[-1])
    return (
        f"{graph.catalog}.{namespace}.{name}".casefold(),
        f"{namespace}.{name}".casefold(),
        name.casefold(),
    )


def _field_column(field: SemanticField) -> str | None:
    for expression in field.expressions:
        column = sole_column(expression.expression)
        if column is not None:
            return column
    return None


def _match_column(
    column: str,
    candidates: list[GraphNode],
) -> tuple[GraphNode | None, str | None]:
    exact = [node for node in candidates if node.label.casefold() == column.casefold()]
    if len(exact) == 1:
        return exact[0], "exact"
    if exact:
        return None, None
    wanted = normalized_name(column)
    normalized = [node for node in candidates if normalized_name(node.label) == wanted]
    return (normalized[0], "normalized") if len(normalized) == 1 and wanted else (None, None)


def _columns(
    dataset_name: str,
    names: tuple[str, ...],
    datasets: dict[str, SemanticDataset],
) -> tuple[str, ...]:
    """Physical column names behind relationship fields; semantic names map through fields."""
    dataset = datasets.get(dataset_name)
    if dataset is None:
        return tuple(name.casefold() for name in names)
    by_name = {field.name: field for field in dataset.fields}
    columns: list[str] = []
    for name in names:
        field = by_name.get(name)
        column = _field_column(field) if field is not None else None
        columns.append((column or name).casefold())
    return tuple(columns)


def _edge_matches(
    edge: GraphEdge,
    source_id: str,
    target_id: str,
    from_columns: tuple[str, ...],
    to_columns: tuple[str, ...],
) -> bool:
    if edge.type != "foreign_key" or edge.source_id != source_id or edge.target_id != target_id:
        return False
    edge_from = edge.metadata.get("from_fields")
    edge_to = edge.metadata.get("to_fields")
    if not isinstance(edge_from, list) or not isinstance(edge_to, list):
        return False
    return (
        tuple(normalized_name(str(item)) for item in edge_from)
        == tuple(normalized_name(item) for item in from_columns)
        and tuple(normalized_name(str(item)) for item in edge_to)
        == tuple(normalized_name(item) for item in to_columns)
    )


def _unbound(dependencies: tuple[SemanticDependency, ...]) -> tuple[SemanticDependency, ...]:
    return tuple(replace(item, graph_node_id=None) for item in dependencies)
