"""Reader for Semantic Modeling Language (SML) project YAML.

Datasets keep their table, qualified by the connection's database and schema when the bundle has
the connection object. Metrics keep ``calculation_method`` as the declared aggregation and declare
their ``dataset.column`` input; ``metric_calc`` expressions are MDX whose ``[Measures].[X]``
references become metric dependencies. Model relationships that target a logical dimension become
physical relationships only when the dimension's level attribute names a dataset and key columns.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from tarel.semantics.aggregation import aggregation_rule
from tarel.semantics.dependencies import dependencies, mdx_references
from tarel.semantics.model import (
    SemanticDataset,
    SemanticDependency,
    SemanticDiagnostic,
    SemanticExpression,
    SemanticField,
    SemanticMetric,
    SemanticModel,
    SemanticRelationship,
)
from tarel.semantics.reader_support import (
    ParsedSemantics,
    Strict,
    diagnostic,
    load_bundle_files,
    preserved,
    target_id,
    unknown_keys,
)
from tarel.semantics.source import SemanticSourceBundle, SemanticSourceFile

DIALECT = "sml"
_S = Strict("invalid_sml", "SML")
_INTERPRETED = frozenset(
    {"catalog", "connection", "dataset", "dimension", "metric", "metric_calc", "model"}
)

Artifact = tuple[dict[str, Any], SemanticSourceFile]


def read_sml(
    name: str,
    source: SemanticSourceBundle,
    diagnostics: list[SemanticDiagnostic],
) -> ParsedSemantics:
    by_type: dict[str, list[Artifact]] = {}
    for artifact, item in load_bundle_files(
        source, error_code="invalid_sml", label="SML", diagnostics=diagnostics,
    ):
        object_type = _S.string(artifact, "object_type", item.path)
        by_type.setdefault(object_type, []).append((artifact, item))
    connections = {
        _S.string(artifact, "unique_name", item.path): artifact
        for artifact, item in by_type.get("connection", ())
    }
    datasets = tuple(
        _dataset(artifact, item, connections, diagnostics)
        for artifact, item in by_type.get("dataset", ())
    )
    metrics = tuple(
        _metric(artifact, item, diagnostics)
        for artifact, item in (*by_type.get("metric", ()), *by_type.get("metric_calc", ()))
    )
    dimensions = {
        _S.string(artifact, "unique_name", item.path): artifact
        for artifact, item in by_type.get("dimension", ())
    }
    model_artifacts = tuple(by_type.get("model", ()))
    if not model_artifacts:
        model_artifacts = (({"unique_name": name, "object_type": "model"}, source.files[0]),)
        diagnostic(
            diagnostics,
            "warning",
            "sml_model_synthesized",
            "No SML model object was present; TAREL synthesized an import container.",
            source.files[0].path,
        )
    models = tuple(
        _model(artifact, item, datasets, metrics, dimensions, diagnostics)
        for artifact, item in model_artifacts
    )
    for object_type, values in sorted(by_type.items()):
        if object_type in _INTERPRETED:
            continue
        for _artifact, item in values:
            diagnostic(
                diagnostics,
                "warning",
                "preserved_sml_object",
                f"SML {object_type} objects are preserved but not normalized.",
                item.path,
            )
    if by_type.get("dimension"):
        preserved(
            "/",
            f"{len(by_type['dimension'])} SML dimensions with hierarchies remain source "
            "evidence; only their key level attributes feed relationships.",
            diagnostics,
        )
    catalog = next(iter(by_type.get("catalog", ())), None)
    version = "unspecified"
    if catalog is not None:
        raw = catalog[0].get("version")
        version = str(raw) if raw not in (None, "") else "unspecified"
    return ParsedSemantics(version, models)


def _dataset(
    artifact: dict[str, Any],
    item: SemanticSourceFile,
    connections: dict[str, dict[str, Any]],
    diagnostics: list[SemanticDiagnostic],
) -> SemanticDataset:
    name = _S.string(artifact, "unique_name", item.path)
    dataset_id = target_id("dataset", name)
    columns = _S.object_list(artifact.get("columns", []), f"{item.path}#/columns")
    fields = tuple(
        _field(column, f"{item.path}#/columns/{index}", dataset_id, diagnostics)
        for index, column in enumerate(columns)
    )
    unknown_keys(
        artifact,
        {
            "alternate",
            "columns",
            "connection_id",
            "description",
            "incremental",
            "label",
            "object_type",
            "sql",
            "table",
            "unique_name",
        },
        f"{item.path}#",
        diagnostics,
        "SML",
    )
    table = artifact.get("table")
    if table is None:
        source = _S.string(artifact, "sql", item.path)
        preserved(f"{item.path}#/sql", "SML SQL datasets stay verbatim.", diagnostics)
    else:
        source = _S.text(table, f"{item.path}#/table")
        connection = connections.get(str(artifact.get("connection_id") or ""))
        if connection is not None and "." not in source:
            parts = [
                str(connection[key]).strip()
                for key in ("database", "schema")
                if isinstance(connection.get(key), str) and str(connection[key]).strip()
            ]
            source = ".".join((*parts, source))
    return SemanticDataset(
        id=dataset_id,
        name=name,
        source_reference=item.path,
        source=source,
        fields=fields,
        description=_S.optional_string(artifact.get("description"), item.path),
        label=_S.optional_string(artifact.get("label"), item.path),
    )


def _field(
    column: dict[str, Any],
    reference: str,
    dataset_id: str,
    diagnostics: list[SemanticDiagnostic],
) -> SemanticField:
    name = _S.string(column, "name", reference)
    sql = column.get("sql")
    expressions = [
        SemanticExpression(
            dialect=DIALECT,
            expression=name if sql is None else _S.text(sql, f"{reference}/sql"),
        )
    ]
    raw_dialects = _S.object_list(column.get("dialects", []), f"{reference}/dialects")
    for index, dialect in enumerate(raw_dialects):
        dialect_reference = f"{reference}/dialects/{index}"
        unknown_keys(dialect, {"dialect", "sql"}, dialect_reference, diagnostics, "SML")
        expressions.append(
            SemanticExpression(
                dialect=_S.string(dialect, "dialect", dialect_reference),
                expression=_S.string(dialect, "sql", dialect_reference),
            )
        )
    unknown_keys(
        column,
        {"data_type", "description", "dialects", "name", "sql"},
        reference,
        diagnostics,
        "SML",
    )
    return SemanticField(
        id=f"{dataset_id}/{target_id('field', name)}",
        name=name,
        source_reference=reference,
        description=_S.optional_string(column.get("description"), reference),
        data_type=_S.optional_string(column.get("data_type"), reference),
        is_time=True if column.get("data_type") in {"date", "datetime", "timestamp"} else None,
        expressions=tuple(expressions),
    )


def _metric(
    artifact: dict[str, Any],
    item: SemanticSourceFile,
    diagnostics: list[SemanticDiagnostic],
) -> SemanticMetric:
    name = _S.string(artifact, "unique_name", item.path)
    object_type = artifact.get("object_type")
    method = _S.optional_string(artifact.get("calculation_method"), item.path)
    expression = artifact.get("expression")
    dataset: str | None = None
    found: tuple[SemanticDependency, ...]
    if expression is None:
        dataset = _S.string(artifact, "dataset", item.path)
        column = _S.string(artifact, "column", item.path)
        expression = f"{(method or 'value').upper()}({dataset}.{column})"
        found = dependencies((("unknown", f"{dataset}.{column}"),), evidence="declared")
    else:
        expression = _S.text(expression, f"{item.path}#/expression")
        found = dependencies(mdx_references(expression), evidence="parsed")
    unknown_keys(
        artifact,
        {
            "calculation_method",
            "column",
            "dataset",
            "description",
            "expression",
            "folder",
            "format",
            "is_hidden",
            "label",
            "named_quantiles",
            "object_type",
            "unique_name",
            "unrelated_dimensions_handling",
        },
        f"{item.path}#",
        diagnostics,
        "SML",
    )
    return SemanticMetric(
        id=target_id("metric", name),
        name=name,
        source_reference=item.path,
        description=_S.optional_string(artifact.get("description"), item.path),
        expressions=(
            SemanticExpression(dialect=DIALECT if dataset else "mdx", expression=expression),
        ),
        label=_S.optional_string(artifact.get("label"), item.path),
        dataset=dataset,
        kind="calculated" if object_type == "metric_calc" else "simple",
        source_aggregation=method,
        aggregation=aggregation_rule(method),
        dependencies=found,
    )


def _model(
    artifact: dict[str, Any],
    item: SemanticSourceFile,
    datasets: tuple[SemanticDataset, ...],
    metrics: tuple[SemanticMetric, ...],
    dimensions: dict[str, dict[str, Any]],
    diagnostics: list[SemanticDiagnostic],
) -> SemanticModel:
    name = _S.string(artifact, "unique_name", item.path)
    model_id = target_id("model", name)
    dataset_names = {dataset.name for dataset in datasets}
    relationships: list[SemanticRelationship] = []
    seen: set[str] = set()
    for index, raw in enumerate(
        _S.object_list(artifact.get("relationships", []), f"{item.path}#/relationships")
    ):
        reference = f"{item.path}#/relationships/{index}"
        relationship = _relationship(
            raw, reference, model_id, dataset_names, dimensions, diagnostics,
        )
        if relationship is not None and relationship.name not in seen:
            seen.add(relationship.name)
            relationships.append(relationship)
    listed = _S.object_list(artifact.get("metrics", []), f"{item.path}#/metrics")
    referenced = {
        _S.string(entry, "unique_name", f"{item.path}#/metrics/{index}")
        for index, entry in enumerate(listed)
    }
    missing = referenced - {metric.name for metric in metrics}
    if missing:
        diagnostic(
            diagnostics,
            "warning",
            "sml_metric_definition_missing",
            f"{len(missing)} referenced SML metrics have no definition in the bundle.",
            f"{item.path}#/metrics",
        )
    unknown_keys(
        artifact,
        {
            "aggregates",
            "description",
            "dimensions",
            "include_default_drillthrough",
            "label",
            "metrics",
            "object_type",
            "partitions",
            "perspectives",
            "relationships",
            "unique_name",
            "visible",
        },
        f"{item.path}#",
        diagnostics,
        "SML",
    )
    return SemanticModel(
        id=model_id,
        name=name,
        source_reference=item.path,
        datasets=tuple(_scoped_dataset(dataset, model_id) for dataset in datasets),
        relationships=tuple(relationships),
        metrics=tuple(
            replace(metric, id=f"{model_id}/{metric.id}") for metric in metrics
        ),
        description=_S.optional_string(artifact.get("description"), item.path),
    )


def _relationship(
    raw: dict[str, Any],
    reference: str,
    model_id: str,
    dataset_names: set[str],
    dimensions: dict[str, dict[str, Any]],
    diagnostics: list[SemanticDiagnostic],
) -> SemanticRelationship | None:
    origin = _S.mapping(raw.get("from"), f"{reference}/from")
    destination = _S.mapping(raw.get("to"), f"{reference}/to")
    from_dataset = _S.string(origin, "dataset", f"{reference}/from")
    from_fields = _S.string_list(origin.get("join_columns"), f"{reference}/from/join_columns")
    to_dataset = destination.get("dataset")
    to_fields = _S.string_list(destination.get("join_columns"), f"{reference}/to/join_columns")
    if not isinstance(to_dataset, str) and isinstance(destination.get("dimension"), str):
        to_dataset, to_fields = _dimension_key(
            dimensions.get(str(destination["dimension"])),
            str(destination.get("level") or ""),
        )
    if (
        not isinstance(to_dataset, str)
        or to_dataset not in dataset_names
        or from_dataset not in dataset_names
        or not from_fields
        or len(from_fields) != len(to_fields)
    ):
        preserved(
            reference,
            "SML relationship has no physical dataset target with aligned key columns; "
            "it remains source evidence.",
            diagnostics,
            level="warning",
        )
        return None
    name = _S.string(raw, "unique_name", reference)
    return SemanticRelationship(
        id=f"{model_id}/{target_id('relationship', name)}",
        name=name,
        source_reference=reference,
        from_dataset=from_dataset,
        to_dataset=to_dataset,
        from_fields=from_fields,
        to_fields=to_fields,
        cardinality="many_to_one",
    )


def _dimension_key(
    dimension: dict[str, Any] | None,
    level: str,
) -> tuple[str | None, tuple[str, ...]]:
    if dimension is None:
        return None, ()
    for attribute in _S.object_list(dimension.get("level_attributes", []), "level_attributes"):
        if str(attribute.get("unique_name") or "").strip() == level.strip():
            dataset = attribute.get("dataset")
            keys = _S.string_list(attribute.get("key_columns"), "key_columns")
            return (dataset.strip() if isinstance(dataset, str) else None), keys
    return None, ()


def _scoped_dataset(dataset: SemanticDataset, model_id: str) -> SemanticDataset:
    return replace(
        dataset,
        id=f"{model_id}/{dataset.id}",
        fields=tuple(replace(field, id=f"{model_id}/{field.id}") for field in dataset.fields),
    )
