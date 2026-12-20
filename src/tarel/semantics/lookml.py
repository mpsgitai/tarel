"""Reader for a LookML subset: views with dimensions, dimension groups and measures; explores
with joins.

The parser reads LookML text structurally. SQL parameters end at ``;;`` and stay verbatim;
Liquid and templates are never rendered. Views become datasets, measures become metrics named
``view.measure``, and explore joins whose ``sql_on`` is an equality of ``${view.field}`` members
become relationships. Everything else (sets, parameters, derived tables, access grants) remains
source evidence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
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
)
from tarel.semantics.source import SemanticSourceBundle

DIALECT = "lookml-sql"
_S = Strict("invalid_lookml", "LookML")
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MEMBER = re.compile(r"^\$\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}$")
_CARDINALITY = {
    "many_to_many": "many_to_many",
    "many_to_one": "many_to_one",
    "one_to_many": "one_to_many",
    "one_to_one": "one_to_one",
}
_FIELD_KEYS = frozenset(
    {
        "convert_tz",
        "datatype",
        "description",
        "drill_fields",
        "group_label",
        "group_item_label",
        "hidden",
        "html",
        "label",
        "link",
        "primary_key",
        "sql",
        "tags",
        "timeframes",
        "type",
        "value_format",
        "value_format_name",
        "view_label",
    }
)


@dataclass
class Node:
    """One ``key: name { ... }`` or ``key: value`` item; ``children`` is set for blocks."""

    key: str
    name: str | None
    value: Any = None
    children: list[Node] | None = None
    offset: int = 0
    items: dict[str, list[Node]] = field(default_factory=dict)

    def first(self, key: str) -> Node | None:
        values = self.items.get(key)
        return values[0] if values else None

    def text(self, key: str) -> str | None:
        node = self.first(key)
        return node.value.strip() if node and isinstance(node.value, str) else None


def parse_lookml(content: str, path: str) -> list[Node]:
    parser = _Parser(content, path)
    nodes = parser.items(closing=None)
    return nodes


class _Parser:
    def __init__(self, text: str, path: str) -> None:
        self.text = text
        self.path = path
        self.pos = 0

    def fail(self, message: str) -> None:
        line = self.text.count("\n", 0, self.pos) + 1
        _S.fail(f"{message} at {self.path}:{line}")

    def skip(self) -> None:
        while self.pos < len(self.text):
            character = self.text[self.pos]
            if character.isspace():
                self.pos += 1
            elif character == "#":
                end = self.text.find("\n", self.pos)
                self.pos = len(self.text) if end < 0 else end + 1
            else:
                return

    def items(self, *, closing: str | None) -> list[Node]:
        nodes: list[Node] = []
        while True:
            self.skip()
            if self.pos >= len(self.text):
                if closing is not None:
                    self.fail("Unclosed LookML block")
                return nodes
            if closing is not None and self.text[self.pos] == closing:
                self.pos += 1
                return nodes
            nodes.append(self.item())

    def item(self) -> Node:
        start = self.pos
        match = _KEY.match(self.text, self.pos)
        if match is None:
            self.fail("Expected a LookML key")
        assert match is not None
        key = match.group(0)
        self.pos = match.end()
        self.skip()
        if self.text[self.pos : self.pos + 1] != ":":
            self.fail(f"Expected ':' after {key}")
        self.pos += 1
        if key.startswith("sql") or key in {"html", "expression"}:
            end = self.text.find(";;", self.pos)
            if end < 0:
                self.fail(f"Unterminated SQL parameter {key}")
            value = self.text[self.pos : end].strip()
            self.pos = end + 2
            return Node(key=key, name=None, value=value, offset=start)
        self.skip()
        character = self.text[self.pos : self.pos + 1]
        if character == "{":
            self.pos += 1
            return self.block(key, None, start)
        if character == '"':
            return Node(key=key, name=None, value=self.string(), offset=start)
        if character == "[":
            return Node(key=key, name=None, value=self.list_value(), offset=start)
        token = self.token()
        self.skip()
        if self.text[self.pos : self.pos + 1] == "{":
            self.pos += 1
            return self.block(key, token, start)
        return Node(key=key, name=None, value=token, offset=start)

    def block(self, key: str, name: str | None, start: int) -> Node:
        children = self.items(closing="}")
        node = Node(key=key, name=name, children=children, offset=start)
        for child in children:
            node.items.setdefault(child.key, []).append(child)
        return node

    def string(self) -> str:
        self.pos += 1
        result: list[str] = []
        while self.pos < len(self.text):
            character = self.text[self.pos]
            if character == "\\" and self.pos + 1 < len(self.text):
                result.append(self.text[self.pos + 1])
                self.pos += 2
                continue
            if character == '"':
                self.pos += 1
                return "".join(result)
            result.append(character)
            self.pos += 1
        self.fail("Unterminated string")
        return ""

    def list_value(self) -> list[str]:
        self.pos += 1
        values: list[str] = []
        current: list[str] = []
        while self.pos < len(self.text):
            character = self.text[self.pos]
            if character == '"':
                current.append(self.string())
                continue
            if character in ",]":
                value = "".join(current).strip()
                if value:
                    values.append(value)
                current = []
                self.pos += 1
                if character == "]":
                    return values
                continue
            current.append(character)
            self.pos += 1
        self.fail("Unterminated list")
        return values

    def token(self) -> str:
        start = self.pos
        while (
            self.pos < len(self.text)
            and not self.text[self.pos].isspace()
            and self.text[self.pos] not in "{}"
        ):
            self.pos += 1
        if start == self.pos:
            self.fail("Expected a LookML value")
        return self.text[start : self.pos]


def read_lookml(
    name: str,
    source: SemanticSourceBundle,
    diagnostics: list[SemanticDiagnostic],
) -> ParsedSemantics:
    model_id = target_id("model", name)
    datasets: list[SemanticDataset] = []
    metrics: list[SemanticMetric] = []
    explores: list[tuple[Node, str]] = []
    refinements: list[tuple[Node, str]] = []
    for item in source.files:
        for index, node in enumerate(parse_lookml(item.content, item.path)):
            reference = f"{item.path}#/{node.key}/{node.name or index}"
            if node.key == "view" and node.children is not None and (node.name or "")[:1] == "+":
                refinements.append((node, reference))
            elif node.key == "view" and node.children is not None and node.name:
                dataset, view_metrics = _view(node, reference, model_id, diagnostics)
                datasets.append(dataset)
                metrics.extend(view_metrics)
            elif node.key == "explore" and node.children is not None and node.name:
                explores.append((node, reference))
            else:
                preserved(
                    reference,
                    f"LookML {node.key} remains source evidence.",
                    diagnostics,
                )
    names = [dataset.name for dataset in datasets]
    duplicates = sorted({value for value in names if names.count(value) > 1})
    if duplicates:
        _S.fail("view names must be unique: " + ", ".join(duplicates))
    for node, reference in refinements:
        _refine(node, reference, model_id, datasets, metrics, diagnostics)
    relationships = [
        relationship
        for node, reference in explores
        for relationship in _explore(node, reference, model_id, diagnostics)
    ]
    if not datasets:
        diagnostic(diagnostics, "error", "lookml_views_missing", "No LookML views were found.", "/")
    model = SemanticModel(
        id=model_id,
        name=name,
        source_reference="/",
        datasets=tuple(datasets),
        relationships=tuple(_unique_relationships(relationships)),
        metrics=tuple(metrics),
    )
    return ParsedSemantics("lookml", (model,))


def _refine(
    node: Node,
    reference: str,
    model_id: str,
    datasets: list[SemanticDataset],
    metrics: list[SemanticMetric],
    diagnostics: list[SemanticDiagnostic],
) -> None:
    """Fold ``view: +name`` into its base view: later definitions replace same-named ones,
    as Looker applies refinements in file order."""
    base_name = (node.name or "")[1:]
    position = next((i for i, item in enumerate(datasets) if item.name == base_name), None)
    if position is None:
        diagnostic(
            diagnostics,
            "warning",
            "lookml_refinement_without_base",
            f"Refinement +{base_name} has no base view in this import; it is not read.",
            reference,
        )
        return
    local: list[SemanticDiagnostic] = []
    refined, refined_metrics = _view(replace(node, name=base_name), reference, model_id, local)
    diagnostics.extend(item for item in local if item.code != "lookml_view_source_opaque")
    base = datasets[position]
    added = {item.name for item in refined.fields}
    datasets[position] = replace(
        base,
        fields=(*(item for item in base.fields if item.name not in added), *refined.fields),
        source=refined.source if node.text("sql_table_name") else base.source,
        description=refined.description or base.description,
        primary_key=refined.primary_key or base.primary_key,
    )
    replaced = {item.name for item in refined_metrics}
    metrics[:] = [item for item in metrics if item.name not in replaced] + list(refined_metrics)
    preserved(
        reference,
        f"Refinement +{base_name} was folded into view {base_name}.",
        diagnostics,
        code="lookml_refinement_merged",
    )


def _view(
    node: Node,
    reference: str,
    model_id: str,
    diagnostics: list[SemanticDiagnostic],
) -> tuple[SemanticDataset, tuple[SemanticMetric, ...]]:
    assert node.name is not None
    dataset_id = f"{model_id}/{target_id('dataset', node.name)}"
    table = node.text("sql_table_name")
    if table is None:
        preserved(
            reference,
            "View without sql_table_name (for example a derived table) cannot bind to a "
            "graph object; its SQL remains source evidence.",
            diagnostics,
            level="warning",
            code="lookml_view_source_opaque",
        )
    fields: list[SemanticField] = []
    primary: list[str] = []
    metrics: list[SemanticMetric] = []
    for child in node.children or []:
        child_reference = f"{reference}/{child.key}/{child.name}"
        if child.key in {"dimension", "dimension_group"} and child.children is not None:
            fields.append(_field(child, child_reference, dataset_id, diagnostics))
            if child.text("primary_key") == "yes":
                primary.append(str(child.name))
        elif child.key == "measure" and child.children is not None:
            metrics.append(_measure(child, child_reference, model_id, node.name, diagnostics))
        elif child.key not in {"sql_table_name", "label", "description", "view_label"}:
            preserved(child_reference, f"LookML {child.key} remains source evidence.", diagnostics)
    dataset = SemanticDataset(
        id=dataset_id,
        name=node.name,
        source_reference=reference,
        source=(table or f"derived_table:{node.name}").replace("`", ""),
        fields=tuple(fields),
        description=node.text("description"),
        primary_key=tuple(primary),
        label=node.text("label"),
    )
    return dataset, tuple(metrics)


def _field(
    node: Node,
    reference: str,
    dataset_id: str,
    diagnostics: list[SemanticDiagnostic],
) -> SemanticField:
    name = str(node.name)
    sql = node.text("sql") or "${TABLE}." + name
    _unknown(node, _FIELD_KEYS, reference, diagnostics)
    return SemanticField(
        id=f"{dataset_id}/{target_id('field', name)}",
        name=name,
        source_reference=reference,
        description=node.text("description"),
        data_type=node.text("type"),
        is_time=True if node.key == "dimension_group" or node.text("type") == "time" else None,
        expressions=(SemanticExpression(dialect=DIALECT, expression=sql),),
        label=node.text("label"),
        dependencies=(
            ()
            if sole_column(sql) is not None
            else dependencies(sql_references(sql), evidence="parsed")
        ),
    )


def _measure(
    node: Node,
    reference: str,
    model_id: str,
    view: str,
    diagnostics: list[SemanticDiagnostic],
) -> SemanticMetric:
    local = str(node.name)
    measure_type = node.text("type") or "count"
    sql = node.text("sql")
    expression = (
        sql if sql is not None else ("COUNT(*)" if measure_type == "count" else measure_type)
    )
    filters: list[str] = []
    for entry in node.items.get("filters", []):
        if isinstance(entry.value, list):
            filters.extend(entry.value)
    pairs = list(sql_references(sql)) if sql else []
    for item in filters:
        member = item.split(":", 1)[0].strip()
        if member:
            pairs.append(("unknown", member))
    _unknown(
        node,
        _FIELD_KEYS | {"filters", "sql_distinct_key", "percentile", "precision"},
        reference,
        diagnostics,
    )
    qualified = f"{view}.{local}"
    token = {"average": "avg"}.get(measure_type, measure_type)
    return SemanticMetric(
        id=f"{model_id}/{target_id('metric', qualified)}",
        name=qualified,
        source_reference=reference,
        description=node.text("description"),
        expressions=(SemanticExpression(dialect=DIALECT, expression=expression),),
        label=node.text("label"),
        dataset=view,
        kind="calculated" if measure_type == "number" else "measure",
        source_aggregation=measure_type,
        aggregation=aggregation_rule(token),
        filters=tuple(dict.fromkeys(filters)),
        dependencies=dependencies(tuple(dict.fromkeys(pairs)), evidence="parsed"),
    )


def _explore(
    node: Node,
    reference: str,
    model_id: str,
    diagnostics: list[SemanticDiagnostic],
) -> list[SemanticRelationship]:
    base = node.text("from") or node.text("view_name") or str(node.name)
    relationships: list[SemanticRelationship] = []
    for join in node.items.get("join", []):
        join_reference = f"{reference}/join/{join.name}"
        target = join.text("from") or str(join.name)
        columns = _join_columns(join.text("sql_on") or "", base, target)
        if columns is None:
            preserved(
                join_reference,
                "LookML join without an equality sql_on remains source evidence.",
                diagnostics,
                level="warning",
                code="lookml_join_preserved",
            )
            continue
        name = f"{base}_to_{target}"
        relationships.append(
            SemanticRelationship(
                id=f"{model_id}/{target_id('relationship', name)}",
                name=name,
                source_reference=join_reference,
                from_dataset=columns[0],
                to_dataset=columns[1],
                from_fields=columns[2],
                to_fields=columns[3],
                cardinality=_CARDINALITY.get(join.text("relationship") or ""),
            )
        )
    return relationships


def _join_columns(
    sql: str,
    base: str,
    target: str,
) -> tuple[str, str, tuple[str, ...], tuple[str, ...]] | None:
    pairs: list[tuple[tuple[str, str], tuple[str, str]]] = []
    for condition in re.split(r"\s+AND\s+", sql.strip(), flags=re.IGNORECASE):
        sides = condition.split("=")
        if len(sides) != 2:
            return None
        left, right = (_MEMBER.fullmatch(side.strip()) for side in sides)
        if left is None or right is None:
            return None
        pairs.append(((left.group(1), left.group(2)), (right.group(1), right.group(2))))
    if not pairs:
        return None
    views = {pairs[0][0][0], pairs[0][1][0]}
    if target not in views or any({left[0], right[0]} != views for left, right in pairs):
        return None
    source = (views - {target}).pop() if len(views) == 2 else base
    ordered = [(left, right) if left[0] == source else (right, left) for left, right in pairs]
    return (
        source,
        target,
        tuple(left[1] for left, _right in ordered),
        tuple(right[1] for _left, right in ordered),
    )


def _unique_relationships(items: list[SemanticRelationship]) -> list[SemanticRelationship]:
    seen: set[str] = set()
    result: list[SemanticRelationship] = []
    for item in items:
        if item.id not in seen:
            seen.add(item.id)
            result.append(item)
    return result


def _unknown(
    node: Node,
    supported: frozenset[str],
    reference: str,
    diagnostics: list[SemanticDiagnostic],
) -> None:
    for key in sorted(set(node.items) - supported):
        diagnostic(
            diagnostics,
            "warning",
            "preserved_unknown_construct",
            f"Unsupported LookML key remains in the source snapshot: {key}",
            f"{reference}/{key}",
        )
