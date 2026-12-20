"""Reader for a Malloy subset: ``source: x is conn.table('schema.table') extend { ... }``.

Inside ``extend`` the reader understands ``primary_key``, ``dimension``, ``measure`` and
``join_one``/``join_many`` with an ``on`` equality. Queries, views, renames and annotations remain
source evidence. Malloy aggregate methods such as ``tax_rate.avg()`` are read as an aggregation
of the named field; nothing is compiled or run.
"""

from __future__ import annotations

import re

from tarel.semantics.aggregation import aggregation_rule
from tarel.semantics.dependencies import dependencies, sole_column
from tarel.semantics.dependencies import sql_references as _sql_references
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

DIALECT = "malloy"
_S = Strict("invalid_malloy", "Malloy")
# The base expression ends at ``extend {``, at the next top-level statement, or at the end; a
# plain source must never run on into the following declaration.
_SOURCE = re.compile(
    r"\bsource\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s+is\s+(.+?)"
    r"(?:\s+extend\s*\{|(?=\n\s*(?:(?:source|query|run)\s*:|import\b))|\s*\Z)",
    re.DOTALL,
)
_TABLE = re.compile(r"""\.table\(\s*['"]([^'"]+)['"]\s*\)""")
_KEYWORD = re.compile(r"^\s*([a-z_]+)\s*:\s*(.*)$")
_DEFINITION = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s+is\s+(.+?)\s*,?\s*$")
# ``name is`` with the expression on the following, deeper indented lines.
_HEAD = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s+is\s*$")
_METHOD = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*\.\s*"
    r"(sum|avg|min|max|count|count_distinct)\s*\(\s*\)"
)
_CALL = re.compile(r"^\s*(sum|avg|min|max|count|count_distinct)\s*\(", re.IGNORECASE)
_JOIN = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s+is\s+[A-Za-z_][A-Za-z0-9_]*)?\s+on\s+(.+)$")
_EQUALITY = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*([A-Za-z_][A-Za-z0-9_.]*)\s*$")


def read_malloy(
    name: str,
    source: SemanticSourceBundle,
    diagnostics: list[SemanticDiagnostic],
) -> ParsedSemantics:
    model_id = target_id("model", name)
    datasets: list[SemanticDataset] = []
    metrics: list[SemanticMetric] = []
    relationships: list[SemanticRelationship] = []
    for item in source.files:
        text = _strip_comments(item.content)
        for match in _SOURCE.finditer(text):
            source_name = match.group(1)
            reference = f"{item.path}#/source/{source_name}"
            body = _block(text, match.end()) if text[match.end() - 1 : match.end()] == "{" else ""
            dataset, source_metrics, source_relationships = _source(
                source_name,
                match.group(2),
                body,
                reference,
                model_id,
                diagnostics,
            )
            datasets.append(dataset)
            metrics.extend(source_metrics)
            relationships.extend(source_relationships)
        if re.search(r"^\s*(query|run)\s*:", text, re.MULTILINE):
            preserved(f"{item.path}#/query", "Malloy queries remain source evidence.", diagnostics)
    if not datasets:
        diagnostic(
            diagnostics, "error", "malloy_sources_missing", "No Malloy sources were found.", "/"
        )
    model = SemanticModel(
        id=model_id,
        name=name,
        source_reference="/",
        datasets=tuple(datasets),
        relationships=tuple(relationships),
        metrics=tuple(metrics),
    )
    return ParsedSemantics("malloy", (model,))


def _source(
    name: str,
    base: str,
    body: str,
    reference: str,
    model_id: str,
    diagnostics: list[SemanticDiagnostic],
) -> tuple[SemanticDataset, list[SemanticMetric], list[SemanticRelationship]]:
    table = _TABLE.search(base)
    if table is None:
        preserved(
            reference,
            "Malloy source is not a plain table; it cannot bind to a graph object.",
            diagnostics,
            level="warning",
            code="malloy_source_opaque",
        )
    dataset_id = f"{model_id}/{target_id('dataset', name)}"
    fields: list[SemanticField] = []
    metrics: list[SemanticMetric] = []
    relationships: list[SemanticRelationship] = []
    primary: tuple[str, ...] = ()
    for keyword, definition in _statements(body):
        if keyword == "primary_key":
            primary = tuple(part.strip() for part in definition.split(",") if part.strip())
            continue
        if keyword in {"join_one", "join_many"}:
            relationship = _join(name, keyword, definition, reference, model_id)
            if relationship is None:
                preserved(
                    f"{reference}/{keyword}",
                    "Malloy join without an `on` equality remains source evidence.",
                    diagnostics,
                    level="warning",
                    code="malloy_join_preserved",
                )
            else:
                relationships.append(relationship)
            continue
        match = _DEFINITION.match(definition)
        if keyword not in {"dimension", "measure"} or match is None:
            preserved(
                f"{reference}/{keyword}", f"Malloy {keyword} remains source evidence.", diagnostics
            )
            continue
        local, expression = match.group(1), match.group(2).strip()
        item_reference = f"{reference}/{keyword}/{local}"
        if keyword == "dimension":
            fields.append(
                SemanticField(
                    id=f"{dataset_id}/{target_id('field', local)}",
                    name=local,
                    source_reference=item_reference,
                    expressions=(SemanticExpression(dialect=DIALECT, expression=expression),),
                    dependencies=(
                        ()
                        if sole_column(expression) is not None
                        else dependencies(_references(expression), evidence="parsed")
                    ),
                )
            )
        else:
            metrics.append(_measure(name, local, expression, item_reference, model_id))
    dataset = SemanticDataset(
        id=dataset_id,
        name=name,
        source_reference=reference,
        source=table.group(1) if table else base.strip(),
        fields=tuple(fields),
        primary_key=primary,
    )
    return dataset, metrics, relationships


def _measure(
    dataset: str,
    local: str,
    expression: str,
    reference: str,
    model_id: str,
) -> SemanticMetric:
    rewritten = _METHOD.sub(lambda match: f"{match.group(2)}({match.group(1)})", expression)
    call = _CALL.match(rewritten)
    token = call.group(1).casefold() if call else None
    qualified = f"{dataset}.{local}"
    return SemanticMetric(
        id=f"{model_id}/{target_id('metric', qualified)}",
        name=qualified,
        source_reference=reference,
        expressions=(SemanticExpression(dialect=DIALECT, expression=expression),),
        dataset=dataset,
        kind="measure" if token else "calculated",
        source_aggregation=token,
        aggregation=aggregation_rule(token),
        dependencies=dependencies(_references(rewritten), evidence="parsed"),
    )


def _join(
    source: str,
    keyword: str,
    definition: str,
    reference: str,
    model_id: str,
) -> SemanticRelationship | None:
    match = _JOIN.match(definition)
    if match is None:
        return None
    target = match.group(1)
    own: list[str] = []
    other: list[str] = []
    for condition in re.split(r"\s+and\s+", match.group(2).strip()):
        equality = _EQUALITY.match(condition)
        if equality is None:
            return None
        left, right = equality.group(1), equality.group(2)
        if right.startswith(f"{target}."):
            own.append(left.split(".")[-1])
            other.append(right.split(".", 1)[1])
        elif left.startswith(f"{target}."):
            own.append(right.split(".")[-1])
            other.append(left.split(".", 1)[1])
        else:
            return None
    name = f"{source}_to_{target}"
    return SemanticRelationship(
        id=f"{model_id}/{target_id('relationship', name)}",
        name=name,
        source_reference=f"{reference}/{keyword}/{target}",
        from_dataset=source,
        to_dataset=target,
        from_fields=tuple(own),
        to_fields=tuple(other),
        cardinality="many_to_one" if keyword == "join_one" else "one_to_many",
    )


def _statements(body: str) -> list[tuple[str, str]]:
    """``(keyword, definition)`` pairs; indented lines continue the previous keyword."""
    statements: list[tuple[str, str]] = []
    keyword: str | None = None
    for raw in body.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _KEYWORD.match(line)
        if match is not None and not _DEFINITION.match(line):
            keyword = match.group(1)
            rest = match.group(2).strip()
            if rest:
                statements.extend((keyword, part) for part in _split_definitions(rest))
            continue
        if keyword is None:
            continue
        if _HEAD.match(line):
            statements.append((keyword, line))
        elif _DEFINITION.match(line) or keyword in {"join_one", "join_many"}:
            statements.extend((keyword, part) for part in _split_definitions(line))
        elif statements:
            last_keyword, last = statements[-1]
            statements[-1] = (last_keyword, f"{last} {line}")
    return statements


def _split_definitions(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for character in text:
        if character in "([":
            depth += 1
        elif character in ")]":
            depth -= 1
        if character == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(character)
    if "".join(current).strip():
        parts.append("".join(current).strip())
    return parts


def _block(text: str, start: int) -> str:
    depth = 1
    position = start
    while position < len(text) and depth:
        character = text[position]
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
        position += 1
    if depth:
        _S.fail("source block is not closed.")
    return text[start : position - 1]


_MALLOY_WORDS = frozenset({"pick", "now", "this"})


def _references(expression: str) -> tuple[tuple[str, str], ...]:
    """SQL-like references without Malloy's own keywords (``pick ... when``)."""
    return tuple(
        pair for pair in _sql_references(expression) if pair[1].casefold() not in _MALLOY_WORDS
    )


def _strip_comments(text: str) -> str:
    return re.sub(r"(//|--)[^\n]*", "", text)
