"""Declarative adapter for company-owned metric glossaries in CSV or JSON.

A mapping file (``mapping.yaml``, ``mapping.json`` or ``*.mapping.yaml``) names the input file,
the identity columns and which column holds which attribute. Every row becomes one metric whose
ID is built from the identity columns, so the same label in two departments stays two metrics.
A row's ``binding`` columns name the physical object and column it is computed from; an optional
second file lists further inputs, one dependency per row. Example::

    source_id: klinik_glossar
    input: {kind: csv, file: kennzahlen.csv, delimiter: ";"}
    identity: [standort, kennzahl_id]
    fields: {name: name_de, description: definition, expression: formel, dialect: dialekt,
             grain: bezugsebene, owner: fachbereich, unit: einheit, aggregation: aggregation}
    binding: {object: tabelle, field: spalte}
    dependencies:
      input: {kind: csv, file: abhaengigkeiten.csv, delimiter: ";"}
      metric: [standort, kennzahl_id]
      object: tabelle
      field: spalte
      depends_on: [basis_standort, basis_kennzahl_id]
    write: {mode: propose, allow: [description]}
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any

from tarel.semantics.aggregation import aggregation_rule
from tarel.semantics.model import (
    SemanticDataset,
    SemanticDependency,
    SemanticDiagnostic,
    SemanticExpression,
    SemanticField,
    SemanticMetric,
    SemanticModel,
)
from tarel.semantics.reader_support import ParsedSemantics, Strict, diagnostic, target_id
from tarel.semantics.source import SemanticSourceBundle, SemanticSourceFile
from tarel.semantics.structured import load_structured_mapping

_S = Strict("invalid_semantic_mapping", "Semantic mapping")
_ATTRIBUTES = frozenset(
    {
        "aggregation",
        "description",
        "dialect",
        "expression",
        "grain",
        "label",
        "name",
        "owner",
        "synonyms",
        "unit",
    }
)
_MAPPING_NAMES = frozenset({"mapping.yaml", "mapping.yml", "mapping.json"})
_MAPPING_SUFFIXES = (".mapping.yaml", ".mapping.yml", ".mapping.json")


@dataclass(frozen=True, slots=True)
class MappingInput:
    path: str
    kind: str
    delimiter: str


@dataclass(frozen=True, slots=True)
class Mapping:
    path: str
    source_id: str
    description: str | None
    input: MappingInput
    identity: tuple[str, ...]
    attributes: dict[str, str]
    binding_object: str | None
    binding_field: str | None
    synonym_separator: str
    dependencies: dict[str, Any]
    write_allow: tuple[str, ...]


def mapping_file(source: SemanticSourceBundle) -> SemanticSourceFile:
    candidates = [
        item
        for item in source.files
        if PurePosixPath(item.path).name.casefold() in _MAPPING_NAMES
        or PurePosixPath(item.path).name.casefold().endswith(_MAPPING_SUFFIXES)
    ]
    if len(candidates) != 1:
        _S.fail("bundle requires exactly one mapping file (mapping.yaml or *.mapping.yaml).")
    return candidates[0]


def load_mapping(source: SemanticSourceBundle) -> Mapping:
    item = mapping_file(source)
    root = load_structured_mapping(
        item.content,
        error_code="invalid_semantic_mapping",
        label="Mapping",
    )
    fields = _S.mapping(root.get("fields"), "/fields")
    unknown = set(fields) - _ATTRIBUTES
    if unknown:
        _S.fail("fields names unsupported attributes: " + ", ".join(sorted(unknown)))
    if "name" not in fields:
        _S.fail("fields.name is required.")
    binding = _S.mapping(root.get("binding"), "/binding")
    write = _S.mapping(root.get("write"), "/write")
    allow = _S.string_list(write.get("allow", ["description"]), "/write/allow")
    if set(allow) - {"description", "synonyms"}:
        _S.fail("write.allow may name description and synonyms only.")
    return Mapping(
        path=item.path,
        source_id=_S.string(root, "source_id", ""),
        description=_S.optional_string(root.get("description"), "/description"),
        input=_input(root.get("input"), "/input", item.path),
        identity=_S.string_list(root.get("identity"), "/identity"),
        attributes={key: _S.text(value, f"/fields/{key}") for key, value in fields.items()},
        binding_object=_S.optional_string(binding.get("object"), "/binding/object"),
        binding_field=_S.optional_string(binding.get("field"), "/binding/field"),
        synonym_separator=str(root.get("synonym_separator") or "|"),
        dependencies=_S.mapping(root.get("dependencies"), "/dependencies"),
        write_allow=allow,
    )


def read_rows(source: SemanticSourceBundle, spec: MappingInput) -> list[dict[str, str]]:
    item = next((entry for entry in source.files if entry.path == spec.path), None)
    if item is None:
        _S.fail(f"input file is not in the bundle: {spec.path}")
    content = item.content.lstrip("\ufeff")
    if spec.kind == "csv":
        reader = csv.DictReader(io.StringIO(content, newline=""), delimiter=spec.delimiter)
        if not reader.fieldnames:
            _S.fail(f"CSV input has no header: {spec.path}")
        return [{key: (value or "").strip() for key, value in row.items() if key} for row in reader]
    try:
        payload = json.loads(content)
    except json.JSONDecodeError as exc:
        _S.fail(f"JSON input is not valid JSON ({exc.msg}, line {exc.lineno}): {spec.path}")
    rows = payload.get("rows") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        _S.fail(f"JSON input must be a list of objects or {{rows: [...]}}: {spec.path}")
    return [
        {str(key): "" if value is None else str(value).strip() for key, value in row.items()}
        for row in rows
    ]


def read_declarative(
    name: str,
    source: SemanticSourceBundle,
    diagnostics: list[SemanticDiagnostic],
) -> ParsedSemantics:
    mapping = load_mapping(source)
    model_id = target_id("model", mapping.source_id)
    rows = read_rows(source, mapping.input)
    columns_by_object: dict[str, list[str]] = {}
    metrics: list[SemanticMetric] = []
    identities: dict[str, int] = {}
    for index, row in enumerate(rows):
        reference = f"{mapping.input.path}#/rows/{index}"
        identity = _identity(row, mapping.identity, reference, diagnostics)
        if identity is None:
            continue
        if identity in identities:
            diagnostic(
                diagnostics,
                "error",
                "mapping_identity_duplicate",
                f"Identity {identity} repeats row {identities[identity]}.",
                reference,
            )
            continue
        identities[identity] = index
        label = row.get(mapping.attributes["name"], "")
        if not label:
            diagnostic(diagnostics, "error", "mapping_name_missing", "Row has no name.", reference)
            continue
        found: list[SemanticDependency] = []
        obj = row.get(mapping.binding_object or "", "") if mapping.binding_object else ""
        column = row.get(mapping.binding_field or "", "") if mapping.binding_field else ""
        if obj and column:
            columns_by_object.setdefault(obj, []).append(column)
            found.append(
                SemanticDependency(kind="column", reference=f"{obj}.{column}", evidence="declared")
            )
        metrics.append(
            _metric(mapping, row, identity, label, obj or None, model_id, reference, found)
        )
    by_identity = {metric.name: index for index, metric in enumerate(metrics)}
    extra = _dependency_rows(source, mapping, diagnostics)
    for dependent, dependency, dependency_object, dependency_column in extra:
        position = by_identity.get(dependent)
        if position is None:
            diagnostic(
                diagnostics,
                "warning",
                "mapping_dependency_unknown_metric",
                f"Dependency row names an unknown metric: {dependent}",
                mapping.dependencies.get("_reference", "/dependencies"),
            )
            continue
        if dependency_object and dependency_column:
            columns_by_object.setdefault(dependency_object, []).append(dependency_column)
        metric = metrics[position]
        if all(item.reference != dependency.reference for item in metric.dependencies):
            metrics[position] = _with_dependency(metric, dependency)
    datasets = tuple(
        SemanticDataset(
            id=f"{model_id}/{target_id('dataset', obj)}",
            name=obj,
            source_reference=f"{mapping.path}#/binding/{obj}",
            source=obj,
            fields=tuple(
                SemanticField(
                    id=f"{model_id}/{target_id('dataset', obj)}/{target_id('field', column)}",
                    name=column,
                    source_reference=f"{mapping.path}#/binding/{obj}/{column}",
                    expressions=(SemanticExpression(dialect="column", expression=column),),
                )
                for column in dict.fromkeys(columns)
            ),
        )
        for obj, columns in sorted(columns_by_object.items())
    )
    model = SemanticModel(
        id=model_id,
        name=mapping.source_id,
        source_reference=mapping.path,
        datasets=datasets,
        relationships=(),
        metrics=tuple(metrics),
        description=mapping.description,
    )
    return ParsedSemantics(f"mapping-{mapping.input.kind}", (model,))


def _metric(
    mapping: Mapping,
    row: dict[str, str],
    identity: str,
    label: str,
    dataset: str | None,
    model_id: str,
    reference: str,
    found: list[SemanticDependency],
) -> SemanticMetric:
    def value(attribute: str) -> str | None:
        column = mapping.attributes.get(attribute)
        return row.get(column, "").strip() or None if column else None

    expression = value("expression")
    token = value("aggregation")
    synonyms = value("synonyms")
    return SemanticMetric(
        id=f"{model_id}/{target_id('metric', identity)}",
        name=identity,
        source_reference=reference,
        description=value("description"),
        synonyms=tuple(
            dict.fromkeys(
                part.strip()
                for part in (synonyms or "").split(mapping.synonym_separator)
                if part.strip()
            )
        ),
        expressions=(
            (SemanticExpression(dialect=value("dialect") or "text", expression=expression),)
            if expression
            else ()
        ),
        label=value("label") or label,
        dataset=dataset,
        source_aggregation=token,
        aggregation=aggregation_rule(token),
        grain=value("grain"),
        unit=value("unit"),
        owner=value("owner"),
        dependencies=tuple(found),
    )


def _dependency_rows(
    source: SemanticSourceBundle,
    mapping: Mapping,
    diagnostics: list[SemanticDiagnostic],
) -> list[tuple[str, SemanticDependency, str | None, str | None]]:
    spec = mapping.dependencies
    if not spec:
        return []
    dependency_input = _input(spec.get("input"), "/dependencies/input", mapping.path)
    metric_columns = _S.string_list(spec.get("metric"), "/dependencies/metric")
    depends_on = _S.string_list(spec.get("depends_on"), "/dependencies/depends_on")
    object_column = _S.optional_string(spec.get("object"), "/dependencies/object")
    field_column = _S.optional_string(spec.get("field"), "/dependencies/field")
    found: list[tuple[str, SemanticDependency, str | None, str | None]] = []
    for index, row in enumerate(read_rows(source, dependency_input)):
        reference = f"{dependency_input.path}#/rows/{index}"
        identity = _identity(row, metric_columns, reference, diagnostics)
        if identity is None:
            continue
        upstream = _identity(row, depends_on, reference, None) if depends_on else None
        obj = row.get(object_column or "", "") if object_column else ""
        column = row.get(field_column or "", "") if field_column else ""
        if upstream:
            dependency = SemanticDependency(kind="metric", reference=upstream, evidence="declared")
            found.append((identity, dependency, None, None))
        elif obj and column:
            found.append(
                (
                    identity,
                    SemanticDependency(
                        kind="column",
                        reference=f"{obj}.{column}",
                        evidence="declared",
                    ),
                    obj,
                    column,
                )
            )
        else:
            diagnostic(
                diagnostics,
                "warning",
                "mapping_dependency_incomplete",
                "Dependency row names neither an input metric nor an object and column.",
                reference,
            )
    return found


def _identity(
    row: dict[str, str],
    columns: tuple[str, ...],
    reference: str,
    diagnostics: list[SemanticDiagnostic] | None,
) -> str | None:
    values = [row.get(column, "").strip() for column in columns]
    if not columns or any(not value for value in values):
        if diagnostics is not None:
            diagnostic(
                diagnostics,
                "error",
                "mapping_identity_missing",
                "Row is missing an identity value: " + ", ".join(columns),
                reference,
            )
        return None
    if len(values) == 1:
        return values[0]
    # Escaped components keep ("a/b", "c") and ("a", "b/c") apart.
    return "/".join(value.replace("%", "%25").replace("/", "%2F") for value in values)


def _input(value: object, reference: str, mapping_path: str) -> MappingInput:
    spec = _S.mapping(value, reference)
    kind = _S.string(spec, "kind", reference)
    if kind not in {"csv", "json"}:
        _S.fail(f"input kind must be csv or json: {reference}")
    file_name = _S.string(spec, "file", reference)
    folder = PurePosixPath(mapping_path).parent
    path = (folder / file_name).as_posix() if str(folder) != "." else file_name
    delimiter = str(spec.get("delimiter") or ",")
    if len(delimiter) != 1:
        _S.fail(f"delimiter must be one character: {reference}")
    return MappingInput(path=path, kind=kind, delimiter=delimiter)


def _with_dependency(metric: SemanticMetric, dependency: SemanticDependency) -> SemanticMetric:
    return replace(metric, dependencies=(*metric.dependencies, dependency))
