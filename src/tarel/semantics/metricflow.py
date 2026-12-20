"""Reader for dbt semantic-layer YAML: MetricFlow ``semantic_models`` and model-level semantics.

Two layouts are read. The MetricFlow layout has top-level ``semantic_models`` (entities,
dimensions, measures) and ``metrics``. The dbt model layout documents ``models`` with columns that
carry ``entity``/``dimension`` blocks and model-level ``metrics``. Measures become dataset-scoped
metrics named ``semantic_model.measure``; metric inputs named in ``type_params`` are declared
dependencies. Jinja in filters is read as text only: ``{{ Dimension('order__is_food') }}`` yields a
field reference and is never rendered.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import Any

from tarel.semantics.aggregation import aggregation_rule
from tarel.semantics.dependencies import (
    dependencies,
    metricflow_filter_references,
    sole_column,
    sql_references,
)
from tarel.semantics.model import (
    SemanticDataset,
    SemanticDependency,
    SemanticDiagnostic,
    SemanticExpression,
    SemanticField,
    SemanticMetric,
    SemanticModel,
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
from tarel.semantics.source import SemanticSourceBundle

SQL_DIALECT = "metricflow-sql"
PARAMS_DIALECT = "metricflow-type-params"
_S = Strict("invalid_metricflow", "MetricFlow")
_REF = re.compile(r"""^\s*ref\(\s*(?:['"][^'"]+['"]\s*,\s*)?['"]([^'"]+)['"]\s*\)\s*$""")
_WINDOW_CHOICE = {"max": "LAST_NON_EMPTY", "min": "FIRST_NON_EMPTY"}
_METRIC_PARAMS = (
    "agg",
    "denominator",
    "expr",
    "input_metrics",
    "measure",
    "metrics",
    "numerator",
    "window",
)
_DBT_KEYS = frozenset(
    {
        "access",
        "columns",
        "config",
        "constraints",
        "data_tests",
        "deprecation_date",
        "description",
        "docs",
        "group",
        "latest_version",
        "meta",
        "name",
        "tags",
        "tests",
        "versions",
    }
)


def read_metricflow(
    name: str,
    source: SemanticSourceBundle,
    diagnostics: list[SemanticDiagnostic],
) -> ParsedSemantics:
    model_id = target_id("model", name)
    datasets: list[SemanticDataset] = []
    metrics: list[SemanticMetric] = []
    layouts: set[str] = set()
    measure_inputs: dict[str, tuple[str, ...]] = {}
    for root, item in load_bundle_files(
        source,
        error_code="invalid_metricflow",
        label="dbt",
        diagnostics=diagnostics,
    ):
        base = f"{item.path}#"
        semantic_models = _S.object_list(root.get("semantic_models"), f"{base}/semantic_models")
        for index, entry in enumerate(semantic_models):
            layouts.add("semantic-models")
            dataset, measures = _semantic_model(
                entry,
                f"{base}/semantic_models/{index}",
                model_id,
                diagnostics,
            )
            datasets.append(dataset)
            metrics.extend(measures)
        for index, entry in enumerate(_S.object_list(root.get("models"), f"{base}/models")):
            layouts.add("dbt-models")
            dataset, model_metrics = _dbt_model(
                entry,
                f"{base}/models/{index}",
                model_id,
                diagnostics,
                measure_inputs,
            )
            datasets.append(dataset)
            metrics.extend(model_metrics)
        for index, entry in enumerate(_S.object_list(root.get("metrics"), f"{base}/metrics")):
            metrics.append(
                _metric(
                    entry, f"{base}/metrics/{index}", model_id, None, diagnostics, measure_inputs
                )
            )
        for key in ("saved_queries", "unit_tests", "exposures", "semantic_layer_configs"):
            if root.get(key):
                preserved(f"{base}/{key}", f"dbt {key} remain source evidence.", diagnostics)
        unknown_keys(
            root,
            {
                "exposures",
                "metrics",
                "models",
                "saved_queries",
                "semantic_layer_configs",
                "semantic_models",
                "sources",
                "unit_tests",
                "version",
            },
            base,
            diagnostics,
            "dbt",
        )
    _unique([dataset.name for dataset in datasets], "dataset")
    _unique([metric.name for metric in metrics], "metric")
    metrics = _qualify_measures(metrics, measure_inputs)
    if not datasets and not metrics:
        diagnostic(
            diagnostics,
            "error",
            "metricflow_models_missing",
            "No semantic_models, models or metrics were found.",
            "/",
        )
    model = SemanticModel(
        id=model_id,
        name=name,
        source_reference="/",
        datasets=tuple(datasets),
        relationships=(),
        metrics=tuple(metrics),
    )
    version = "+".join(sorted(layouts)) or "metrics"
    return ParsedSemantics(version, (model,))


def _semantic_model(
    entry: dict[str, Any],
    reference: str,
    model_id: str,
    diagnostics: list[SemanticDiagnostic],
) -> tuple[SemanticDataset, tuple[SemanticMetric, ...]]:
    name = _S.string(entry, "name", reference)
    dataset_id = f"{model_id}/{target_id('dataset', name)}"
    defaults = _S.mapping(entry.get("defaults"), f"{reference}/defaults")
    fields: list[SemanticField] = []
    primary: list[str] = []
    for key in ("entities", "dimensions"):
        for index, raw in enumerate(_S.object_list(entry.get(key), f"{reference}/{key}")):
            field = _field(raw, f"{reference}/{key}/{index}", dataset_id, key, diagnostics)
            fields.append(field)
            if key == "entities" and raw.get("type") == "primary":
                primary.append(field.name)
    _unique([field.name for field in fields], f"field in {name}")
    measures = tuple(
        _measure(
            raw,
            f"{reference}/measures/{index}",
            model_id,
            name,
            defaults.get("agg_time_dimension"),
            diagnostics,
        )
        for index, raw in enumerate(_S.object_list(entry.get("measures"), f"{reference}/measures"))
    )
    meta = _S.mapping(entry.get("meta"), f"{reference}/meta")
    if meta.get("segments"):
        preserved(f"{reference}/meta/segments", "Segments remain source evidence.", diagnostics)
    unknown_keys(
        entry,
        {
            "config",
            "defaults",
            "description",
            "dimensions",
            "entities",
            "label",
            "measures",
            "meta",
            "model",
            "name",
            "primary_entity",
        },
        reference,
        diagnostics,
        "MetricFlow",
    )
    model_ref = _S.string(entry, "model", reference)
    match = _REF.fullmatch(model_ref)
    if match is None:
        diagnostic(
            diagnostics,
            "warning",
            "metricflow_model_reference_opaque",
            "The semantic model's model is not a plain ref(); it stays verbatim.",
            f"{reference}/model",
        )
    dataset = SemanticDataset(
        id=dataset_id,
        name=name,
        source_reference=reference,
        source=match.group(1) if match else model_ref,
        fields=tuple(fields),
        description=_S.optional_string(entry.get("description"), f"{reference}/description"),
        primary_key=tuple(primary),
        label=_S.optional_string(entry.get("label"), f"{reference}/label"),
    )
    return dataset, measures


def _field(
    raw: dict[str, Any],
    reference: str,
    dataset_id: str,
    key: str,
    diagnostics: list[SemanticDiagnostic],
) -> SemanticField:
    name = _S.string(raw, "name", reference)
    expression = str(raw.get("expr") if raw.get("expr") is not None else name).strip()
    params = _S.mapping(raw.get("type_params"), f"{reference}/type_params")
    is_time = raw.get("type") == "time" if key == "dimensions" else None
    unknown_keys(
        raw,
        {
            "config",
            "description",
            "expr",
            "is_partition",
            "label",
            "meta",
            "name",
            "role",
            "type",
            "type_params",
        },
        reference,
        diagnostics,
        "MetricFlow",
    )
    return SemanticField(
        id=f"{dataset_id}/{target_id('field', name)}",
        name=name,
        source_reference=reference,
        description=_S.optional_string(raw.get("description"), f"{reference}/description"),
        data_type=_S.optional_string(params.get("time_granularity"), f"{reference}/type_params"),
        is_time=is_time or None,
        expressions=(SemanticExpression(dialect=SQL_DIALECT, expression=expression),),
        label=_S.optional_string(raw.get("label"), f"{reference}/label"),
        dependencies=(
            ()
            if sole_column(expression) is not None
            else dependencies(sql_references(expression), evidence="parsed")
        ),
    )


def _measure(
    raw: dict[str, Any],
    reference: str,
    model_id: str,
    dataset: str,
    default_time: object,
    diagnostics: list[SemanticDiagnostic],
) -> SemanticMetric:
    local = _S.string(raw, "name", reference)
    agg = _S.string(raw, "agg", reference)
    expression = str(raw.get("expr") if raw.get("expr") is not None else local).strip()
    meta = _S.mapping(raw.get("meta"), f"{reference}/meta")
    filters = _S.string_list(meta.get("filters"), f"{reference}/meta/filters")
    non_additive = _S.mapping(
        raw.get("non_additive_dimension"),
        f"{reference}/non_additive_dimension",
    )
    time_aggregation = (
        _WINDOW_CHOICE.get(str(non_additive.get("window_choice") or "min"))
        if non_additive
        else None
    )
    pairs = tuple(pair for text in (expression, *filters) for pair in sql_references(text))
    unknown_keys(
        raw,
        {
            "agg",
            "agg_params",
            "agg_time_dimension",
            "config",
            "create_metric",
            "description",
            "expr",
            "label",
            "meta",
            "name",
            "non_additive_dimension",
        },
        reference,
        diagnostics,
        "MetricFlow",
    )
    qualified = f"{dataset}.{local}"
    return SemanticMetric(
        id=f"{model_id}/{target_id('metric', qualified)}",
        name=qualified,
        source_reference=reference,
        description=_S.optional_string(raw.get("description"), f"{reference}/description"),
        expressions=(SemanticExpression(dialect=SQL_DIALECT, expression=expression),),
        label=_S.optional_string(raw.get("label"), f"{reference}/label"),
        dataset=dataset,
        kind="measure",
        source_aggregation=agg,
        aggregation=aggregation_rule(agg, time_aggregation=time_aggregation),
        filters=filters,
        time_dimension=_S.optional_string(
            raw.get("agg_time_dimension") or default_time,
            f"{reference}/agg_time_dimension",
        ),
        dependencies=dependencies(pairs, evidence="parsed"),
    )


def _dbt_model(
    entry: dict[str, Any],
    reference: str,
    model_id: str,
    diagnostics: list[SemanticDiagnostic],
    measure_inputs: dict[str, tuple[str, ...]],
) -> tuple[SemanticDataset, tuple[SemanticMetric, ...]]:
    name = _S.string(entry, "name", reference)
    dataset_id = f"{model_id}/{target_id('dataset', name)}"
    fields: list[SemanticField] = []
    primary: list[str] = []
    columns = _S.object_list(entry.get("columns"), f"{reference}/columns")
    for index, column in enumerate(columns):
        column_reference = f"{reference}/columns/{index}"
        column_name = _S.string(column, "name", column_reference)
        entity = _S.mapping(column.get("entity"), f"{column_reference}/entity")
        dimension = _S.mapping(column.get("dimension"), f"{column_reference}/dimension")
        semantic_name = str(dimension.get("name") or entity.get("name") or column_name).strip()
        unknown_keys(
            column,
            {
                "config",
                "constraints",
                "data_tests",
                "data_type",
                "description",
                "dimension",
                "entity",
                "granularity",
                "meta",
                "name",
                "quote",
                "tags",
                "tests",
            },
            column_reference,
            diagnostics,
            "dbt",
        )
        fields.append(
            SemanticField(
                id=f"{dataset_id}/{target_id('field', semantic_name)}",
                name=semantic_name,
                source_reference=column_reference,
                description=_S.optional_string(
                    column.get("description"),
                    f"{column_reference}/description",
                ),
                data_type=_S.optional_string(column.get("data_type"), column_reference),
                is_time=True if dimension.get("type") == "time" else None,
                expressions=(SemanticExpression(dialect=SQL_DIALECT, expression=column_name),),
            )
        )
        if entity.get("type") == "primary":
            primary.append(semantic_name)
    _unique([field.name for field in fields], f"field in {name}")
    semantic = entry.get("semantic_model")
    enabled = semantic is True or (isinstance(semantic, dict) and semantic.get("enabled", True))
    metrics = tuple(
        _metric(raw, f"{reference}/metrics/{index}", model_id, name, diagnostics, measure_inputs)
        for index, raw in enumerate(_S.object_list(entry.get("metrics"), f"{reference}/metrics"))
    )
    if not enabled:
        preserved(
            reference,
            "dbt model has no enabled semantic_model; its columns are read as documentation.",
            diagnostics,
        )
    unknown_keys(
        entry,
        {*_DBT_KEYS, "agg_time_dimension", "derived_semantics", "metrics", "semantic_model"},
        reference,
        diagnostics,
        "dbt",
    )
    dataset = SemanticDataset(
        id=dataset_id,
        name=name,
        source_reference=reference,
        source=name,
        fields=tuple(fields),
        description=_S.optional_string(entry.get("description"), f"{reference}/description"),
        primary_key=tuple(primary),
    )
    return dataset, tuple(
        metric if metric.time_dimension else _with_time(metric, entry.get("agg_time_dimension"))
        for metric in metrics
    )


def _metric(
    raw: dict[str, Any],
    reference: str,
    model_id: str,
    dataset: str | None,
    diagnostics: list[SemanticDiagnostic],
    measure_inputs: dict[str, tuple[str, ...]],
) -> SemanticMetric:
    name = _S.string(raw, "name", reference)
    kind = str(raw.get("type") or "simple").strip()
    params = {
        **{key: raw[key] for key in _METRIC_PARAMS if key in raw},
        **_S.mapping(raw.get("type_params"), f"{reference}/type_params"),
    }
    declared: list[tuple[str, str]] = []
    measures: list[str] = []
    if "measure" in params:
        measures.append(_input_name(params["measure"], f"{reference}/measure"))
    conversion = _S.mapping(
        params.get("conversion_type_params"), f"{reference}/conversion_type_params"
    )
    for key in ("base_measure", "conversion_measure"):
        if key in conversion:
            measures.append(_input_name(conversion[key], f"{reference}/{key}"))
    declared.extend(("metric", item) for item in measures)
    for key in ("numerator", "denominator"):
        if key in params:
            declared.append(("metric", _input_name(params[key], f"{reference}/{key}")))
    for key in ("metrics", "input_metrics"):
        value = params.get(key)
        if isinstance(value, list):
            for position, item in enumerate(value):
                declared.append(("metric", _input_name(item, f"{reference}/{key}/{position}")))
    filters = _filters(raw.get("filter"), f"{reference}/filter")
    measure_spec = params.get("measure")
    if isinstance(measure_spec, dict):
        filters = (*filters, *_filters(measure_spec.get("filter"), f"{reference}/measure/filter"))
    parsed: list[tuple[str, str]] = [
        pair for text in filters for pair in metricflow_filter_references(text)
    ]
    agg = params.get("agg")
    token = str(agg) if agg is not None else ("ratio" if kind == "ratio" else None)
    if kind == "derived" or (kind == "simple" and agg is not None):
        expression_text = _S.text(params.get("expr", "1"), f"{reference}/expr")
        expression = SemanticExpression(dialect=SQL_DIALECT, expression=expression_text)
        if not declared:
            parsed.extend(sql_references(expression_text))
    else:
        expression = SemanticExpression(
            dialect=PARAMS_DIALECT,
            expression=json.dumps(params, ensure_ascii=False, sort_keys=True, default=str),
        )
    unknown_keys(
        raw,
        {
            "agg",
            "config",
            "denominator",
            "description",
            "expr",
            "filter",
            "input_metrics",
            "join_to_timespine",
            "label",
            "measure",
            "meta",
            "metrics",
            "name",
            "numerator",
            "time_granularity",
            "type",
            "type_params",
            "window",
        },
        reference,
        diagnostics,
        "MetricFlow",
    )
    if kind not in _METRIC_TYPES:
        diagnostic(
            diagnostics,
            "warning",
            "metricflow_metric_type_unknown",
            f"Metric type {kind!r} is not a MetricFlow type; its inputs stay unclassified.",
            f"{reference}/type",
        )
    metric_id = f"{model_id}/{target_id('metric', name)}"
    if measures:
        measure_inputs[metric_id] = tuple(dict.fromkeys(measures))
    found: list[SemanticDependency] = [
        *dependencies(tuple(declared), evidence="declared"),
        *dependencies(tuple(parsed), evidence="parsed"),
    ]
    return SemanticMetric(
        id=metric_id,
        name=name,
        source_reference=reference,
        description=_S.optional_string(raw.get("description"), f"{reference}/description"),
        expressions=(expression,),
        label=_S.optional_string(raw.get("label"), f"{reference}/label"),
        dataset=dataset,
        kind=kind if kind in _METRIC_TYPES else None,
        source_aggregation=token,
        aggregation=aggregation_rule(token),
        filters=filters,
        dependencies=_deduplicated(found),
    )


_METRIC_TYPES = frozenset({"simple", "ratio", "derived", "cumulative", "conversion"})


def _qualify_measures(
    metrics: list[SemanticMetric],
    measure_inputs: dict[str, tuple[str, ...]],
) -> list[SemanticMetric]:
    """``type_params.measure`` names a measure, never a same-named metric: point it at the
    one semantic-model measure of that name, so ``revenue`` (metric) depends on
    ``orders.revenue`` (measure) instead of on itself."""
    owners: dict[str, list[str]] = {}
    for metric in metrics:
        if metric.kind == "measure" and metric.dataset:
            owners.setdefault(metric.name[len(metric.dataset) + 1 :], []).append(metric.name)
    result: list[SemanticMetric] = []
    for metric in metrics:
        names = measure_inputs.get(metric.id, ())
        mapping = {name: owners[name][0] for name in names if len(owners.get(name, ())) == 1}
        if mapping:
            metric = replace(
                metric,
                dependencies=_deduplicated(
                    [
                        replace(item, reference=mapping[item.reference])
                        if item.kind == "metric" and item.reference in mapping
                        else item
                        for item in metric.dependencies
                    ]
                ),
            )
        result.append(metric)
    return result


def _input_name(value: object, reference: str) -> str:
    if isinstance(value, dict):
        return _S.string(value, "name", reference)
    return _S.text(value, reference)


def _filters(value: object, reference: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value.strip(),) if value.strip() else ()
    return _S.string_list(value, reference)


def _with_time(metric: SemanticMetric, value: object) -> SemanticMetric:
    return replace(metric, time_dimension=str(value).strip()) if isinstance(value, str) else metric


def _deduplicated(items: list[SemanticDependency]) -> tuple[SemanticDependency, ...]:
    seen: set[tuple[str, str]] = set()
    result: list[SemanticDependency] = []
    for item in items:
        key = (item.kind, item.reference)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return tuple(result)


def _unique(names: list[str], label: str) -> None:
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        _S.fail(f"{label} names must be unique: {', '.join(duplicates)}")
