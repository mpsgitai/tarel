"""Deterministic fingerprints that separate definition, documentation and binding changes.

A fingerprint hashes a canonical JSON projection. The definition projection keeps expressions as
written (whitespace-normalized only); two different texts are different definitions even when they
might compute the same value, because TAREL never claims mathematical equivalence.
"""

from __future__ import annotations

import hashlib
import json

from tarel.semantics.model import (
    SemanticDataset,
    SemanticField,
    SemanticMetric,
    SemanticModel,
    SemanticRelationship,
    SemanticTarget,
    model_targets,
    target_label,
)


def canonical_sha256(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def target_definition(target: SemanticTarget) -> dict[str, object]:
    """What a target computes or references, without documentation or graph bindings."""
    if isinstance(target, SemanticField):
        return {
            "data_type": target.data_type,
            "default_aggregation": target.default_aggregation,
            "dependencies": _dependencies(target),
            "expressions": _expressions(target),
            "is_time": target.is_time,
            "name": target.name,
        }
    if isinstance(target, SemanticMetric):
        return {
            "aggregation": target.aggregation.to_dict() if target.aggregation else None,
            "data_type": target.data_type,
            "dataset": target.dataset,
            "dependencies": _dependencies(target),
            "expressions": _expressions(target),
            "filters": [" ".join(item.split()) for item in target.filters],
            "grain": target.grain,
            "kind": target.kind,
            "name": target.name,
            "source_aggregation": target.source_aggregation,
            "time_dimension": target.time_dimension,
            "unit": target.unit,
        }
    if isinstance(target, SemanticDataset):
        return {
            "name": target.name,
            "primary_key": list(target.primary_key),
            "source": " ".join(target.source.split()),
        }
    if isinstance(target, SemanticRelationship):
        return {
            "cardinality": target.cardinality,
            "from_dataset": target.from_dataset,
            "from_fields": list(target.from_fields),
            "name": target.name,
            "to_dataset": target.to_dataset,
            "to_fields": list(target.to_fields),
        }
    return {"name": target.name}


def target_documentation(
    label: str | None,
    description: str | None,
    synonyms: tuple[str, ...],
) -> dict[str, object]:
    return {"description": description, "label": label, "synonyms": list(synonyms)}


def target_documentation_sha256(
    label: str | None,
    description: str | None,
    synonyms: tuple[str, ...],
) -> str:
    return canonical_sha256(target_documentation(label, description, synonyms))


def target_binding(target: SemanticTarget) -> str | None:
    if isinstance(target, SemanticDataset | SemanticField):
        return target.graph_node_id
    if isinstance(target, SemanticRelationship):
        return target.graph_edge_id
    return None


def definition_sha256(models: tuple[SemanticModel, ...]) -> str:
    return canonical_sha256(
        [
            [kind, target.id, target_definition(target)]
            for kind, target in model_targets(models)
        ]
    )


def source_documentation_sha256(models: tuple[SemanticModel, ...]) -> str:
    return canonical_sha256(
        [
            [
                target.id,
                target_documentation(target_label(target), target.description, target.synonyms),
            ]
            for _kind, target in model_targets(models)
        ]
    )


def binding_sha256(models: tuple[SemanticModel, ...]) -> str:
    bindings: list[list[object]] = []
    for _kind, target in model_targets(models):
        bindings.append([target.id, target_binding(target)])
        if isinstance(target, SemanticField | SemanticMetric):
            bindings.extend(
                [target.id, item.reference, item.graph_node_id]
                for item in target.dependencies
                if item.graph_node_id is not None
            )
    return canonical_sha256(bindings)


def _expressions(target: SemanticField | SemanticMetric) -> list[list[str]]:
    return [
        [item.dialect.casefold(), " ".join(item.expression.split())]
        for item in target.expressions
    ]


def _dependencies(target: SemanticField | SemanticMetric) -> list[list[object]]:
    return [
        [item.kind, item.reference, item.evidence, item.target_id]
        for item in target.dependencies
    ]
