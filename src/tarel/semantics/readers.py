"""Registry of semantic-model formats and the shared import pipeline.

Every reader turns a source bundle into normalized models plus diagnostics. The pipeline then
resolves dependencies inside each model, binds against the selected graph (or leaves the import
unbound) and builds the persisted document. ``writeback`` names the documentation fields the
span writer can patch in that format; formats without it support proposals only.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from tarel.graph.contracts import GraphDocument
from tarel.semantics.bindings import bind_semantic_models
from tarel.semantics.contracts import (
    SemanticBindingOverride,
    SemanticFailure,
    SemanticImportDocument,
    SemanticOrigin,
    validate_semantic_import,
)
from tarel.semantics.cube import read_cube
from tarel.semantics.declarative import read_declarative
from tarel.semantics.dependencies import resolve_model_dependencies
from tarel.semantics.lookml import read_lookml
from tarel.semantics.malloy import read_malloy
from tarel.semantics.metricflow import read_metricflow
from tarel.semantics.model import SemanticDiagnostic, model_targets
from tarel.semantics.ossie import read_ossie
from tarel.semantics.reader_support import ParsedSemantics
from tarel.semantics.sml import read_sml
from tarel.semantics.snowflake import read_snowflake
from tarel.semantics.source import SemanticSourceBundle
from tarel.semantics.tabular import read_model_bim, read_tmdl

Reader = Callable[[str, SemanticSourceBundle, list[SemanticDiagnostic]], ParsedSemantics]
_YAML = frozenset({".yaml", ".yml"})


@dataclass(frozen=True, slots=True)
class SemanticFormat:
    name: str
    label: str
    aliases: tuple[str, ...]
    suffixes: frozenset[str]
    layout: str
    read: Reader
    writeback: tuple[str, ...]
    export: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "aliases": list(self.aliases),
            "export": self.export,
            "label": self.label,
            "layout": self.layout,
            "name": self.name,
            "suffixes": sorted(self.suffixes),
            "writeback": list(self.writeback),
        }


FORMATS: tuple[SemanticFormat, ...] = (
    SemanticFormat(
        "apache-ossie", "Apache Ossie 0.3 (flat) and legacy semantic_model", ("ossie",),
        frozenset({".json", *_YAML}), "file", read_ossie, ("description", "synonyms"), True,
    ),
    SemanticFormat(
        "cube", "Cube YAML data model", ("cube-yaml",), _YAML, "bundle", read_cube,
        ("description",), True,
    ),
    SemanticFormat(
        "metricflow", "dbt MetricFlow and dbt model semantics", ("dbt", "dbt-metricflow"),
        _YAML, "bundle", read_metricflow, ("description",), False,
    ),
    SemanticFormat(
        "sml", "Semantic Modeling Language (SML)", (), _YAML, "bundle", read_sml,
        ("description",), False,
    ),
    SemanticFormat(
        "snowflake", "Snowflake semantic view / Cortex Analyst YAML",
        ("snowflake-semantic-view", "cortex-analyst"), _YAML, "file", read_snowflake,
        ("description", "synonyms"), True,
    ),
    SemanticFormat(
        "lookml", "LookML views and explores (subset)", (), frozenset({".lkml", ".lookml"}),
        "bundle", read_lookml, (), False,
    ),
    SemanticFormat(
        "malloy", "Malloy sources (subset)", (), frozenset({".malloy"}), "bundle", read_malloy,
        (), False,
    ),
    SemanticFormat(
        "model-bim", "Tabular Model.bim (TMSL JSON)", ("tmsl", "bim"),
        frozenset({".bim", ".json"}), "file", read_model_bim, ("description",), False,
    ),
    SemanticFormat(
        "tmdl", "Tabular TMDL folder (subset)", (), frozenset({".tmdl"}), "bundle", read_tmdl,
        (), False,
    ),
    SemanticFormat(
        "declarative", "Declarative CSV/JSON glossary mapping", ("mapping",),
        frozenset({".csv", ".json", *_YAML}), "bundle", read_declarative,
        ("description", "synonyms"), False,
    ),
)
_BY_NAME = {
    key: item for item in FORMATS for key in (item.name, *item.aliases)
}


def semantic_format(value: str) -> SemanticFormat:
    try:
        return _BY_NAME[value.casefold()]
    except KeyError as exc:
        raise SemanticFailure(
            "unsupported_semantic_format",
            f"Unsupported semantic format: {value}",
        ) from exc


def normalize_semantic_format(value: str) -> str:
    return semantic_format(value).name


def semantic_source_suffixes(format_name: str) -> frozenset[str]:
    return semantic_format(format_name).suffixes


def format_choices() -> tuple[str, ...]:
    return tuple(sorted(_BY_NAME))


def read_semantic_import(
    name: str,
    *,
    graph: GraphDocument | None,
    source: SemanticSourceBundle,
    format_name: str,
    overrides: tuple[SemanticBindingOverride, ...] = (),
    origin: SemanticOrigin | None = None,
) -> SemanticImportDocument:
    selected = semantic_format(format_name)
    diagnostics: list[SemanticDiagnostic] = []
    parsed = selected.read(name, source, diagnostics)
    models = tuple(resolve_model_dependencies(model) for model in parsed.models)
    # An override whose target vanished from the source is dropped here; the refresh reports it.
    bindable = {
        target.id
        for kind, target in model_targets(models)
        if kind in {"dataset", "field", "relationship"}
    }
    overrides = tuple(item for item in overrides if item.target_id in bindable)
    models = bind_semantic_models(models, graph, diagnostics, overrides)
    document = SemanticImportDocument(
        name=name,
        graph_name=graph.name if graph is not None else None,
        format_name=selected.name,
        format_version=parsed.format_version,
        snapshot=source.snapshot,
        models=models,
        diagnostics=tuple(diagnostics),
        binding_overrides=overrides,
        origin=origin,
    )
    validate_semantic_import(document)
    return document
