"""Reader for Snowflake semantic-view / Cortex Analyst semantic-model YAML.

Tables become datasets bound by ``base_table``; dimensions, time dimensions, facts and legacy
measures become fields with their native synonyms; table metrics become dataset-scoped metrics and
model metrics stay model-level. Verified queries, filters, custom instructions and sample values
remain source evidence and are never executed or copied into projections.
"""

from __future__ import annotations

from typing import Any

from tarel.semantics.aggregation import aggregation_rule
from tarel.semantics.dependencies import dependencies, sole_column, sql_references
from tarel.semantics.model import (
    SemanticDataset,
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
    preserved,
    target_id,
    unknown_keys,
)
from tarel.semantics.source import SemanticSourceBundle
from tarel.semantics.structured import load_structured_mapping

DIALECT = "snowflake-sql"
_S = Strict("invalid_snowflake_semantic_model", "Snowflake semantic model")
_FIELD_GROUPS = ("dimensions", "time_dimensions", "facts", "measures")
_FIELD_KEYS = {
    "access_modifier",
    "cortex_search_service",
    "cortex_search_service_name",
    "data_type",
    "default_aggregation",
    "description",
    "expr",
    "is_enum",
    "name",
    "sample_values",
    "synonyms",
    "unique",
}
_CARDINALITY = {"many_to_one": "many_to_one", "one_to_one": "one_to_one"}


def read_snowflake(
    name: str,
    source: SemanticSourceBundle,
    diagnostics: list[SemanticDiagnostic],
) -> ParsedSemantics:
    item = source.only_file(format_name="Snowflake semantic model")
    root = load_structured_mapping(
        item.content,
        error_code="invalid_snowflake_semantic_model",
        label="Snowflake semantic model",
    )
    model_name = _S.string(root, "name", "/")
    model_id = target_id("model", model_name)
    tables = _S.object_list(root.get("tables"), "/tables")
    _S.unique_names(tables, "name", "/tables")
    datasets: list[SemanticDataset] = []
    metrics: list[SemanticMetric] = []
    for index, table in enumerate(tables):
        dataset, table_metrics = _table(table, f"/tables/{index}", model_id, diagnostics)
        datasets.append(dataset)
        metrics.extend(table_metrics)
    relationships = [
        _relationship(entry, f"/relationships/{index}", model_id, diagnostics)
        for index, entry in enumerate(_S.object_list(root.get("relationships"), "/relationships"))
    ]
    for index, entry in enumerate(_S.object_list(root.get("metrics"), "/metrics")):
        metrics.append(_metric(entry, f"/metrics/{index}", model_id, None, diagnostics))
    verified = _S.object_list(root.get("verified_queries"), "/verified_queries")
    if verified:
        preserved(
            "/verified_queries",
            f"{len(verified)} verified queries remain source evidence; TAREL never runs them.",
            diagnostics,
        )
    for key in ("custom_instructions", "module_custom_instructions"):
        if root.get(key):
            preserved(
                f"/{key}",
                "Custom instructions remain source text; TAREL never follows them.",
                diagnostics,
            )
    unknown_keys(
        root,
        {
            "custom_instructions",
            "description",
            "metrics",
            "module_custom_instructions",
            "name",
            "relationships",
            "tables",
            "verified_queries",
        },
        "/",
        diagnostics,
        "Snowflake",
    )
    model = SemanticModel(
        id=model_id,
        name=model_name,
        source_reference="/",
        datasets=tuple(datasets),
        relationships=tuple(relationships),
        metrics=tuple(metrics),
        description=_S.optional_string(root.get("description"), "/description"),
    )
    return ParsedSemantics("semantic-view-yaml", (model,))


def _table(
    table: dict[str, Any],
    reference: str,
    model_id: str,
    diagnostics: list[SemanticDiagnostic],
) -> tuple[SemanticDataset, tuple[SemanticMetric, ...]]:
    name = _S.string(table, "name", reference)
    dataset_id = f"{model_id}/{target_id('dataset', name)}"
    base = _S.mapping(table.get("base_table"), f"{reference}/base_table")
    parts = [
        str(base[key]).strip()
        for key in ("database", "schema", "table")
        if isinstance(base.get(key), str) and str(base[key]).strip()
    ]
    if "table" not in base:
        _S.fail(f"base_table.table is required: {reference}")
    fields: list[SemanticField] = []
    sampled = False
    for group in _FIELD_GROUPS:
        for index, entry in enumerate(_S.object_list(table.get(group), f"{reference}/{group}")):
            entry_reference = f"{reference}/{group}/{index}"
            sampled = sampled or bool(entry.get("sample_values"))
            fields.append(_field(entry, entry_reference, dataset_id, group, diagnostics))
    names = [field.name for field in fields]
    duplicates = sorted({value for value in names if names.count(value) > 1})
    if duplicates:
        _S.fail(f"column names must be unique in {name}: {', '.join(duplicates)}")
    if sampled:
        preserved(
            reference,
            "Sample values stay in the source snapshot and are not copied into projections.",
            diagnostics,
        )
    if table.get("filters"):
        preserved(f"{reference}/filters", "Named filters remain source evidence.", diagnostics)
    primary = _S.mapping(table.get("primary_key"), f"{reference}/primary_key")
    unknown_keys(
        table,
        {
            "base_table",
            "description",
            "dimensions",
            "facts",
            "filters",
            "measures",
            "metrics",
            "name",
            "primary_key",
            "synonyms",
            "time_dimensions",
        },
        reference,
        diagnostics,
        "Snowflake",
    )
    dataset = SemanticDataset(
        id=dataset_id,
        name=name,
        source_reference=reference,
        source=".".join(parts),
        fields=tuple(fields),
        description=_S.optional_string(table.get("description"), f"{reference}/description"),
        synonyms=_S.string_list(table.get("synonyms"), f"{reference}/synonyms"),
        primary_key=_S.string_list(primary.get("columns"), f"{reference}/primary_key/columns"),
    )
    table_metrics = tuple(
        _metric(entry, f"{reference}/metrics/{index}", model_id, name, diagnostics)
        for index, entry in enumerate(_S.object_list(table.get("metrics"), f"{reference}/metrics"))
    )
    return dataset, table_metrics


def _field(
    entry: dict[str, Any],
    reference: str,
    dataset_id: str,
    group: str,
    diagnostics: list[SemanticDiagnostic],
) -> SemanticField:
    name = _S.string(entry, "name", reference)
    expression = _S.text(entry.get("expr", name), f"{reference}/expr")
    unknown_keys(entry, _FIELD_KEYS, reference, diagnostics, "Snowflake")
    return SemanticField(
        id=f"{dataset_id}/{target_id('field', name)}",
        name=name,
        source_reference=reference,
        description=_S.optional_string(entry.get("description"), f"{reference}/description"),
        synonyms=_S.string_list(entry.get("synonyms"), f"{reference}/synonyms"),
        data_type=_S.optional_string(entry.get("data_type"), f"{reference}/data_type"),
        is_time=True if group == "time_dimensions" else None,
        expressions=(SemanticExpression(dialect=DIALECT, expression=expression),),
        default_aggregation=_S.optional_string(
            entry.get("default_aggregation"),
            f"{reference}/default_aggregation",
        ),
        dependencies=(
            ()
            if sole_column(expression) is not None
            else dependencies(sql_references(expression), evidence="parsed")
        ),
    )


def _metric(
    entry: dict[str, Any],
    reference: str,
    model_id: str,
    dataset: str | None,
    diagnostics: list[SemanticDiagnostic],
) -> SemanticMetric:
    local = _S.string(entry, "name", reference)
    name = f"{dataset}.{local}" if dataset else local
    expression = _S.string(entry, "expr", reference)
    unknown_keys(
        entry,
        {"access_modifier", "description", "expr", "name", "synonyms"},
        reference,
        diagnostics,
        "Snowflake",
    )
    head = expression.split("(", 1)[0].strip() if "(" in expression else None
    token = head.casefold() if head and head.isidentifier() else None
    rule = aggregation_rule(token)
    return SemanticMetric(
        id=f"{model_id}/{target_id('metric', name)}",
        name=name,
        source_reference=reference,
        description=_S.optional_string(entry.get("description"), f"{reference}/description"),
        synonyms=_S.string_list(entry.get("synonyms"), f"{reference}/synonyms"),
        expressions=(SemanticExpression(dialect=DIALECT, expression=expression),),
        dataset=dataset,
        source_aggregation=token if rule is not None else None,
        aggregation=rule,
        dependencies=dependencies(sql_references(expression), evidence="parsed"),
    )


def _relationship(
    entry: dict[str, Any],
    reference: str,
    model_id: str,
    diagnostics: list[SemanticDiagnostic],
) -> SemanticRelationship:
    name = _S.string(entry, "name", reference)
    columns = _S.object_list(entry.get("relationship_columns"), f"{reference}/relationship_columns")
    if not columns:
        _S.fail(f"relationship_columns are required: {reference}")
    cardinality = entry.get("relationship_type")
    if cardinality is not None and cardinality not in _CARDINALITY:
        diagnostic(
            diagnostics,
            "warning",
            "snowflake_relationship_type_unknown",
            f"Relationship type is not recognized: {cardinality}",
            f"{reference}/relationship_type",
        )
    unknown_keys(
        entry,
        {
            "join_type",
            "left_table",
            "name",
            "relationship_columns",
            "relationship_type",
            "right_table",
        },
        reference,
        diagnostics,
        "Snowflake",
    )
    return SemanticRelationship(
        id=f"{model_id}/{target_id('relationship', name)}",
        name=name,
        source_reference=reference,
        from_dataset=_S.string(entry, "left_table", reference),
        to_dataset=_S.string(entry, "right_table", reference),
        from_fields=tuple(
            _S.string(item, "left_column", f"{reference}/relationship_columns") for item in columns
        ),
        to_fields=tuple(
            _S.string(item, "right_column", f"{reference}/relationship_columns") for item in columns
        ),
        cardinality=_CARDINALITY.get(str(cardinality)) if cardinality else None,
    )
