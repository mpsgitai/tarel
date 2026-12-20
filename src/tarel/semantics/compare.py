"""Format-neutral comparison of two semantic imports, for round trips and migrations.

Elements match by normalized name, inside their model when a document has several: datasets by
name, fields by dataset and name, metrics by dataset and local name, relationships by their
endpoint datasets and columns. Two matched
elements differ when their effective documentation, time flag or declared aggregation differ.
Expressions are not compared: the same calculation is spelled differently in every dialect and
TAREL never claims two expressions are equivalent.
"""

from __future__ import annotations

from dataclasses import dataclass

from tarel.semantics.bindings import normalized_name
from tarel.semantics.contracts import SemanticImportDocument, effective_documentation
from tarel.semantics.dependencies import metric_local_name

_KINDS = ("datasets", "fields", "metrics", "relationships")


@dataclass(frozen=True, slots=True)
class SemanticComparison:
    left: str
    right: str
    matched: dict[str, int]
    only_left: dict[str, tuple[str, ...]]
    only_right: dict[str, tuple[str, ...]]
    differences: tuple[dict[str, object], ...]

    @property
    def equivalent(self) -> bool:
        return (
            not self.differences
            and not any(self.only_left.values())
            and not any(self.only_right.values())
        )

    def to_dict(self, *, limit: int = 50) -> dict[str, object]:
        return {
            "differences": list(self.differences[:limit]),
            "differences_total": len(self.differences),
            "equivalent": self.equivalent,
            "left": self.left,
            "matched": dict(self.matched),
            "only_left": {key: list(value[:limit]) for key, value in self.only_left.items()},
            "only_right": {key: list(value[:limit]) for key, value in self.only_right.items()},
            "right": self.right,
        }


def compare_semantic_documents(
    left: SemanticImportDocument,
    right: SemanticImportDocument,
) -> SemanticComparison:
    left_elements = _elements(left)
    right_elements = _elements(right)
    matched: dict[str, int] = {}
    only_left: dict[str, tuple[str, ...]] = {}
    only_right: dict[str, tuple[str, ...]] = {}
    differences: list[dict[str, object]] = []
    for kind in _KINDS:
        lefts, rights = left_elements[kind], right_elements[kind]
        common = sorted(set(lefts) & set(rights))
        matched[kind] = len(common)
        only_left[kind] = tuple(lefts[key][0] for key in sorted(set(lefts) - set(rights)))
        only_right[kind] = tuple(rights[key][0] for key in sorted(set(rights) - set(lefts)))
        for key in common:
            label, left_facts = lefts[key]
            _right_label, right_facts = rights[key]
            for aspect in sorted(set(left_facts) | set(right_facts)):
                if left_facts.get(aspect) != right_facts.get(aspect):
                    differences.append(
                        {
                            "aspect": aspect,
                            "element": label,
                            "kind": kind[:-1],
                            "left": left_facts.get(aspect),
                            "right": right_facts.get(aspect),
                        }
                    )
    return SemanticComparison(
        left=left.name,
        right=right.name,
        matched=matched,
        only_left=only_left,
        only_right=only_right,
        differences=tuple(differences),
    )


Facts = dict[str, object]


def _elements(
    document: SemanticImportDocument,
) -> dict[str, dict[tuple[str, ...], tuple[str, Facts]]]:
    values = effective_documentation(document)
    elements: dict[str, dict[tuple[str, ...], tuple[str, Facts]]] = {kind: {} for kind in _KINDS}

    def docs(target_id: str) -> Facts:
        _label, description, synonyms = values[target_id]
        return {"description": description, "synonyms": sorted(synonyms)}

    # Formats name their single model differently, so one-model documents match without the
    # model name; with several models the name keeps same-named elements apart.
    scoped = len(document.models) > 1
    for model in document.models:
        scope: tuple[str, ...] = (normalized_name(model.name),) if scoped else ()
        prefix = f"{model.name}/" if scoped else ""
        for dataset in model.datasets:
            dataset_key = normalized_name(dataset.name)
            elements["datasets"][(*scope, dataset_key)] = (
                f"{prefix}{dataset.name}",
                docs(dataset.id),
            )
            for field in dataset.fields:
                facts = {**docs(field.id), "is_time": field.is_time}
                elements["fields"][(*scope, dataset_key, normalized_name(field.name))] = (
                    f"{prefix}{dataset.name}.{field.name}",
                    facts,
                )
        for metric in model.metrics:
            local = metric_local_name(metric)
            dataset_key = normalized_name(metric.dataset or "")
            facts = {
                **docs(metric.id),
                "aggregation": (
                    metric.aggregation.default_aggregation if metric.aggregation else None
                ),
            }
            label = f"{metric.dataset}.{local}" if metric.dataset else local
            elements["metrics"][(*scope, dataset_key, normalized_name(local))] = (
                f"{prefix}{label}",
                facts,
            )
        for relationship in model.relationships:
            key = (
                *scope,
                normalized_name(relationship.from_dataset),
                normalized_name(relationship.to_dataset),
                *(normalized_name(item) for item in relationship.from_fields),
                "->",
                *(normalized_name(item) for item in relationship.to_fields),
            )
            facts = {"cardinality": relationship.cardinality}
            elements["relationships"][key] = (f"{prefix}{relationship.name}", facts)
    return elements
