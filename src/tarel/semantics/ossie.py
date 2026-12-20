"""Apache Ossie reader for the flat 0.3 layout and the legacy ``semantic_model`` layout.

Ossie 0.3 puts one model at the document root (``datasets``, ``relationships``, ``metrics``) and
writes expressions as ``{sql, nonportable_dialects}``. The legacy layout wraps models in a
``semantic_model`` array and writes expressions as ``{dialects: [...]}``. A document that mixes
both layouts is reported as an error instead of being merged silently; a mixed expression form
inside one layout is read and reported as a warning.
"""

from __future__ import annotations

from typing import Any

from tarel.semantics.dependencies import dependencies, sole_column, sql_references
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
    preserved,
    target_id,
)
from tarel.semantics.source import SemanticSourceBundle
from tarel.semantics.structured import load_structured_mapping

PORTABLE_DIALECT = "sql"
_S = Strict("invalid_ossie", "Ossie")
_CARDINALITY = {
    "ManyToOne": "many_to_one",
    "OneToMany": "one_to_many",
    "OneToOne": "one_to_one",
}
_FLAT_ROOT = {
    "$schema",
    "ai_context",
    "datasets",
    "description",
    "metrics",
    "name",
    "nonportable_extensions",
    "relationships",
    "version",
}
_LEGACY_ROOT = {
    "$schema", "description", "name", "ontology", "requires", "semantic_model", "version",
}
_EXTENSIONS = ("nonportable_extensions", "custom_extensions")


def read_ossie(
    name: str,
    source: SemanticSourceBundle,
    diagnostics: list[SemanticDiagnostic],
) -> ParsedSemantics:
    item = source.only_file(format_name="Apache Ossie")
    root = load_structured_mapping(item.content, error_code="invalid_ossie", label="Ossie")
    legacy = "semantic_model" in root
    version = _version(root, legacy, diagnostics)
    flat = "datasets" in root
    reader = _OssieReader(diagnostics, layout="legacy" if legacy else "flat")
    if legacy and flat:
        diagnostic(
            diagnostics,
            "error",
            "ossie_mixed_layout",
            "The document has both a legacy semantic_model array and 0.3 root datasets; "
            "TAREL reads neither part as authoritative.",
            "/",
        )
        return ParsedSemantics(version, ())
    if legacy:
        models = _S.object_list(root.get("semantic_model"), "/semantic_model")
        _S.unique_names(models, "name", "/semantic_model")
        parsed = tuple(
            reader.model(entry, f"/semantic_model/{index}") for index, entry in enumerate(models)
        )
        reader.unknown(root, _LEGACY_ROOT, "/")
        return ParsedSemantics(version, parsed)
    if flat:
        reader.unknown(root, _FLAT_ROOT, "/")
        return ParsedSemantics(version, (reader.model(root, ""),))
    if {"concepts", "ontology", "ontology_mappings"} & set(root):
        diagnostic(
            diagnostics,
            "error",
            "unsupported_ossie_ontology",
            "This reader maps Ossie semantic models; ontology documents are preserved "
            "but not mapped.",
            "/ontology",
        )
        return ParsedSemantics(version, ())
    _S.fail("document requires root datasets (0.3) or a semantic_model array (legacy).")


class _OssieReader:
    def __init__(self, diagnostics: list[SemanticDiagnostic], *, layout: str) -> None:
        self.diagnostics = diagnostics
        self.layout = layout

    def model(self, item: dict[str, Any], reference: str) -> SemanticModel:
        name = _S.string(item, "name", reference or "/")
        model_id = target_id("model", name)
        datasets = _S.object_list(item.get("datasets", []), f"{reference}/datasets")
        _S.unique_names(datasets, "name", f"{reference}/datasets")
        parsed_datasets: list[SemanticDataset] = []
        scoped_metrics: list[SemanticMetric] = []
        for index, entry in enumerate(datasets):
            dataset, metrics = self.dataset(entry, model_id, f"{reference}/datasets/{index}")
            parsed_datasets.append(dataset)
            scoped_metrics.extend(metrics)
        relationships = _S.object_list(
            item.get("relationships", []), f"{reference}/relationships",
        )
        _S.unique_names(relationships, "name", f"{reference}/relationships")
        parsed_relationships = tuple(
            self.relationship(entry, model_id, f"{reference}/relationships/{index}")
            for index, entry in enumerate(relationships)
        )
        known = {dataset.name for dataset in parsed_datasets}
        for relationship in parsed_relationships:
            missing = {relationship.from_dataset, relationship.to_dataset} - known
            if missing:
                diagnostic(
                    self.diagnostics,
                    "error",
                    "unknown_relationship_dataset",
                    "Relationship references an unknown dataset: " + ", ".join(sorted(missing)),
                    relationship.source_reference,
                )
        metric_items = _S.object_list(item.get("metrics", []), f"{reference}/metrics")
        _S.unique_names(metric_items, "name", f"{reference}/metrics")
        model_metrics = [
            self.metric(entry, model_id, f"{reference}/metrics/{index}", dataset=None)
            for index, entry in enumerate(metric_items)
        ]
        self.extensions(item, reference)
        if self.layout == "legacy":
            self.unknown(
                item,
                {
                    "ai_context",
                    "custom_extensions",
                    "datasets",
                    "description",
                    "metrics",
                    "name",
                    "relationships",
                },
                reference,
            )
        return SemanticModel(
            id=model_id,
            name=name,
            source_reference=reference or "/",
            datasets=tuple(parsed_datasets),
            relationships=parsed_relationships,
            metrics=(*scoped_metrics, *model_metrics),
            description=_S.optional_string(item.get("description"), f"{reference}/description"),
            synonyms=self.synonyms(item.get("ai_context"), f"{reference}/ai_context"),
        )

    def dataset(
        self,
        item: dict[str, Any],
        model_id: str,
        reference: str,
    ) -> tuple[SemanticDataset, tuple[SemanticMetric, ...]]:
        name = _S.string(item, "name", reference)
        dataset_id = f"{model_id}/{target_id('dataset', name)}"
        fields = _S.object_list(item.get("fields", []), f"{reference}/fields")
        _S.unique_names(fields, "name", f"{reference}/fields")
        metrics = _S.object_list(item.get("metrics", []), f"{reference}/metrics")
        _S.unique_names(metrics, "name", f"{reference}/metrics")
        if item.get("unique_keys"):
            preserved(
                f"{reference}/unique_keys",
                "Unique keys remain source evidence; TAREL normalizes primary keys only.",
                self.diagnostics,
            )
        self.extensions(item, reference)
        self.unknown(
            item,
            {
                "ai_context",
                "custom_extensions",
                "description",
                "fields",
                "metrics",
                "name",
                "nonportable_extensions",
                "primary_key",
                "source",
                "unique_keys",
            },
            reference,
        )
        dataset = SemanticDataset(
            id=dataset_id,
            name=name,
            source_reference=reference,
            source=self.source(item.get("source"), f"{reference}/source"),
            fields=tuple(
                self.field(entry, dataset_id, f"{reference}/fields/{index}")
                for index, entry in enumerate(fields)
            ),
            description=_S.optional_string(item.get("description"), f"{reference}/description"),
            synonyms=self.synonyms(item.get("ai_context"), f"{reference}/ai_context"),
            primary_key=_S.string_list(item.get("primary_key", []), f"{reference}/primary_key"),
        )
        scoped = tuple(
            self.metric(entry, model_id, f"{reference}/metrics/{index}", dataset=name)
            for index, entry in enumerate(metrics)
        )
        return dataset, scoped

    def source(self, value: object, reference: str) -> str:
        if isinstance(value, dict):
            kind = value.get("kind")
            identifier = _S.string_list(value.get("identifier"), f"{reference}/identifier")
            if kind != "table" or not identifier:
                _S.fail(f"source objects must be tables with an identifier: {reference}")
            return ".".join(identifier)
        return _S.text(value, reference)

    def field(self, item: dict[str, Any], dataset_id: str, reference: str) -> SemanticField:
        name = _S.string(item, "name", reference)
        expressions = self.expressions(item.get("expression"), reference)
        dimension = _S.mapping(item.get("dimension"), f"{reference}/dimension")
        self.unknown(dimension, {"is_time"}, f"{reference}/dimension")
        metadata = _S.mapping(item.get("extended_metadata"), f"{reference}/extended_metadata")
        self.unknown(
            metadata,
            {"default_aggregation", "default_time_granularity", "group_labels", "hidden"},
            f"{reference}/extended_metadata",
        )
        self.extensions(item, reference)
        self.unknown(
            item,
            {
                "ai_context",
                "custom_extensions",
                "datatype",
                "description",
                "dimension",
                "display_name",
                "expression",
                "extended_metadata",
                "label",
                "name",
                "nonportable_extensions",
            },
            reference,
        )
        return SemanticField(
            id=f"{dataset_id}/{target_id('field', name)}",
            name=name,
            source_reference=reference,
            description=_S.optional_string(item.get("description"), f"{reference}/description"),
            synonyms=self.synonyms(item.get("ai_context"), f"{reference}/ai_context"),
            data_type=_S.optional_string(item.get("datatype"), f"{reference}/datatype"),
            is_time=_S.optional_bool(dimension.get("is_time"), f"{reference}/dimension/is_time"),
            expressions=expressions,
            label=_S.optional_string(
                item.get("label") or item.get("display_name"),
                f"{reference}/label",
            ),
            default_aggregation=_S.optional_string(
                metadata.get("default_aggregation"),
                f"{reference}/extended_metadata/default_aggregation",
            ),
            dependencies=_field_dependencies(expressions),
        )

    def metric(
        self,
        item: dict[str, Any],
        model_id: str,
        reference: str,
        *,
        dataset: str | None,
    ) -> SemanticMetric:
        local = _S.string(item, "name", reference)
        name = f"{dataset}.{local}" if dataset else local
        expressions = self.expressions(item.get("expression"), reference)
        metadata = _S.mapping(item.get("extended_metadata"), f"{reference}/extended_metadata")
        self.unknown(
            metadata,
            {"desired_direction", "group_labels", "hidden"},
            f"{reference}/extended_metadata",
        )
        self.extensions(item, reference)
        self.unknown(
            item,
            {
                "ai_context",
                "custom_extensions",
                "datatype",
                "description",
                "display_name",
                "expression",
                "extended_metadata",
                "name",
                "nonportable_extensions",
            },
            reference,
        )
        return SemanticMetric(
            id=f"{model_id}/{target_id('metric', name)}",
            name=name,
            source_reference=reference,
            description=_S.optional_string(item.get("description"), f"{reference}/description"),
            synonyms=self.synonyms(item.get("ai_context"), f"{reference}/ai_context"),
            data_type=_S.optional_string(item.get("datatype"), f"{reference}/datatype"),
            expressions=expressions,
            label=_S.optional_string(item.get("display_name"), f"{reference}/display_name"),
            dataset=dataset,
            dependencies=_expression_dependencies(expressions),
        )

    def relationship(
        self,
        item: dict[str, Any],
        model_id: str,
        reference: str,
    ) -> SemanticRelationship:
        name = _S.string(item, "name", reference)
        cardinality = item.get("cardinality")
        if cardinality is not None and cardinality not in _CARDINALITY:
            _S.fail(f"cardinality is not supported: {reference}/cardinality")
        self.extensions(item, reference)
        self.unknown(
            item,
            {
                "ai_context",
                "cardinality",
                "custom_extensions",
                "description",
                "from",
                "from_columns",
                "name",
                "nonportable_extensions",
                "to",
                "to_columns",
            },
            reference,
        )
        from_fields = _S.string_list(item.get("from_columns"), f"{reference}/from_columns")
        to_fields = _S.string_list(item.get("to_columns"), f"{reference}/to_columns")
        if not from_fields or len(from_fields) != len(to_fields):
            _S.fail(f"relationship columns must align: {reference}")
        return SemanticRelationship(
            id=f"{model_id}/{target_id('relationship', name)}",
            name=name,
            source_reference=reference,
            from_dataset=_S.string(item, "from", reference),
            to_dataset=_S.string(item, "to", reference),
            from_fields=from_fields,
            to_fields=to_fields,
            description=_S.optional_string(item.get("description"), f"{reference}/description"),
            synonyms=self.synonyms(item.get("ai_context"), f"{reference}/ai_context"),
            cardinality=_CARDINALITY.get(str(cardinality)) if cardinality else None,
        )

    def expressions(self, value: object, reference: str) -> tuple[SemanticExpression, ...]:
        if value is None:
            diagnostic(
                self.diagnostics,
                "error",
                "missing_expression",
                "Semantic field or metric has no expression.",
                f"{reference}/expression",
            )
            return ()
        expression = _S.mapping(value, f"{reference}/expression")
        parsed: list[SemanticExpression] = []
        if "sql" in expression:
            if self.layout == "legacy":
                self.mixed(f"{reference}/expression", "0.3 sql expression in a legacy document")
            parsed.append(
                SemanticExpression(
                    dialect=PORTABLE_DIALECT,
                    expression=_S.string(expression, "sql", f"{reference}/expression"),
                )
            )
        legacy = expression.get("dialects")
        if legacy is not None and self.layout == "flat":
            self.mixed(f"{reference}/expression", "legacy dialects list in a 0.3 document")
        for key in ("nonportable_dialects", "dialects"):
            entries = _S.object_list(expression.get(key), f"{reference}/expression/{key}")
            for index, entry in enumerate(entries):
                entry_reference = f"{reference}/expression/{key}/{index}"
                self.unknown(entry, {"dialect", "expression"}, entry_reference)
                parsed.append(
                    SemanticExpression(
                        dialect=_S.string(entry, "dialect", entry_reference),
                        expression=_S.string(entry, "expression", entry_reference),
                    )
                )
        self.unknown(
            expression,
            {"dialects", "nonportable_dialects", "sql"},
            f"{reference}/expression",
        )
        if not parsed:
            diagnostic(
                self.diagnostics,
                "error",
                "missing_expression",
                "Semantic expression has neither sql nor dialects.",
                f"{reference}/expression",
            )
        return tuple(parsed)

    def synonyms(self, value: object, reference: str) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            preserved(
                reference,
                "Textual AI context remains in the exact source snapshot; TAREL never executes it.",
                self.diagnostics,
            )
            return ()
        context = _S.mapping(value, reference)
        for key in ("instructions", "examples"):
            if context.get(key):
                preserved(
                    f"{reference}/{key}",
                    f"AI-context {key} remain source text; TAREL never executes them.",
                    self.diagnostics,
                )
        self.unknown(context, {"examples", "instructions", "synonyms"}, reference)
        return _S.string_list(context.get("synonyms", []), f"{reference}/synonyms")

    def extensions(self, item: dict[str, Any], reference: str) -> None:
        for key in _EXTENSIONS:
            if item.get(key):
                preserved(
                    f"{reference}/{key}",
                    "Ossie vendor extensions remain in the exact source snapshot.",
                    self.diagnostics,
                )

    def mixed(self, reference: str, message: str) -> None:
        diagnostic(
            self.diagnostics,
            "warning",
            "ossie_mixed_expression_form",
            f"Read a {message}; the forms are not part of one Ossie version.",
            reference,
        )

    def unknown(self, value: dict[str, Any], supported: set[str], reference: str) -> None:
        for key in sorted(set(value) - supported):
            diagnostic(
                self.diagnostics,
                "warning",
                "preserved_unknown_construct",
                f"Unsupported Ossie key is preserved in the source snapshot: {key}",
                f"{reference.rstrip('/')}/{key}",
            )


def _version(root: dict[str, Any], legacy: bool, diagnostics: list[SemanticDiagnostic]) -> str:
    if legacy and root.get("version") is None:
        diagnostic(
            diagnostics,
            "warning",
            "ossie_version_missing",
            "Legacy Ossie document declares no version; it is read as the legacy layout.",
            "/version",
        )
        return "legacy-unversioned"
    return _S.string(root, "version", "")


def _portable(expressions: tuple[SemanticExpression, ...]) -> SemanticExpression | None:
    for item in expressions:
        if item.dialect == PORTABLE_DIALECT:
            return item
    return expressions[0] if expressions else None


def _field_dependencies(
    expressions: tuple[SemanticExpression, ...],
) -> tuple[SemanticDependency, ...]:
    expression = _portable(expressions)
    if expression is None or sole_column(expression.expression) is not None:
        return ()
    return dependencies(sql_references(expression.expression), evidence="parsed")


def _expression_dependencies(
    expressions: tuple[SemanticExpression, ...],
) -> tuple[SemanticDependency, ...]:
    expression = _portable(expressions)
    if expression is None:
        return ()
    return dependencies(sql_references(expression.expression), evidence="parsed")
