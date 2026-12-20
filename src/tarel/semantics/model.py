"""Normalized semantic-model elements: models, datasets, fields, metrics and relationships.

The records describe what an external semantic layer declares. Expressions stay verbatim in their
source dialect. Dependencies record references TAREL read from a declaration or parsed from an
expression; they never claim that two expressions are equivalent or that a value was computed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, NoReturn

from tarel.metric_semantics import AggregationRule, MetricSemanticsFailure
from tarel.semantics.errors import SemanticFailure

DEPENDENCY_KINDS = ("field", "metric", "column", "unknown")
DEPENDENCY_EVIDENCE = ("declared", "parsed")
BINDING_EVIDENCE = ("exact", "normalized", "override")
CARDINALITIES = ("many_to_one", "one_to_one", "one_to_many", "many_to_many")
METRIC_KINDS = (
    "measure",
    "simple",
    "ratio",
    "derived",
    "cumulative",
    "conversion",
    "calculated",
)
DIAGNOSTIC_LEVELS = ("error", "info", "warning")


@dataclass(frozen=True, slots=True)
class SemanticExpression:
    dialect: str
    expression: str

    def to_dict(self) -> dict[str, object]:
        return {"dialect": self.dialect, "expression": self.expression}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticExpression:
        return cls(
            dialect=required_string(data, "dialect"),
            expression=required_string(data, "expression"),
        )


@dataclass(frozen=True, slots=True)
class SemanticDependency:
    """One input of a field or metric.

    ``target_id`` resolves the reference inside the same import; ``graph_node_id`` resolves a
    column reference to a bound graph field. References to other imports stay unresolved here and
    are matched by name only when an impact analysis asks for it."""

    kind: str
    reference: str
    evidence: str
    target_id: str | None = None
    graph_node_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "evidence": self.evidence,
            "graph_node_id": self.graph_node_id,
            "kind": self.kind,
            "reference": self.reference,
            "target_id": self.target_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticDependency:
        return cls(
            kind=required_string(data, "kind"),
            reference=required_string(data, "reference"),
            evidence=required_string(data, "evidence"),
            target_id=optional_string(data.get("target_id"), "target_id"),
            graph_node_id=optional_string(data.get("graph_node_id"), "graph_node_id"),
        )


@dataclass(frozen=True, slots=True)
class SemanticField:
    id: str
    name: str
    source_reference: str
    description: str | None = None
    synonyms: tuple[str, ...] = ()
    data_type: str | None = None
    is_time: bool | None = None
    expressions: tuple[SemanticExpression, ...] = ()
    graph_node_id: str | None = None
    label: str | None = None
    default_aggregation: str | None = None
    dependencies: tuple[SemanticDependency, ...] = ()
    binding_evidence: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "binding_evidence": self.binding_evidence,
            "data_type": self.data_type,
            "default_aggregation": self.default_aggregation,
            "dependencies": [item.to_dict() for item in self.dependencies],
            "description": self.description,
            "expressions": [item.to_dict() for item in self.expressions],
            "graph_node_id": self.graph_node_id,
            "id": self.id,
            "is_time": self.is_time,
            "label": self.label,
            "name": self.name,
            "source_reference": self.source_reference,
            "synonyms": list(self.synonyms),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticField:
        return cls(
            id=required_string(data, "id"),
            name=required_string(data, "name"),
            source_reference=required_string(data, "source_reference"),
            description=optional_string(data.get("description"), "description"),
            synonyms=string_tuple(data.get("synonyms", []), "synonyms"),
            data_type=optional_string(data.get("data_type"), "data_type"),
            is_time=optional_bool(data.get("is_time"), "is_time"),
            expressions=_expressions(data),
            graph_node_id=optional_string(data.get("graph_node_id"), "graph_node_id"),
            label=optional_string(data.get("label"), "label"),
            default_aggregation=optional_string(
                data.get("default_aggregation"),
                "default_aggregation",
            ),
            dependencies=_dependencies(data),
            binding_evidence=optional_string(data.get("binding_evidence"), "binding_evidence"),
        )


@dataclass(frozen=True, slots=True)
class SemanticDataset:
    id: str
    name: str
    source_reference: str
    source: str
    fields: tuple[SemanticField, ...]
    description: str | None = None
    synonyms: tuple[str, ...] = ()
    primary_key: tuple[str, ...] = ()
    graph_node_id: str | None = None
    label: str | None = None
    binding_evidence: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "binding_evidence": self.binding_evidence,
            "description": self.description,
            "fields": [item.to_dict() for item in self.fields],
            "graph_node_id": self.graph_node_id,
            "id": self.id,
            "label": self.label,
            "name": self.name,
            "primary_key": list(self.primary_key),
            "source": self.source,
            "source_reference": self.source_reference,
            "synonyms": list(self.synonyms),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticDataset:
        return cls(
            id=required_string(data, "id"),
            name=required_string(data, "name"),
            source_reference=required_string(data, "source_reference"),
            source=required_string(data, "source"),
            fields=tuple(
                SemanticField.from_dict(item)
                for item in object_list(data.get("fields", []), "fields")
            ),
            description=optional_string(data.get("description"), "description"),
            synonyms=string_tuple(data.get("synonyms", []), "synonyms"),
            primary_key=string_tuple(data.get("primary_key", []), "primary_key"),
            graph_node_id=optional_string(data.get("graph_node_id"), "graph_node_id"),
            label=optional_string(data.get("label"), "label"),
            binding_evidence=optional_string(data.get("binding_evidence"), "binding_evidence"),
        )


@dataclass(frozen=True, slots=True)
class SemanticMetric:
    """A declared metric or measure. ``source_aggregation`` keeps the declared token verbatim;
    ``aggregation`` is the shared rule when that token maps onto the TAREL vocabulary."""

    id: str
    name: str
    source_reference: str
    description: str | None = None
    synonyms: tuple[str, ...] = ()
    data_type: str | None = None
    expressions: tuple[SemanticExpression, ...] = ()
    label: str | None = None
    dataset: str | None = None
    kind: str | None = None
    source_aggregation: str | None = None
    aggregation: AggregationRule | None = None
    filters: tuple[str, ...] = ()
    time_dimension: str | None = None
    dependencies: tuple[SemanticDependency, ...] = ()
    grain: str | None = None
    unit: str | None = None
    owner: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "aggregation": self.aggregation.to_dict() if self.aggregation else None,
            "data_type": self.data_type,
            "dataset": self.dataset,
            "dependencies": [item.to_dict() for item in self.dependencies],
            "description": self.description,
            "expressions": [item.to_dict() for item in self.expressions],
            "filters": list(self.filters),
            "grain": self.grain,
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "name": self.name,
            "owner": self.owner,
            "source_aggregation": self.source_aggregation,
            "source_reference": self.source_reference,
            "synonyms": list(self.synonyms),
            "time_dimension": self.time_dimension,
            "unit": self.unit,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticMetric:
        raw_rule = data.get("aggregation")
        try:
            rule = AggregationRule.from_dict(raw_rule) if raw_rule is not None else None
        except MetricSemanticsFailure as exc:
            raise SemanticFailure("invalid_semantic_import", str(exc)) from exc
        return cls(
            id=required_string(data, "id"),
            name=required_string(data, "name"),
            source_reference=required_string(data, "source_reference"),
            description=optional_string(data.get("description"), "description"),
            synonyms=string_tuple(data.get("synonyms", []), "synonyms"),
            data_type=optional_string(data.get("data_type"), "data_type"),
            expressions=_expressions(data),
            label=optional_string(data.get("label"), "label"),
            dataset=optional_string(data.get("dataset"), "dataset"),
            kind=optional_string(data.get("kind"), "kind"),
            source_aggregation=optional_string(
                data.get("source_aggregation"),
                "source_aggregation",
            ),
            aggregation=rule,
            filters=string_tuple(data.get("filters", []), "filters"),
            time_dimension=optional_string(data.get("time_dimension"), "time_dimension"),
            dependencies=_dependencies(data),
            grain=optional_string(data.get("grain"), "grain"),
            unit=optional_string(data.get("unit"), "unit"),
            owner=optional_string(data.get("owner"), "owner"),
        )


@dataclass(frozen=True, slots=True)
class SemanticRelationship:
    id: str
    name: str
    source_reference: str
    from_dataset: str
    to_dataset: str
    from_fields: tuple[str, ...]
    to_fields: tuple[str, ...]
    description: str | None = None
    synonyms: tuple[str, ...] = ()
    graph_edge_id: str | None = None
    cardinality: str | None = None
    binding_evidence: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "binding_evidence": self.binding_evidence,
            "cardinality": self.cardinality,
            "description": self.description,
            "from_dataset": self.from_dataset,
            "from_fields": list(self.from_fields),
            "graph_edge_id": self.graph_edge_id,
            "id": self.id,
            "name": self.name,
            "source_reference": self.source_reference,
            "synonyms": list(self.synonyms),
            "to_dataset": self.to_dataset,
            "to_fields": list(self.to_fields),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticRelationship:
        return cls(
            id=required_string(data, "id"),
            name=required_string(data, "name"),
            source_reference=required_string(data, "source_reference"),
            from_dataset=required_string(data, "from_dataset"),
            to_dataset=required_string(data, "to_dataset"),
            from_fields=string_tuple(data.get("from_fields"), "from_fields"),
            to_fields=string_tuple(data.get("to_fields"), "to_fields"),
            description=optional_string(data.get("description"), "description"),
            synonyms=string_tuple(data.get("synonyms", []), "synonyms"),
            graph_edge_id=optional_string(data.get("graph_edge_id"), "graph_edge_id"),
            cardinality=optional_string(data.get("cardinality"), "cardinality"),
            binding_evidence=optional_string(data.get("binding_evidence"), "binding_evidence"),
        )


@dataclass(frozen=True, slots=True)
class SemanticModel:
    id: str
    name: str
    source_reference: str
    datasets: tuple[SemanticDataset, ...]
    relationships: tuple[SemanticRelationship, ...]
    metrics: tuple[SemanticMetric, ...]
    description: str | None = None
    synonyms: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "datasets": [item.to_dict() for item in self.datasets],
            "description": self.description,
            "id": self.id,
            "metrics": [item.to_dict() for item in self.metrics],
            "name": self.name,
            "relationships": [item.to_dict() for item in self.relationships],
            "source_reference": self.source_reference,
            "synonyms": list(self.synonyms),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticModel:
        return cls(
            id=required_string(data, "id"),
            name=required_string(data, "name"),
            source_reference=required_string(data, "source_reference"),
            datasets=tuple(
                SemanticDataset.from_dict(item)
                for item in object_list(data.get("datasets", []), "datasets")
            ),
            relationships=tuple(
                SemanticRelationship.from_dict(item)
                for item in object_list(data.get("relationships", []), "relationships")
            ),
            metrics=tuple(
                SemanticMetric.from_dict(item)
                for item in object_list(data.get("metrics", []), "metrics")
            ),
            description=optional_string(data.get("description"), "description"),
            synonyms=string_tuple(data.get("synonyms", []), "synonyms"),
        )


@dataclass(frozen=True, slots=True)
class SemanticDiagnostic:
    """A reader or binder observation. ``candidates`` lists graph IDs of an ambiguous match."""

    level: str
    code: str
    message: str
    source_reference: str
    candidates: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "code": self.code,
            "level": self.level,
            "message": self.message,
            "source_reference": self.source_reference,
        }
        if self.candidates:
            payload["candidates"] = list(self.candidates)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticDiagnostic:
        return cls(
            level=required_string(data, "level"),
            code=required_string(data, "code"),
            message=required_string(data, "message"),
            source_reference=required_string(data, "source_reference"),
            candidates=string_tuple(data.get("candidates", []), "candidates"),
        )


SemanticTarget = (
    SemanticModel | SemanticDataset | SemanticField | SemanticMetric | SemanticRelationship
)


def model_targets(models: tuple[SemanticModel, ...]) -> tuple[tuple[str, SemanticTarget], ...]:
    """Every editable element with its kind, in document order."""
    targets: list[tuple[str, SemanticTarget]] = []
    for model in models:
        targets.append(("model", model))
        for dataset in model.datasets:
            targets.append(("dataset", dataset))
            targets.extend(("field", field) for field in dataset.fields)
        targets.extend(("metric", metric) for metric in model.metrics)
        targets.extend(("relationship", item) for item in model.relationships)
    return tuple(targets)


def target_label(target: SemanticTarget) -> str | None:
    return getattr(target, "label", None)


def validate_model_elements(models: tuple[SemanticModel, ...]) -> dict[str, SemanticTarget]:
    """Check vocabularies and identity; returns the targets by ID."""
    targets: dict[str, SemanticTarget] = {}
    for _kind, target in model_targets(models):
        if target.id in targets:
            _invalid(f"Semantic import contains a duplicate target ID: {target.id}")
        validate_strings(target.synonyms, "synonyms")
        targets[target.id] = target
        if isinstance(target, SemanticField):
            _validate_expressions(target.expressions, target.source_reference)
            _validate_dependencies(target.dependencies, target.source_reference)
            _vocabulary(target.binding_evidence, BINDING_EVIDENCE, "binding evidence")
        elif isinstance(target, SemanticDataset):
            _vocabulary(target.binding_evidence, BINDING_EVIDENCE, "binding evidence")
        elif isinstance(target, SemanticMetric):
            _validate_expressions(target.expressions, target.source_reference)
            _validate_dependencies(target.dependencies, target.source_reference)
            _vocabulary(target.kind, METRIC_KINDS, "metric kind")
            validate_strings(target.filters, "filters")
        elif isinstance(target, SemanticRelationship):
            if not target.from_fields or len(target.from_fields) != len(target.to_fields):
                _invalid(f"Relationship fields do not align: {target.source_reference}")
            _vocabulary(target.cardinality, CARDINALITIES, "cardinality")
            _vocabulary(target.binding_evidence, BINDING_EVIDENCE, "binding evidence")
    return targets


def _validate_expressions(
    expressions: tuple[SemanticExpression, ...],
    source_reference: str,
) -> None:
    dialects = [item.dialect.casefold() for item in expressions]
    if len(dialects) != len(set(dialects)):
        _invalid(f"Semantic expressions repeat a dialect: {source_reference}")


def _validate_dependencies(
    dependencies: tuple[SemanticDependency, ...],
    source_reference: str,
) -> None:
    seen: set[tuple[str, str]] = set()
    for item in dependencies:
        _vocabulary(item.kind, DEPENDENCY_KINDS, "dependency kind")
        _vocabulary(item.evidence, DEPENDENCY_EVIDENCE, "dependency evidence")
        key = (item.kind, item.reference)
        if key in seen:
            _invalid(f"Semantic dependencies repeat a reference: {source_reference}")
        seen.add(key)


def _vocabulary(value: str | None, allowed: tuple[str, ...], label: str) -> None:
    if value is not None and value not in allowed:
        _invalid(f"Unsupported semantic {label}: {value}")


def _expressions(data: dict[str, Any]) -> tuple[SemanticExpression, ...]:
    return tuple(
        SemanticExpression.from_dict(item)
        for item in object_list(data.get("expressions", []), "expressions")
    )


def _dependencies(data: dict[str, Any]) -> tuple[SemanticDependency, ...]:
    return tuple(
        SemanticDependency.from_dict(item)
        for item in object_list(data.get("dependencies", []), "dependencies")
    )


def validate_strings(values: tuple[str, ...], label: str) -> None:
    if any(not item.strip() for item in values) or len(values) != len(set(values)):
        _invalid(f"Semantic {label} must be unique non-empty strings.")


def required_string(data: dict[str, Any], key: str, *, strip: bool = True) -> str:
    value = data.get(key)
    if not isinstance(value, str) or (strip and not value.strip()) or (not strip and not value):
        _invalid(f"Semantic import field must be a string: {key}")
    return value.strip() if strip else value


def optional_string(value: Any, key: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _invalid(f"Semantic import field must be null or a string: {key}")
    return value.strip() or None


def string_tuple(value: Any, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        _invalid(f"Semantic import field must be a string array: {key}")
    result = tuple(item.strip() for item in value)
    validate_strings(result, key)
    return result


def object_list(value: Any, key: str) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        _invalid(f"Semantic import field must be an object array: {key}")
    return tuple(value)


def optional_bool(value: Any, key: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        _invalid(f"Semantic import field must be null or boolean: {key}")
    return value


def _invalid(message: str) -> NoReturn:
    raise SemanticFailure("invalid_semantic_import", message)
