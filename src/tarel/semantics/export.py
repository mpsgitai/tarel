"""Export one normalized import into another semantic format, with an explicit loss report.

An export is a review artifact, never a second source of truth. Expressions are carried over as
written; the only rewrites are mechanical ones the target format requires and the loss report
names: a declared aggregation over one expression becomes ``AGG(expression)`` (or splits back
into aggregation and expression), and ``${CUBE}.``/``{TABLE}.`` self-references become plain
column references. Anything the target cannot hold is listed in ``losses``; nothing is dropped
silently and no expression is translated between dialects.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tarel.semantics.aggregation import aggregation_rule
from tarel.semantics.contracts import SemanticImportDocument, effective_documentation
from tarel.semantics.dependencies import metric_local_name, sole_column
from tarel.semantics.errors import SemanticFailure
from tarel.semantics.model import (
    SemanticDataset,
    SemanticExpression,
    SemanticField,
    SemanticMetric,
    SemanticModel,
    SemanticRelationship,
)

EXPORT_FORMATS = ("apache-ossie", "cube", "snowflake")
OSSIE_VERSION = "0.3.0.dev0"

# Dialects whose text is SQL over the dataset's columns. Everything else (DAX, MDX, Malloy,
# MetricFlow type parameters, free text) is opaque to the SQL-based targets.
_SQL_DIALECTS = frozenset(
    {
        "ansi_sql",
        "column",
        "cube-sql",
        "lookml-sql",
        "metricflow-sql",
        "sml",
        "snowflake-sql",
        "sql",
        "tabular-source-column",
    }
)
_SELF_REFERENCE = re.compile(r"\$?\{(?:CUBE|TABLE)\}\s*\.\s*")
_TEMPLATE = re.compile(r"\$?\{[^}]*\}")
_AGGREGATE = re.compile(r"^\s*(SUM|AVG|MIN|MAX|COUNT)\s*\(\s*(DISTINCT\s+)?(.*)\)\s*$", re.I | re.S)
_AGGREGATIONS = {"AVG", "COUNT", "COUNT_DISTINCT", "MAX", "MIN", "SUM"}
_OSSIE_TYPES = {
    "bigint": "Integer",
    "bool": "Boolean",
    "boolean": "Boolean",
    "date": "Date",
    "datetime": "DateTime",
    "decimal": "Decimal",
    "double": "Float",
    "float": "Float",
    "int": "Integer",
    "int64": "Integer",
    "integer": "Integer",
    "long": "Integer",
    "number": "Decimal",
    "numeric": "Decimal",
    "smallint": "Integer",
    "string": "String",
    "text": "String",
    "time": "DateTime",
    "timestamp": "DateTime",
    "varchar": "String",
}
_OSSIE_CARDINALITY = {
    "many_to_one": "ManyToOne",
    "one_to_many": "OneToMany",
    "one_to_one": "OneToOne",
}


@dataclass(frozen=True, slots=True)
class ExportLoss:
    target_id: str
    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "target_id": self.target_id}


@dataclass(frozen=True, slots=True)
class SemanticExport:
    format_name: str
    import_name: str
    import_revision: str
    files: tuple[tuple[str, str], ...]
    losses: tuple[ExportLoss, ...]

    def to_dict(self, *, include_content: bool = False) -> dict[str, object]:
        return {
            "files": [
                {"path": path, **({"content": content} if include_content else {})}
                for path, content in self.files
            ],
            "format_name": self.format_name,
            "import_name": self.import_name,
            "import_revision": self.import_revision,
            "losses": [item.to_dict() for item in self.losses],
        }


def export_semantic_document(
    document: SemanticImportDocument,
    format_name: str,
) -> SemanticExport:
    if format_name not in EXPORT_FORMATS:
        raise SemanticFailure(
            "unsupported_semantic_export",
            f"Export supports: {', '.join(EXPORT_FORMATS)}.",
        )
    writer = _Exporter(document)
    files: list[tuple[str, str]] = []
    stems: set[str] = set()
    for model in document.models:
        # Distinct model names can share a file stem; a suffix keeps every model in the export.
        stem = base = _file_stem(model.name)
        counter = 2
        while stem.casefold() in stems:
            stem, counter = f"{base}-{counter}", counter + 1
        stems.add(stem.casefold())
        if format_name == "apache-ossie":
            files.append((f"{stem}.ossie.yaml", _dump(writer.ossie(model))))
        elif format_name == "cube":
            files.append((f"{stem}.cube.yaml", _dump(writer.cube(model))))
        else:
            files.append((f"{stem}.semantic-view.yaml", _dump(writer.snowflake(model))))
    return SemanticExport(
        format_name=format_name,
        import_name=document.name,
        import_revision=document.revision,
        files=tuple(files),
        losses=tuple(writer.losses),
    )


class _Exporter:
    def __init__(self, document: SemanticImportDocument) -> None:
        self.values = effective_documentation(document)
        self.losses: list[ExportLoss] = []

    def lose(self, target_id: str, code: str, message: str) -> None:
        self.losses.append(ExportLoss(target_id, code, message))

    def docs(self, target_id: str, payload: dict[str, object], *, synonyms_key: str | None) -> None:
        label, description, synonyms = self.values[target_id]
        if label:
            payload["label"] = label
        if description:
            payload["description"] = description
        if synonyms and synonyms_key == "ai_context":
            payload["ai_context"] = {"synonyms": list(synonyms)}
        elif synonyms and synonyms_key:
            payload[synonyms_key] = list(synonyms)
        elif synonyms:
            self.lose(target_id, "synonyms_not_supported", "The target format has no synonyms.")

    # Apache Ossie 0.3, flat layout -------------------------------------------------------

    def ossie(self, model: SemanticModel) -> dict[str, object]:
        root: dict[str, object] = {"version": OSSIE_VERSION, "name": model.name}
        _label, description, synonyms = self.values[model.id]
        if description:
            root["description"] = description
        if synonyms:
            root["ai_context"] = {"synonyms": list(synonyms)}
        scoped: dict[str, list[dict[str, object]]] = {item.name: [] for item in model.datasets}
        unscoped: list[dict[str, object]] = []
        for metric in model.metrics:
            payload = self.ossie_metric(metric, scoped=metric.dataset in scoped)
            if payload is None:
                continue
            if metric.dataset in scoped:
                scoped[str(metric.dataset)].append(payload)
            else:
                unscoped.append(payload)
        root["datasets"] = [self.ossie_dataset(item, scoped[item.name]) for item in model.datasets]
        relationships = [self.ossie_relationship(item) for item in model.relationships]
        if any(relationships):
            root["relationships"] = [item for item in relationships if item]
        if unscoped:
            root["metrics"] = unscoped
        return root

    def ossie_dataset(
        self,
        dataset: SemanticDataset,
        metrics: list[dict[str, object]],
    ) -> dict[str, object]:
        payload: dict[str, object] = {"name": dataset.name, "source": dataset.source}
        if dataset.primary_key:
            payload["primary_key"] = list(dataset.primary_key)
        self.docs(dataset.id, payload, synonyms_key="ai_context")
        payload.pop("label", None)
        payload["fields"] = [self.ossie_field(item) for item in dataset.fields]
        if metrics:
            payload["metrics"] = metrics
        return payload

    def ossie_field(self, field: SemanticField) -> dict[str, object]:
        payload: dict[str, object] = {
            "name": field.name,
            "expression": self.ossie_expression(field.id, field.expressions, field.name),
        }
        if field.is_time:
            payload["dimension"] = {"is_time": True}
        self.docs(field.id, payload, synonyms_key="ai_context")
        datatype = _OSSIE_TYPES.get(_base_type(field.data_type))
        if datatype:
            payload["datatype"] = datatype
        elif field.data_type:
            self.lose(field.id, "datatype_not_mapped", f"Type {field.data_type} has no Ossie type.")
        if field.default_aggregation:
            aggregation = field.default_aggregation.casefold()
            if aggregation in {"sum", "avg", "min", "max", "count", "count_distinct", "none"}:
                payload["extended_metadata"] = {"default_aggregation": aggregation}
        return payload

    def ossie_metric(self, metric: SemanticMetric, *, scoped: bool) -> dict[str, object] | None:
        expression = self.aggregate_sql(metric)
        payload: dict[str, object] = {"name": metric_local_name(metric) if scoped else metric.name}
        if expression is not None:
            payload["expression"] = {"sql": expression}
        elif metric.expressions:
            payload["expression"] = {
                "nonportable_dialects": [
                    {"dialect": item.dialect.upper(), "expression": item.expression}
                    for item in metric.expressions
                ]
            }
            self.lose(
                metric.id,
                "expression_not_portable",
                "Kept as an opaque nonportable dialect; no portable SQL form exists.",
            )
        else:
            self.lose(metric.id, "metric_without_expression", "The metric has no expression.")
            return None
        if metric.filters:
            self.lose(metric.id, "filters_not_supported", "Ossie metrics carry no filters.")
        self.docs(metric.id, payload, synonyms_key="ai_context")
        if "label" in payload:
            payload["display_name"] = payload.pop("label")
        return payload

    def ossie_relationship(self, relationship: SemanticRelationship) -> dict[str, object] | None:
        if not relationship.from_fields or not relationship.to_fields:
            self.lose(relationship.id, "relationship_without_columns", "No join columns.")
            return None
        payload: dict[str, object] = {
            "name": relationship.name,
            "from": relationship.from_dataset,
            "to": relationship.to_dataset,
            "from_columns": list(relationship.from_fields),
            "to_columns": list(relationship.to_fields),
        }
        cardinality = _OSSIE_CARDINALITY.get(relationship.cardinality or "")
        if cardinality:
            payload["cardinality"] = cardinality
        elif relationship.cardinality:
            self.lose(relationship.id, "cardinality_not_supported", relationship.cardinality)
        _label, _description, synonyms = self.values[relationship.id]
        if synonyms:
            payload["ai_context"] = {"synonyms": list(synonyms)}
        return payload

    def ossie_expression(
        self,
        target_id: str,
        expressions: tuple[SemanticExpression, ...],
        fallback: str,
    ) -> dict[str, object]:
        sql = self.plain_sql(target_id, expressions)
        if sql is not None:
            return {"sql": sql}
        if expressions:
            self.lose(target_id, "expression_not_portable", "Kept as an opaque dialect.")
            return {
                "nonportable_dialects": [
                    {"dialect": item.dialect.upper(), "expression": item.expression}
                    for item in expressions
                ]
            }
        self.lose(target_id, "expression_missing", "No expression; the field name is used.")
        return {"sql": fallback}

    # Cube --------------------------------------------------------------------------------

    def cube(self, model: SemanticModel) -> dict[str, object]:
        cubes = []
        for dataset in model.datasets:
            # Cube reads a query from ``sql`` and a table reference from ``sql_table``.
            source_key = "sql" if _is_query(dataset.source) else "sql_table"
            cube: dict[str, object] = {
                "name": _identifier(dataset.name),
                source_key: dataset.source,
            }
            self.docs(dataset.id, cube, synonyms_key=None)
            if "label" in cube:
                cube["title"] = cube.pop("label")
            dimensions = [self.cube_dimension(dataset, item) for item in dataset.fields]
            cube["dimensions"] = [item for item in dimensions if item]
            measures = [
                self.cube_measure(metric)
                for metric in model.metrics
                if metric.dataset == dataset.name
            ]
            if any(measures):
                cube["measures"] = [item for item in measures if item]
            joins = [
                self.cube_join(item)
                for item in model.relationships
                if item.from_dataset == dataset.name
            ]
            if any(joins):
                cube["joins"] = [item for item in joins if item]
            cubes.append(cube)
        for metric in model.metrics:
            if metric.dataset is None or metric.dataset not in {
                item.name for item in model.datasets
            }:
                self.lose(metric.id, "metric_without_dataset", "Cube measures belong to one cube.")
        return {"cubes": cubes}

    def cube_dimension(
        self, dataset: SemanticDataset, field: SemanticField
    ) -> dict[str, object] | None:
        sql = self.plain_sql(field.id, field.expressions)
        if sql is None:
            self.lose(field.id, "expression_not_portable", "Cube dimensions need SQL.")
            return None
        payload: dict[str, object] = {"name": _identifier(field.name), "sql": sql}
        payload["type"] = "time" if field.is_time else _cube_type(field.data_type)
        if field.name in dataset.primary_key or (sole_column(sql) or "") in dataset.primary_key:
            payload["primary_key"] = True
        self.docs(field.id, payload, synonyms_key=None)
        if "label" in payload:
            payload["title"] = payload.pop("label")
        return payload

    def cube_measure(self, metric: SemanticMetric) -> dict[str, object] | None:
        split = self.split_measure(metric)
        if split is None:
            self.lose(metric.id, "expression_not_portable", "Cube measures need SQL.")
            return None
        kind, sql = split
        payload: dict[str, object] = {"name": _identifier(metric_local_name(metric)), "type": kind}
        if sql is not None:
            payload["sql"] = sql
        if metric.filters:
            payload["filters"] = [{"sql": item} for item in metric.filters]
        self.docs(metric.id, payload, synonyms_key=None)
        if "label" in payload:
            payload["title"] = payload.pop("label")
        return payload

    def cube_join(self, relationship: SemanticRelationship) -> dict[str, object] | None:
        if not relationship.from_fields or len(relationship.from_fields) != len(
            relationship.to_fields
        ):
            self.lose(relationship.id, "relationship_without_columns", "No join columns.")
            return None
        condition = " AND ".join(
            f"{{CUBE}}.{left} = {{{_identifier(relationship.to_dataset)}}}.{right}"
            for left, right in zip(relationship.from_fields, relationship.to_fields, strict=True)
        )
        payload: dict[str, object] = {
            "name": _identifier(relationship.to_dataset),
            "sql": condition,
        }
        if relationship.cardinality in {"many_to_one", "one_to_many", "one_to_one"}:
            payload["relationship"] = relationship.cardinality
        return payload

    # Snowflake semantic view -------------------------------------------------------------

    def snowflake(self, model: SemanticModel) -> dict[str, object]:
        root: dict[str, object] = {"name": model.name}
        _label, description, _synonyms = self.values[model.id]
        if description:
            root["description"] = description
        tables = []
        for dataset in model.datasets:
            table: dict[str, object] = {"name": dataset.name}
            parts = [item.strip('"') for item in dataset.source.split(".")]
            if _is_query(dataset.source):
                self.lose(
                    dataset.id,
                    "base_table_not_portable",
                    "The source is a query; a Snowflake semantic view needs a base table.",
                )
            elif len(parts) == 3:
                table["base_table"] = {"database": parts[0], "schema": parts[1], "table": parts[2]}
            else:
                table["base_table"] = {"table": parts[-1]}
                self.lose(dataset.id, "base_table_incomplete", "Source has no database.schema.")
            if dataset.primary_key:
                table["primary_key"] = {"columns": list(dataset.primary_key)}
            self.docs(dataset.id, table, synonyms_key="synonyms")
            table.pop("label", None)
            dimensions: list[dict[str, object]] = []
            times: list[dict[str, object]] = []
            for field in dataset.fields:
                sql = self.plain_sql(field.id, field.expressions)
                if sql is None:
                    self.lose(field.id, "expression_not_portable", "Snowflake needs SQL.")
                    continue
                entry: dict[str, object] = {"name": field.name, "expr": sql}
                if field.data_type:
                    entry["data_type"] = field.data_type
                self.docs(field.id, entry, synonyms_key="synonyms")
                entry.pop("label", None)
                (times if field.is_time else dimensions).append(entry)
            if dimensions:
                table["dimensions"] = dimensions
            if times:
                table["time_dimensions"] = times
            metrics = []
            for metric in model.metrics:
                if metric.dataset != dataset.name:
                    continue
                expression = self.aggregate_sql(metric)
                if expression is None:
                    self.lose(metric.id, "expression_not_portable", "Snowflake needs SQL.")
                    continue
                if metric.filters:
                    self.lose(
                        metric.id,
                        "filters_not_supported",
                        "Snowflake metrics carry no filters; the exported metric is unfiltered.",
                    )
                entry = {"name": metric_local_name(metric), "expr": expression}
                self.docs(metric.id, entry, synonyms_key="synonyms")
                entry.pop("label", None)
                metrics.append(entry)
            if metrics:
                table["metrics"] = metrics
            tables.append(table)
        root["tables"] = tables
        relationships = []
        for relationship in model.relationships:
            if not relationship.from_fields or len(relationship.from_fields) != len(
                relationship.to_fields
            ):
                self.lose(relationship.id, "relationship_without_columns", "No join columns.")
                continue
            if relationship.cardinality not in {"many_to_one", "one_to_one"}:
                self.lose(
                    relationship.id,
                    "cardinality_not_supported",
                    "Snowflake relationships are many_to_one or one_to_one.",
                )
                continue
            relationships.append(
                {
                    "name": relationship.name,
                    "left_table": relationship.from_dataset,
                    "right_table": relationship.to_dataset,
                    "relationship_columns": [
                        {"left_column": left, "right_column": right}
                        for left, right in zip(
                            relationship.from_fields, relationship.to_fields, strict=True
                        )
                    ],
                    "relationship_type": relationship.cardinality,
                }
            )
        if relationships:
            root["relationships"] = relationships
        for metric in model.metrics:
            if metric.dataset is None:
                self.lose(metric.id, "metric_without_dataset", "Exported metrics need a table.")
        return root

    # Expressions -------------------------------------------------------------------------

    def plain_sql(self, target_id: str, expressions: tuple[SemanticExpression, ...]) -> str | None:
        for item in expressions:
            if item.dialect.casefold() not in _SQL_DIALECTS:
                continue
            text = _SELF_REFERENCE.sub("", item.expression).strip()
            if _TEMPLATE.search(text):
                self.lose(target_id, "expression_has_references", "Template references remain.")
                return None
            if text != item.expression.strip():
                self.lose(target_id, "self_reference_removed", "Self-references became columns.")
            return text
        return None

    def aggregate_sql(self, metric: SemanticMetric) -> str | None:
        """``AGG(expression)`` for a declared aggregation, or the expression if it aggregates."""
        sql = self.plain_sql(metric.id, metric.expressions)
        aggregation, portable = self.measure_aggregation(metric)
        if not portable:
            return None
        if aggregation is None:
            return sql
        if sql is None:
            # Only a measure without any SQL input is a row count; a failed conversion stays None.
            has_sql = any(item.dialect.casefold() in _SQL_DIALECTS for item in metric.expressions)
            return "COUNT(*)" if aggregation == "COUNT" and not has_sql else None
        if _aggregate_parts(sql) is not None:
            return sql
        if aggregation == "COUNT_DISTINCT":
            return f"COUNT(DISTINCT {sql})"
        return f"{aggregation}({sql})"

    def measure_aggregation(self, metric: SemanticMetric) -> tuple[str | None, bool]:
        """``(aggregation, portable)`` of a measure's declared token. A token outside the shared
        vocabulary is a loss: exporting the bare input would silently change the metric."""
        token = metric.source_aggregation
        if metric.kind != "measure" or not token:
            return None, True
        aggregation = _portable_aggregation(token)
        if aggregation is None:
            self.lose(
                metric.id,
                "aggregation_not_portable",
                f"Aggregation {token!r} has no equivalent in the target format.",
            )
            return None, False
        return aggregation, True

    def split_measure(self, metric: SemanticMetric) -> tuple[str, str | None] | None:
        sql = self.plain_sql(metric.id, metric.expressions)
        declared, portable = self.measure_aggregation(metric)
        if not portable:
            return None
        parts = _aggregate_parts(sql) if sql is not None else None
        if declared is not None:
            aggregation = declared.casefold()
            # A reader may already store the aggregate (Cube count: ``COUNT(*)``); unwrap it.
            if parts is not None and parts[0] == aggregation:
                return parts
            return aggregation, sql
        if sql is None:
            return None
        return parts or ("number", sql)


def _portable_aggregation(token: str) -> str | None:
    """The target-neutral aggregation for a declared token, through the shared vocabulary
    (``average`` and ``mean`` are ``AVG``); semi-additive and other tokens have none."""
    rule = aggregation_rule(token)
    if rule is None or rule.time_aggregation is not None:
        return None
    return rule.default_aggregation if rule.default_aggregation in _AGGREGATIONS else None


def _aggregate_parts(sql: str) -> tuple[str, str | None] | None:
    """``(aggregation, input)`` when the whole expression is one aggregate call."""
    match = _AGGREGATE.fullmatch(sql)
    if match is None or not _balanced(match.group(3)):
        return None
    name = match.group(1).casefold()
    if match.group(2):
        name = "count_distinct" if name == "count" else name
    inner = match.group(3).strip()
    return name, None if inner == "*" else inner


def _balanced(text: str) -> bool:
    depth = 0
    for char in text:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth < 0:
            return False
    return depth == 0


def _base_type(value: str | None) -> str:
    return re.split(r"[(\s]", (value or "").strip().casefold(), maxsplit=1)[0]


def _cube_type(value: str | None) -> str:
    base = _base_type(value)
    if base in {"bool", "boolean"}:
        return "boolean"
    if base in {"date", "datetime", "timestamp", "time"}:
        return "time"
    numeric = {"bigint", "decimal", "double", "float", "int", "int64", "integer", "long"}
    return "number" if base in numeric | {"number", "numeric", "smallint"} else "string"


def _identifier(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_")
    return cleaned if cleaned and not cleaned[0].isdigit() else f"_{cleaned}"


_QUOTED = re.compile(r'"[^"]*"|`[^`]*`|\[[^\]]*\]')


def _is_query(source: str) -> bool:
    """A source that is SQL rather than a (possibly quoted) table reference."""
    return bool(re.search(r"\s", _QUOTED.sub("x", source.strip())))


def _file_stem(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-") or "model"


def _dump(payload: dict[str, object]) -> str:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - depends on the installed extra
        raise SemanticFailure(
            "semantic_yaml_unavailable",
            "Semantic export requires the semantic extra.",
            hint="Install with `pip install 'tarel[semantic]'`.",
        ) from exc
    return str(yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, width=100))
