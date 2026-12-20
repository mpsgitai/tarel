"""Read-only projections that keep source semantics distinct from TAREL claims.

Every projected target carries its effective documentation (source plus overlay), the source
values under ``original``, the overlay and the review state, so a reader always sees which
value came from the source and which from a TAREL user.
"""

from __future__ import annotations

from collections.abc import Iterable

from tarel.semantics.contracts import (
    SemanticImportDocument,
    effective_documentation,
    review_states,
)
from tarel.semantics.model import (
    SemanticDataset,
    SemanticField,
    SemanticMetric,
    SemanticRelationship,
    SemanticTarget,
)


class SemanticView:
    """Effective documentation, overlays and review states of one document, computed once."""

    def __init__(self, document: SemanticImportDocument) -> None:
        self.document = document
        self.values = effective_documentation(document)
        self.overlays = {item.target_id: item for item in document.edits}
        self.states = review_states(document)

    def target(self, target: SemanticTarget, kind: str) -> dict[str, object]:
        label, description, synonyms = self.values[target.id]
        overlay = self.overlays.get(target.id)
        return {
            "description": description,
            "import_name": self.document.name,
            "import_revision": self.document.revision,
            "kind": kind,
            "label": label,
            "name": target.name,
            "original": {
                "description": target.description,
                "synonyms": list(target.synonyms),
            },
            "overlay": (
                {
                    "fields": list(overlay.fields),
                    "reason": overlay.reason,
                    "status": overlay.status,
                }
                if overlay is not None
                else None
            ),
            "patch_count": sum(
                1 for item in self.document.edits if item.target_id == target.id
            ),
            "review_state": self.states[target.id],
            "source_reference": target.source_reference,
            "synonyms": list(synonyms),
            "target_id": target.id,
        }

    def dataset(self, dataset: SemanticDataset, *, fields: bool = True) -> dict[str, object]:
        payload = {
            **self.target(dataset, "dataset"),
            "binding_evidence": dataset.binding_evidence,
            "graph_node_id": dataset.graph_node_id,
            "primary_key": list(dataset.primary_key),
            "source": dataset.source,
        }
        if fields:
            payload["fields"] = [self.field(item) for item in dataset.fields]
        return payload

    def field(self, field: SemanticField) -> dict[str, object]:
        return {
            **self.target(field, "field"),
            "binding_evidence": field.binding_evidence,
            "data_type": field.data_type,
            "default_aggregation": field.default_aggregation,
            "dependencies": [item.to_dict() for item in field.dependencies],
            "expressions": [item.to_dict() for item in field.expressions],
            "graph_node_id": field.graph_node_id,
            "is_time": field.is_time,
        }

    def metric(self, metric: SemanticMetric) -> dict[str, object]:
        return {
            **self.target(metric, "metric"),
            "aggregation": metric.aggregation.to_dict() if metric.aggregation else None,
            "data_type": metric.data_type,
            "dataset": metric.dataset,
            "dependencies": [item.to_dict() for item in metric.dependencies],
            "expressions": [item.to_dict() for item in metric.expressions],
            "filters": list(metric.filters),
            "kind": metric.kind,
            "source_aggregation": metric.source_aggregation,
            "time_dimension": metric.time_dimension,
        }

    def relationship(self, relationship: SemanticRelationship) -> dict[str, object]:
        return {
            **self.target(relationship, "relationship"),
            "binding_evidence": relationship.binding_evidence,
            "cardinality": relationship.cardinality,
            "from_dataset": relationship.from_dataset,
            "from_fields": list(relationship.from_fields),
            "graph_edge_id": relationship.graph_edge_id,
            "to_dataset": relationship.to_dataset,
            "to_fields": list(relationship.to_fields),
        }


def semantic_import_catalog(
    documents: Iterable[SemanticImportDocument],
) -> list[dict[str, object]]:
    return [
        {
            **document.summary_dict(),
            "diagnostic_items": [item.to_dict() for item in document.diagnostics],
        }
        for document in sorted(documents, key=lambda item: item.name.casefold())
    ]


def semantic_model_catalog(
    documents: Iterable[SemanticImportDocument],
) -> list[dict[str, object]]:
    payload: list[dict[str, object]] = []
    for document in sorted(documents, key=lambda item: item.name.casefold()):
        view = SemanticView(document)
        for model in document.models:
            payload.append(
                {
                    **view.target(model, "model"),
                    "datasets": [view.dataset(item) for item in model.datasets],
                    "metrics": [view.metric(item) for item in model.metrics],
                    "relationships": [view.relationship(item) for item in model.relationships],
                }
            )
    return payload


def semantic_node_bindings(
    documents: Iterable[SemanticImportDocument],
) -> dict[tuple[str, str], list[dict[str, object]]]:
    bindings: dict[tuple[str, str], list[dict[str, object]]] = {}
    for document in documents:
        if document.graph_name is None:
            continue
        view = SemanticView(document)
        for model in document.models:
            for dataset in model.datasets:
                if dataset.graph_node_id is not None:
                    bindings.setdefault((document.graph_name, dataset.graph_node_id), []).append(
                        view.dataset(dataset, fields=False)
                    )
                for field in dataset.fields:
                    if field.graph_node_id is not None:
                        bindings.setdefault((document.graph_name, field.graph_node_id), []).append(
                            view.field(field)
                        )
    for records in bindings.values():
        records.sort(key=lambda item: (str(item["import_name"]), str(item["target_id"])))
    return bindings


def semantic_edge_bindings(
    documents: Iterable[SemanticImportDocument],
) -> dict[tuple[str, str], list[dict[str, object]]]:
    bindings: dict[tuple[str, str], list[dict[str, object]]] = {}
    for document in documents:
        if document.graph_name is None:
            continue
        view = SemanticView(document)
        for model in document.models:
            for relationship in model.relationships:
                if relationship.graph_edge_id is None:
                    continue
                bindings.setdefault((document.graph_name, relationship.graph_edge_id), []).append(
                    view.relationship(relationship)
                )
    for records in bindings.values():
        records.sort(key=lambda item: (str(item["import_name"]), str(item["target_id"])))
    return bindings


def semantic_search_sources(
    documents: Iterable[SemanticImportDocument],
    *,
    validated_only: bool = False,
) -> dict[str, tuple[tuple[str, str, int], ...]]:
    """Index imported labels, descriptions, synonyms, and metric names by bound graph node ID.

    Targets reviewed as ``rejected`` never contribute. When ``validated_only`` is true, only
    targets explicitly reviewed as ``validated`` contribute search terms. Imported terms carry
    ``imported_semantic_*`` reason prefixes so provenance stays distinguishable from
    TAREL-authored annotations.
    """
    from tarel.semantics.contracts import effective_documentation, review_states

    collected: dict[str, list[tuple[str, str, int]]] = {}

    def _add(node_id: str | None, items: list[tuple[str, str, int]]) -> None:
        if node_id is None:
            return
        bucket = collected.setdefault(node_id, [])
        for reason, text, weight in items:
            if text.strip():
                bucket.append((reason, text, weight))

    for document in documents:
        docs = effective_documentation(document)
        states = review_states(document)

        def _visible(target_id: str, states_map: dict[str, str] = states) -> bool:
            state = states_map.get(target_id)
            if state == "rejected":
                return False  # a human rejected these terms; they never steer retrieval
            return state == "validated" if validated_only else True

        for model in document.models:
            dataset_nodes: dict[str, str] = {}
            for dataset in model.datasets:
                if dataset.graph_node_id is not None:
                    dataset_nodes[dataset.name] = dataset.graph_node_id
                    if _visible(dataset.id):
                        label, description, synonyms = docs[dataset.id]
                        _add(
                            dataset.graph_node_id,
                            [
                                ("imported_semantic_label", label or dataset.name, 9),
                                ("imported_semantic_synonym", " ".join(synonyms), 9),
                                ("imported_semantic_description", description or "", 7),
                            ],
                        )
                for item in dataset.fields:
                    if item.graph_node_id is not None and _visible(item.id):
                        label, description, synonyms = docs[item.id]
                        _add(
                            item.graph_node_id,
                            [
                                ("imported_semantic_label", label or item.name, 8),
                                ("imported_semantic_synonym", " ".join(synonyms), 8),
                                ("imported_semantic_description", description or "", 6),
                            ],
                        )
            for metric in model.metrics:
                if not _visible(metric.id):
                    continue
                node_id = dataset_nodes.get(metric.dataset or "")
                if node_id is None:
                    continue
                label, description, synonyms = docs[metric.id]
                _add(
                    node_id,
                    [
                        ("imported_semantic_metric", f"{metric.name} {label or ''}".strip(), 8),
                        ("imported_semantic_synonym", " ".join(synonyms), 8),
                        ("imported_semantic_description", description or "", 6),
                    ],
                )

    return {node_id: tuple(items) for node_id, items in collected.items()}
