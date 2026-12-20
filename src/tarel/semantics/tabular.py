"""Readers for Microsoft tabular models: ``Model.bim`` (TMSL JSON) and a TMDL folder subset.

Tables become datasets. A table binds when a partition names its physical table, either as a
Power Query navigation (``Source{[Schema="dbo",Item="DimDate"]}[Data]``) or as a single-table
``SELECT ... FROM schema.table`` query; other partitions stay opaque. Columns keep their
``sourceColumn`` (or DAX for calculated columns); measures keep DAX verbatim with parsed column and
measure references. Roles and row-level security are reported and never rewritten.
"""

from __future__ import annotations

import json
import re
from typing import Any

from tarel.semantics.aggregation import aggregation_rule
from tarel.semantics.dependencies import dax_references, dependencies
from tarel.semantics.errors import SemanticFailure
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
)
from tarel.semantics.source import SemanticSourceBundle

SOURCE_COLUMN = "tabular-source-column"
DAX = "dax"
_BIM = Strict("invalid_model_bim", "Model.bim")
_TMDL = Strict("invalid_tmdl", "TMDL")
_NAVIGATION = re.compile(r'Schema\s*=\s*"([^"]+)"\s*,\s*Item\s*=\s*"([^"]+)"')
_FROM = re.compile(
    r"\bFROM\s+((?:\[[^\]]+\]|\"[^\"]+\"|[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:\s*\.\s*(?:\[[^\]]+\]|\"[^\"]+\"|[A-Za-z_][A-Za-z0-9_]*))*)\s*(?:AS\s+\w+\s*)?$",
    re.IGNORECASE,
)
_AGGREGATE = re.compile(
    r"^\s*(SUM|AVERAGE|MIN|MAX|COUNT|COUNTA|COUNTROWS|DISTINCTCOUNT)\s*\(", re.IGNORECASE
)
_DAX_TOKENS = {
    "average": "avg",
    "counta": "count",
    "countrows": "count",
    "distinctcount": "count_distinct",
}
_OBJECTS = frozenset(
    {
        "calculationGroup",
        "calculationItem",
        "column",
        "culture",
        "dataSource",
        "database",
        "expression",
        "hierarchy",
        "level",
        "measure",
        "model",
        "partition",
        "perspective",
        "queryGroup",
        "ref",
        "relationship",
        "role",
        "table",
        "tablePermission",
    }
)


def read_model_bim(
    name: str,
    source: SemanticSourceBundle,
    diagnostics: list[SemanticDiagnostic],
) -> ParsedSemantics:
    item = source.only_file(format_name="Model.bim")
    try:
        root = json.loads(item.content.lstrip("\ufeff"))
    except json.JSONDecodeError as exc:
        raise _bim_failure("is not valid JSON.") from exc
    root = _BIM.mapping(root, "/")
    model = _BIM.mapping(root.get("model"), "/model")
    version = str(root.get("compatibilityLevel") or "unspecified")
    return ParsedSemantics(
        f"compatibility-{version}",
        (_tabular_model(name, model, "/model", diagnostics, _BIM),),
    )


def read_tmdl(
    name: str,
    source: SemanticSourceBundle,
    diagnostics: list[SemanticDiagnostic],
) -> ParsedSemantics:
    tables: list[dict[str, Any]] = []
    relationships: list[dict[str, Any]] = []
    roles: list[dict[str, Any]] = []
    for item in source.files:
        for node in _parse_tmdl(item.content, item.path):
            if node["kind"] == "table":
                tables.append(_tmdl_table(node))
            elif node["kind"] == "relationship":
                relationships.append(_tmdl_relationship(node))
            elif node["kind"] == "role":
                roles.append({"name": node["name"]})
            elif node["kind"] in {"column", "measure", "partition", "hierarchy"}:
                diagnostic(
                    diagnostics,
                    "warning",
                    "tmdl_object_outside_table",
                    f"TMDL {node['kind']} {node['name']} is not indented under a table, so it "
                    "is not read; check the file's indentation.",
                    node["reference"],
                )
            elif node["kind"] not in {"model", "database", "culture", "expression", "ref"}:
                preserved(
                    node["reference"], f"TMDL {node['kind']} remains source evidence.", diagnostics
                )
    model = {"tables": tables, "relationships": relationships, "roles": roles}
    return ParsedSemantics("tmdl", (_tabular_model(name, model, "/", diagnostics, _TMDL),))


def _tabular_model(
    name: str,
    model: dict[str, Any],
    reference: str,
    diagnostics: list[SemanticDiagnostic],
    strict: Strict,
) -> SemanticModel:
    model_id = target_id("model", name)
    tables = strict.object_list(model.get("tables"), f"{reference}/tables")
    datasets: list[SemanticDataset] = []
    metrics: list[SemanticMetric] = []
    for index, table in enumerate(tables):
        table_reference = table.get("_reference") or f"{reference}/tables/{index}"
        dataset, measures = _table(table, str(table_reference), model_id, diagnostics, strict)
        datasets.append(dataset)
        metrics.extend(measures)
    relationships = []
    for index, raw in enumerate(
        strict.object_list(model.get("relationships"), f"{reference}/relationships")
    ):
        relationship_reference = str(raw.get("_reference") or f"{reference}/relationships/{index}")
        relationships.append(
            _relationship(raw, relationship_reference, model_id, diagnostics, strict)
        )
    roles = strict.object_list(model.get("roles"), f"{reference}/roles")
    if roles:
        diagnostic(
            diagnostics,
            "warning",
            "tabular_roles_preserved",
            f"{len(roles)} roles (row-level security) remain source evidence; TAREL never "
            "writes or relaxes them.",
            f"{reference}/roles",
        )
    for key in ("dataSources", "perspectives", "cultures", "expressions", "annotations"):
        if model.get(key):
            preserved(f"{reference}/{key}", f"Tabular {key} remain source evidence.", diagnostics)
    return SemanticModel(
        id=model_id,
        name=name,
        source_reference=reference,
        datasets=tuple(datasets),
        relationships=tuple(relationships),
        metrics=tuple(metrics),
        description=strict.optional_string(model.get("description"), f"{reference}/description"),
    )


def _table(
    table: dict[str, Any],
    reference: str,
    model_id: str,
    diagnostics: list[SemanticDiagnostic],
    strict: Strict,
) -> tuple[SemanticDataset, tuple[SemanticMetric, ...]]:
    name = strict.string(table, "name", reference)
    dataset_id = f"{model_id}/{target_id('dataset', name)}"
    fields: list[SemanticField] = []
    for index, column in enumerate(
        strict.object_list(table.get("columns"), f"{reference}/columns")
    ):
        if column.get("type") == "rowNumber":
            continue
        column_reference = str(column.get("_reference") or f"{reference}/columns/{index}")
        fields.append(_column(column, column_reference, dataset_id, strict))
    source = _partition_source(
        strict.object_list(table.get("partitions"), f"{reference}/partitions")
    )
    if source is None:
        diagnostic(
            diagnostics,
            "warning",
            "tabular_partition_source_opaque",
            "No partition names a single physical table; the table cannot bind to a graph object.",
            reference,
        )
    measures = tuple(
        _measure(
            measure,
            str(measure.get("_reference") or f"{reference}/measures/{index}"),
            model_id,
            name,
            strict,
        )
        for index, measure in enumerate(
            strict.object_list(table.get("measures"), f"{reference}/measures")
        )
    )
    dataset = SemanticDataset(
        id=dataset_id,
        name=name,
        source_reference=reference,
        source=source or f"tabular:{name}",
        fields=tuple(fields),
        description=strict.optional_string(table.get("description"), f"{reference}/description"),
    )
    return dataset, measures


def _column(
    column: dict[str, Any],
    reference: str,
    dataset_id: str,
    strict: Strict,
) -> SemanticField:
    name = strict.string(column, "name", reference)
    calculated = column.get("type") == "calculated" or (
        column.get("expression") is not None and column.get("sourceColumn") is None
    )
    if calculated:
        text = strict.optional_string(column.get("expression"), f"{reference}/expression") or ""
        expression = SemanticExpression(dialect=DAX, expression=text or "?")
        found = dependencies(dax_references(text), evidence="parsed")
    else:
        text = (
            strict.optional_string(column.get("sourceColumn"), f"{reference}/sourceColumn") or name
        )
        expression = SemanticExpression(dialect=SOURCE_COLUMN, expression=_quoted(text))
        found = ()
    summarize = strict.optional_string(column.get("summarizeBy"), f"{reference}/summarizeBy")
    return SemanticField(
        id=f"{dataset_id}/{target_id('field', name)}",
        name=name,
        source_reference=reference,
        description=strict.optional_string(column.get("description"), f"{reference}/description"),
        data_type=strict.optional_string(column.get("dataType"), f"{reference}/dataType"),
        is_time=True if str(column.get("dataType") or "").casefold() == "datetime" else None,
        expressions=(expression,),
        default_aggregation=summarize.casefold() if summarize else None,
        dependencies=found,
    )


def _measure(
    measure: dict[str, Any],
    reference: str,
    model_id: str,
    table: str,
    strict: Strict,
) -> SemanticMetric:
    name = strict.string(measure, "name", reference)
    text = strict.optional_string(measure.get("expression"), f"{reference}/expression") or ""
    call = _AGGREGATE.match(text)
    token = call.group(1) if call and _single_call(text) else None
    return SemanticMetric(
        id=f"{model_id}/{target_id('metric', name)}",
        name=name,
        source_reference=reference,
        description=strict.optional_string(measure.get("description"), f"{reference}/description"),
        expressions=(SemanticExpression(dialect=DAX, expression=text or "?"),),
        dataset=table,
        kind="calculated",
        source_aggregation=token,
        aggregation=aggregation_rule(_DAX_TOKENS.get(token.casefold(), token) if token else None),
        dependencies=dependencies(dax_references(text), evidence="parsed"),
    )


def _relationship(
    raw: dict[str, Any],
    reference: str,
    model_id: str,
    diagnostics: list[SemanticDiagnostic],
    strict: Strict,
) -> SemanticRelationship:
    name = str(raw.get("name") or f"{raw.get('fromTable')}_{raw.get('fromColumn')}")
    if raw.get("isActive") is False:
        diagnostic(
            diagnostics,
            "info",
            "tabular_relationship_inactive",
            "Inactive relationship (USERELATIONSHIP only) is kept with its state in the source.",
            reference,
        )
    cardinality = (
        f"{raw.get('fromCardinality') or 'many'}_to_{raw.get('toCardinality') or 'one'}"
    ).casefold()
    return SemanticRelationship(
        id=f"{model_id}/{target_id('relationship', name)}",
        name=name,
        source_reference=reference,
        from_dataset=strict.string(raw, "fromTable", reference),
        to_dataset=strict.string(raw, "toTable", reference),
        from_fields=(strict.string(raw, "fromColumn", reference),),
        to_fields=(strict.string(raw, "toColumn", reference),),
        cardinality=cardinality
        if cardinality in {"many_to_one", "one_to_one", "one_to_many", "many_to_many"}
        else None,
    )


def _partition_source(partitions: tuple[dict[str, Any], ...]) -> str | None:
    for partition in partitions:
        source = partition.get("source")
        texts: list[str] = []
        if isinstance(source, dict):
            for key in ("expression", "query"):
                value = source.get(key)
                texts.append("\n".join(value) if isinstance(value, list) else str(value or ""))
        for key in ("query", "_expression"):
            value = partition.get(key)
            texts.append("\n".join(value) if isinstance(value, list) else str(value or ""))
        for text in texts:
            navigation = _NAVIGATION.search(text)
            if navigation is not None:
                return f"{navigation.group(1)}.{navigation.group(2)}"
            single = _FROM.search(" ".join(text.split()))
            if single is not None and text.count("FROM") + text.count("from") == 1:
                return single.group(1).replace("[", "").replace("]", "").replace('"', "")
    return None


def _single_call(text: str) -> bool:
    depth = 0
    stripped = text.strip()
    for index, character in enumerate(stripped):
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return index == len(stripped) - 1
    return False


def _quoted(column: str) -> str:
    return column if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", column) else f"[{column}]"


def _parse_tmdl(content: str, path: str) -> list[dict[str, Any]]:
    """Top-level TMDL objects with nested children, properties and expressions."""
    roots: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = []
    docs: list[str] = []
    open_expression: dict[str, Any] | None = None
    fence = False
    for raw in content.lstrip("\ufeff").splitlines():
        indent = len(raw) - len(raw.lstrip("\t"))
        indent += (len(raw.lstrip("\t")) - len(raw.lstrip("\t").lstrip(" "))) // 4
        line = raw.strip()
        if open_expression is not None:
            if fence:
                if line == "```":
                    fence = False
                    open_expression = None
                else:
                    open_expression["_lines"].append(line)
                continue
            if not line or indent >= open_expression["_level"] + 2:
                if line:
                    open_expression["_lines"].append(line)
                continue
            open_expression = None
        if not line:
            continue
        if line.startswith("///"):
            docs.append(line[3:].strip())
            continue
        keyword, _space, rest = line.partition(" ")
        if keyword in _OBJECTS:
            name, expression = _tmdl_name(rest)
            while stack and stack[-1]["level"] >= indent:
                stack.pop()
            parent = stack[-1] if stack else None
            node: dict[str, Any] = {
                "kind": keyword,
                "name": name,
                "level": indent,
                "props": {},
                "children": [],
                "doc": " ".join(item for item in docs if item) or None,
                "_lines": [],
                "_level": indent,
                "reference": (
                    f"{path}#/{parent['kind']}/{parent['name']}/{keyword}/{name}"
                    if parent
                    else f"{path}#/{keyword}/{name}"
                ),
            }
            docs = []
            if expression is not None:
                if expression == "```":
                    fence = True
                    open_expression = node
                elif expression:
                    node["_lines"].append(expression)
                    open_expression = node
                else:
                    open_expression = node
            (parent["children"] if parent else roots).append(node)
            stack.append(node)
            continue
        docs = []
        owner = next((item for item in reversed(stack) if item["level"] < indent), None)
        if owner is None:
            continue
        if ":" in line and (line.index(":") < line.index("=") if "=" in line else True):
            key, value = line.split(":", 1)
            owner["props"][key.strip()] = value.strip()
        elif "=" in line:
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("annotation") or key == "changedProperty":
                continue
            holder = {"_lines": [value.strip()] if value.strip() else [], "_level": indent}
            owner["props"][key] = holder
            open_expression = holder
            if value.strip() == "```":
                holder["_lines"] = []
                fence = True
    return roots


def _tmdl_name(rest: str) -> tuple[str, str | None]:
    text = rest.strip()
    if text.startswith("'"):
        position = 1
        name: list[str] = []
        while position < len(text):
            if text[position] == "'" and text[position + 1 : position + 2] == "'":
                name.append("'")
                position += 2
                continue
            if text[position] == "'":
                break
            name.append(text[position])
            position += 1
        remainder = text[position + 1 :].strip()
        value = "".join(name)
    else:
        value, _space, remainder = text.partition(" ")
        if "=" in value:
            value, _equals, tail = value.partition("=")
            remainder = "=" + tail + (" " + remainder if remainder else "")
        remainder = remainder.strip()
    if remainder.startswith("="):
        return value.strip(), remainder[1:].strip()
    return value.strip(), None


def _expression(node: dict[str, Any]) -> str | None:
    lines = node.get("_lines") or []
    return "\n".join(lines).strip() or None


def _tmdl_table(node: dict[str, Any]) -> dict[str, Any]:
    columns = []
    measures = []
    partitions = []
    for child in node["children"]:
        if child["kind"] == "column":
            columns.append(
                {
                    "_reference": child["reference"],
                    "name": child["name"],
                    "dataType": child["props"].get("dataType"),
                    "sourceColumn": child["props"].get("sourceColumn"),
                    "summarizeBy": child["props"].get("summarizeBy"),
                    "description": child["doc"],
                    "expression": _expression(child),
                }
            )
        elif child["kind"] == "measure":
            measures.append(
                {
                    "_reference": child["reference"],
                    "name": child["name"],
                    "expression": _expression(child),
                    "description": child["doc"],
                }
            )
        elif child["kind"] == "partition":
            source = child["props"].get("source")
            text = _expression(source) if isinstance(source, dict) else None
            partitions.append({"name": child["name"], "_expression": text or _expression(child)})
    return {
        "_reference": node["reference"],
        "name": node["name"],
        "description": node["doc"],
        "columns": columns,
        "measures": measures,
        "partitions": partitions,
    }


def _tmdl_relationship(node: dict[str, Any]) -> dict[str, Any]:
    from_table, from_column = _tmdl_column(str(node["props"].get("fromColumn") or ""))
    to_table, to_column = _tmdl_column(str(node["props"].get("toColumn") or ""))
    active = node["props"].get("isActive")
    return {
        "_reference": node["reference"],
        "name": node["name"],
        "fromTable": from_table,
        "fromColumn": from_column,
        "toTable": to_table,
        "toColumn": to_column,
        "isActive": False if active == "false" else None,
        "fromCardinality": node["props"].get("fromCardinality"),
        "toCardinality": node["props"].get("toCardinality"),
    }


def _tmdl_column(value: str) -> tuple[str, str]:
    parts: list[str] = []
    current: list[str] = []
    quoted = False
    position = 0
    while position < len(value):
        character = value[position]
        if character == "'" and quoted and value[position + 1 : position + 2] == "'":
            current.append("'")
            position += 2
            continue
        if character == "'":
            quoted = not quoted
        elif character == "." and not quoted:
            parts.append("".join(current))
            current = []
        else:
            current.append(character)
        position += 1
    parts.append("".join(current))
    if len(parts) < 2:
        _TMDL.fail(f"relationship column must be Table.Column: {value}")
    return ".".join(parts[:-1]).strip(), parts[-1].strip()


def _bim_failure(message: str) -> SemanticFailure:
    return SemanticFailure("invalid_model_bim", f"Model.bim {message}")
