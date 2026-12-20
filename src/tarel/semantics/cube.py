"""Reader for Cube YAML data-model projects (``cubes`` and ``views``).

Measures become dataset-scoped metrics named ``cube.measure``. Their declared ``type`` is kept as
``source_aggregation`` and mapped onto the shared vocabulary where it fits. Joins become
relationships when their SQL is an equality of member templates such as
``${CUBE}.order_id = ${orders.order_id}``; a join target defined outside the bundle stays a named
endpoint that binding may resolve against the graph. Views, segments and pre-aggregations remain
source evidence.
"""

from __future__ import annotations

import re
from typing import Any

from tarel.semantics.aggregation import aggregation_rule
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
    load_bundle_files,
    preserved,
    target_id,
    unknown_keys,
)
from tarel.semantics.source import SemanticSourceBundle, SemanticSourceFile

DIALECT = "cube-sql"
_S = Strict("invalid_cube", "Cube")
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_MEMBER = re.compile(
    rf"^\$?\{{\s*({_NAME})\s*(?:\.\s*({_NAME})\s*)?\}}(?:\s*\.\s*({_NAME}))?$"
)
_CARDINALITY = {
    "belongs_to": "many_to_one",
    "belongsto": "many_to_one",
    "has_many": "one_to_many",
    "hasmany": "one_to_many",
    "has_one": "one_to_one",
    "hasone": "one_to_one",
    "many_to_one": "many_to_one",
    "one_to_many": "one_to_many",
    "one_to_one": "one_to_one",
}
_KIND = {"number": "calculated", "running_total": "cumulative"}
_IGNORED_DISPLAY = {"format", "meta", "public", "shown", "title"}


def read_cube(
    name: str,
    source: SemanticSourceBundle,
    diagnostics: list[SemanticDiagnostic],
) -> ParsedSemantics:
    raw_cubes: list[tuple[dict[str, Any], SemanticSourceFile, int]] = []
    for root, item in load_bundle_files(
        source, error_code="invalid_cube", label="Cube", diagnostics=diagnostics,
    ):
        cubes = _S.object_list(root.get("cubes", []), f"{item.path}#/cubes")
        raw_cubes.extend((cube, item, index) for index, cube in enumerate(cubes))
        views = _S.object_list(root.get("views", []), f"{item.path}#/views")
        if views:
            diagnostic(
                diagnostics,
                "warning",
                "preserved_cube_views",
                f"{len(views)} Cube views remain in the source snapshot; "
                "view projection is not normalized.",
                f"{item.path}#/views",
            )
        unknown_keys(root, {"cubes", "views"}, f"{item.path}#", diagnostics, "Cube")
    names = [
        _S.string(cube, "name", f"{item.path}#/cubes/{index}") for cube, item, index in raw_cubes
    ]
    duplicates = sorted({value for value in names if names.count(value) > 1})
    if duplicates:
        _S.fail("names must be unique across the project: " + ", ".join(duplicates))
    model_id = target_id("model", name)
    known = set(names)
    datasets: list[SemanticDataset] = []
    metrics: list[SemanticMetric] = []
    relationships: list[SemanticRelationship] = []
    for cube, item, index in raw_cubes:
        reference = f"{item.path}#/cubes/{index}"
        datasets.append(_dataset(cube, reference, model_id, diagnostics))
        metrics.extend(_metrics(cube, reference, model_id, diagnostics))
        relationships.extend(_relationships(cube, reference, model_id, known, diagnostics))
    if not datasets:
        diagnostic(
            diagnostics, "error", "cube_models_missing", "Cube project contains no cubes.", "/",
        )
    model = SemanticModel(
        id=model_id,
        name=name,
        source_reference="/",
        datasets=tuple(datasets),
        relationships=tuple(relationships),
        metrics=tuple(metrics),
    )
    return ParsedSemantics("yaml", (model,))


def _dataset(
    cube: dict[str, Any],
    reference: str,
    model_id: str,
    diagnostics: list[SemanticDiagnostic],
) -> SemanticDataset:
    name = _S.string(cube, "name", reference)
    dataset_id = f"{model_id}/{target_id('dataset', name)}"
    dimensions = _S.object_list(cube.get("dimensions", []), f"{reference}/dimensions")
    fields = tuple(
        _field(dimension, dataset_id, f"{reference}/dimensions/{index}", diagnostics)
        for index, dimension in enumerate(dimensions)
    )
    primary_key = tuple(
        field.name
        for field, dimension in zip(fields, dimensions, strict=True)
        if _S.optional_bool(dimension.get("primary_key"), reference) is True
    )
    table = cube.get("sql_table")
    source = _S.text(table if table is not None else cube.get("sql"), f"{reference}/sql_table")
    if table is None:
        preserved(
            f"{reference}/sql",
            "Cube SQL source is kept verbatim; only a plain table reference can bind.",
            diagnostics,
        )
    for key, message in (
        ("segments", "Cube segments remain source evidence."),
        ("pre_aggregations", "Cube pre-aggregations are not normalized; they never change "
         "TAREL's description of the measure."),
        ("hierarchies", "Cube hierarchies remain source evidence."),
    ):
        if cube.get(key):
            preserved(f"{reference}/{key}", message, diagnostics)
    unknown_keys(
        cube,
        {
            "data_source",
            "description",
            "dimensions",
            "extends",
            "hierarchies",
            "joins",
            "measures",
            "name",
            "pre_aggregations",
            "refresh_key",
            "segments",
            "sql",
            "sql_alias",
            "sql_table",
            *_IGNORED_DISPLAY,
        },
        reference,
        diagnostics,
        "Cube",
    )
    return SemanticDataset(
        id=dataset_id,
        name=name,
        source_reference=reference,
        source=source,
        fields=fields,
        description=_S.optional_string(cube.get("description"), f"{reference}/description"),
        primary_key=primary_key,
        label=_S.optional_string(cube.get("title"), f"{reference}/title"),
    )


def _field(
    dimension: dict[str, Any],
    dataset_id: str,
    reference: str,
    diagnostics: list[SemanticDiagnostic],
) -> SemanticField:
    name = _S.string(dimension, "name", reference)
    data_type = _S.optional_string(dimension.get("type"), f"{reference}/type")
    expressions: tuple[SemanticExpression, ...] = ()
    found: tuple[SemanticDependency, ...] = ()
    if "sql" in dimension:
        sql = _S.string(dimension, "sql", reference)
        expressions = (SemanticExpression(dialect=DIALECT, expression=sql),)
        if sole_column(sql) is None:
            found = dependencies(sql_references(sql), evidence="parsed")
    elif "case" in dimension:
        case = _S.mapping(dimension.get("case"), f"{reference}/case")
        conditions = _S.object_list(case.get("when"), f"{reference}/case/when")
        pairs = tuple(
            pair
            for condition in conditions
            for pair in sql_references(str(condition.get("sql") or ""))
        )
        found = dependencies(pairs, evidence="parsed")
        preserved(
            f"{reference}/case",
            "Cube case dimension labels remain source evidence; their conditions are read "
            "as dependencies.",
            diagnostics,
        )
    else:
        diagnostic(
            diagnostics,
            "warning",
            "cube_dimension_without_sql",
            "Cube dimension has neither sql nor case.",
            reference,
        )
    unknown_keys(
        dimension,
        {
            "case",
            "description",
            "name",
            "primary_key",
            "propagate_filters_to_sub_query",
            "sql",
            "sub_query",
            "type",
            *_IGNORED_DISPLAY,
        },
        reference,
        diagnostics,
        "Cube",
    )
    return SemanticField(
        id=f"{dataset_id}/{target_id('field', name)}",
        name=name,
        source_reference=reference,
        description=_S.optional_string(dimension.get("description"), f"{reference}/description"),
        data_type=data_type,
        is_time=True if data_type == "time" else None,
        expressions=expressions,
        label=_S.optional_string(dimension.get("title"), f"{reference}/title"),
        dependencies=found,
    )


def _metrics(
    cube: dict[str, Any],
    reference: str,
    model_id: str,
    diagnostics: list[SemanticDiagnostic],
) -> tuple[SemanticMetric, ...]:
    cube_name = _S.string(cube, "name", reference)
    measures = _S.object_list(cube.get("measures", []), f"{reference}/measures")
    metrics: list[SemanticMetric] = []
    for index, measure in enumerate(measures):
        measure_reference = f"{reference}/measures/{index}"
        local = _S.string(measure, "name", measure_reference)
        measure_type = _S.string(measure, "type", measure_reference)
        sql = measure.get("sql")
        if sql is None and measure_type == "count":
            expression = "COUNT(*)"
        elif sql is None:
            expression = f"CUBE_MEASURE({measure_type})"
            diagnostic(
                diagnostics,
                "warning",
                "cube_measure_expression_opaque",
                "Cube measure has no SQL expression; its type marker is preserved.",
                measure_reference,
            )
        else:
            expression = _S.text(sql, f"{measure_reference}/sql")
        filters = tuple(
            _S.string(item, "sql", f"{measure_reference}/filters/{position}")
            for position, item in enumerate(
                _S.object_list(measure.get("filters", []), f"{measure_reference}/filters")
            )
        )
        pairs = tuple(
            pair
            for text in ((sql,) if isinstance(sql, str) else ()) + filters
            for pair in sql_references(text)
        )
        if measure.get("rolling_window"):
            preserved(
                f"{measure_reference}/rolling_window",
                "Cube rolling windows remain source evidence.",
                diagnostics,
            )
        unknown_keys(
            measure,
            {
                "description",
                "drill_members",
                "filters",
                "name",
                "rolling_window",
                "sql",
                "type",
                *_IGNORED_DISPLAY,
            },
            measure_reference,
            diagnostics,
            "Cube",
        )
        qualified = f"{cube_name}.{local}"
        metrics.append(
            SemanticMetric(
                id=f"{model_id}/{target_id('metric', qualified)}",
                name=qualified,
                source_reference=measure_reference,
                description=_S.optional_string(
                    measure.get("description"),
                    f"{measure_reference}/description",
                ),
                expressions=(SemanticExpression(dialect=DIALECT, expression=expression),),
                label=_S.optional_string(measure.get("title"), f"{measure_reference}/title"),
                dataset=cube_name,
                kind=_KIND.get(
                    measure_type,
                    "cumulative" if measure.get("rolling_window") else "measure",
                ),
                source_aggregation=measure_type,
                aggregation=aggregation_rule(measure_type),
                filters=filters,
                dependencies=dependencies(pairs, evidence="parsed"),
            )
        )
    return tuple(metrics)


def _relationships(
    cube: dict[str, Any],
    reference: str,
    model_id: str,
    known: set[str],
    diagnostics: list[SemanticDiagnostic],
) -> tuple[SemanticRelationship, ...]:
    cube_name = _S.string(cube, "name", reference)
    joins = _S.object_list(cube.get("joins", []), f"{reference}/joins")
    relationships: list[SemanticRelationship] = []
    for index, join in enumerate(joins):
        join_reference = f"{reference}/joins/{index}"
        target = _S.string(join, "name", join_reference)
        columns = _join_columns(_S.string(join, "sql", join_reference), cube_name, target)
        unknown_keys(
            join,
            {"description", "name", "relationship", "sql"},
            join_reference,
            diagnostics,
            "Cube",
        )
        if columns is None:
            diagnostic(
                diagnostics,
                "warning",
                "cube_join_preserved",
                "Cube join SQL is not an equality of member references; it stays source evidence.",
                join_reference,
            )
            continue
        if target not in known:
            diagnostic(
                diagnostics,
                "info",
                "cube_join_target_external",
                f"Cube join target {target} is not defined in this bundle; the relationship "
                "keeps it as a named endpoint.",
                join_reference,
            )
        raw_cardinality = join.get("relationship")
        cardinality = None
        if raw_cardinality is not None:
            token = str(raw_cardinality).replace("-", "_").casefold()
            cardinality = _CARDINALITY.get(token)
            if cardinality is None:
                diagnostic(
                    diagnostics,
                    "warning",
                    "cube_cardinality_unknown",
                    f"Cube join relationship is not recognized: {raw_cardinality}",
                    f"{join_reference}/relationship",
                )
        relationship_name = f"{cube_name}_to_{target}"
        relationships.append(
            SemanticRelationship(
                id=f"{model_id}/{target_id('relationship', relationship_name)}",
                name=relationship_name,
                source_reference=join_reference,
                from_dataset=cube_name,
                to_dataset=target,
                from_fields=columns[0],
                to_fields=columns[1],
                description=_S.optional_string(join.get("description"), join_reference),
                cardinality=cardinality,
            )
        )
    return tuple(relationships)


def _join_columns(
    sql: str,
    cube_name: str,
    target: str,
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """``(own columns, target columns)`` for ANDed equalities of member templates."""
    own: list[str] = []
    other: list[str] = []
    for condition in re.split(r"\s+AND\s+", sql.strip(), flags=re.IGNORECASE):
        sides = condition.split("=")
        if len(sides) != 2:
            return None
        parsed = [_member(side.strip(), cube_name) for side in sides]
        if any(item is None for item in parsed):
            return None
        (left_cube, left_column), (right_cube, right_column) = (
            item for item in parsed if item is not None
        )
        if left_cube == cube_name and right_cube == target:
            own.append(left_column)
            other.append(right_column)
        elif right_cube == cube_name and left_cube == target:
            own.append(right_column)
            other.append(left_column)
        else:
            return None
    return (tuple(own), tuple(other)) if own else None


def _member(value: str, cube_name: str) -> tuple[str, str] | None:
    match = _MEMBER.fullmatch(value)
    if match is None:
        return None
    head, inner, outer = match.groups()
    column = inner or outer
    if column is None or (inner and outer):
        return None
    return (cube_name if head == "CUBE" else head, column)
