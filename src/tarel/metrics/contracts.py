"""Scoped metrics: descriptive metadata over measures that already exist in a source system.

A scoped metric names one existing measure (a table or view and its fields), says in which part
of a workspace that meaning holds, and how the measure may be aggregated. TAREL never computes
it; the source keeps the calculation. The same business term may mean different things in
different zones, so a concept key may repeat across scopes, but each scope has at most one
canonical definition of a concept.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, NoReturn

from tarel.errors import TarelError
from tarel.metric_semantics import AggregationRule, MetricSemanticsFailure

SCOPED_METRIC_CONTRACT_VERSION = "tarel.scoped-metrics.v0.1.experimental"
SCOPE_KINDS = ("workspace", "system", "zone")
AUTHORITIES = ("canonical", "operational", "alternative", "raw_input", "deprecated")
METRIC_STATES = ("draft", "validated", "rejected")
PROVENANCES = ("human", "agent")
MAX_BOUND_FIELDS = 8

METRIC_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
CONCEPT_KEY = re.compile(r"^[a-z0-9][a-z0-9_]{0,63}$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class MetricFailure(TarelError):
    """Raised when a scoped-metric operation is rejected."""


@dataclass(frozen=True, slots=True)
class MetricScope:
    """The whole workspace, one system, or one zone of a system."""

    kind: str
    system: str | None = None
    zone: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in SCOPE_KINDS:
            _invalid("invalid_metric_scope", f"Unknown scope kind: {self.kind!r}.")
        if self.kind == "workspace" and (self.system is not None or self.zone is not None):
            _invalid("invalid_metric_scope", "A workspace scope names no system or zone.")
        if self.kind in ("system", "zone") and not _is_name(self.system):
            _invalid("invalid_metric_scope", "System and zone scopes require a system name.")
        if self.kind == "system" and self.zone is not None:
            _invalid("invalid_metric_scope", "A system scope names no zone.")
        if self.kind == "zone" and not _is_name(self.zone):
            _invalid("invalid_metric_scope", "A zone scope requires a zone name.")

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.kind, self.system or "", self.zone or "")

    @property
    def label(self) -> str:
        if self.kind == "zone":
            return f"zone {self.system}:{self.zone}"
        if self.kind == "system":
            return f"system {self.system}"
        return "workspace"

    def contains(self, other: MetricScope) -> bool:
        """Whether ``other`` lies inside this scope: a system contains its zones."""
        if self.kind == "workspace":
            return True
        if self.kind == "system":
            return other.kind in ("system", "zone") and other.system == self.system
        return other == self

    def to_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "system": self.system, "zone": self.zone}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MetricScope:
        _fields(data, {"kind", "system", "zone"}, "metric scope")
        return cls(kind=data["kind"], system=data["system"], zone=data["zone"])


@dataclass(frozen=True, slots=True)
class MetricBinding:
    """The existing table or view and the fields the metric describes, by name.

    ``object_schema_hash`` is the typed field schema of the object when the metric was pinned;
    ``tarel metric check`` reports when it changed.
    """

    graph: str
    object_id: str
    object_label: str
    fields: tuple[str, ...]
    time_field: str | None = None
    currency_field: str | None = None
    weight_field: str | None = None
    object_schema_hash: str | None = None

    def __post_init__(self) -> None:
        if not _is_name(self.graph):
            _invalid("invalid_metric_binding", "A binding requires a graph name.")
        for reference, name in ((self.object_id, "object_id"), (self.object_label, "object")):
            if not _is_reference(reference):
                _invalid("invalid_metric_binding", f"A binding requires a bounded {name}.")
        if (
            not isinstance(self.fields, tuple)
            or not 1 <= len(self.fields) <= MAX_BOUND_FIELDS
            or not all(_is_reference(item) for item in self.fields)
            or len({item.casefold() for item in self.fields}) != len(self.fields)
        ):
            _invalid(
                "invalid_metric_binding",
                f"A binding names 1 to {MAX_BOUND_FIELDS} distinct fields.",
            )
        for value in (self.time_field, self.currency_field, self.weight_field):
            if value is not None and not _is_reference(value):
                _invalid("invalid_metric_binding", "Helper fields must be bounded field names.")
        if self.object_schema_hash is not None and not (
            isinstance(self.object_schema_hash, str) and _SHA256.fullmatch(self.object_schema_hash)
        ):
            _invalid("invalid_metric_binding", "object_schema_hash must be a SHA-256 hash.")

    @property
    def referenced_fields(self) -> tuple[str, ...]:
        helpers = (self.time_field, self.currency_field, self.weight_field)
        extra = tuple(item for item in helpers if item is not None and item not in self.fields)
        return (*self.fields, *dict.fromkeys(extra))

    def to_dict(self) -> dict[str, object]:
        return {
            "graph": self.graph,
            "object_id": self.object_id,
            "object": self.object_label,
            "fields": list(self.fields),
            "time_field": self.time_field,
            "currency_field": self.currency_field,
            "weight_field": self.weight_field,
            "object_schema_hash": self.object_schema_hash,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MetricBinding:
        _fields(
            data,
            {
                "graph",
                "object_id",
                "object",
                "fields",
                "time_field",
                "currency_field",
                "weight_field",
                "object_schema_hash",
            },
            "metric binding",
        )
        if not isinstance(data["fields"], list):
            _invalid("invalid_metric_binding", "Binding fields must be an array.")
        return cls(
            graph=data["graph"],
            object_id=data["object_id"],
            object_label=data["object"],
            fields=tuple(data["fields"]),
            time_field=data["time_field"],
            currency_field=data["currency_field"],
            weight_field=data["weight_field"],
            object_schema_hash=data["object_schema_hash"],
        )


@dataclass(frozen=True, slots=True)
class MetricReview:
    decision: str
    reason: str
    source: str = "human"

    def __post_init__(self) -> None:
        if self.decision not in ("approve", "reject") or self.source != "human":
            _invalid("invalid_metric", "A metric review is an explicit human approve or reject.")
        _text(self.reason, 1000, "review reason")

    def to_dict(self) -> dict[str, str]:
        return {"decision": self.decision, "reason": self.reason, "source": self.source}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MetricReview:
        _fields(data, {"decision", "reason", "source"}, "metric review")
        return cls(decision=data["decision"], reason=data["reason"], source=data["source"])


@dataclass(frozen=True, slots=True)
class ScopedMetric:
    id: str
    name: str
    concept_key: str
    scope: MetricScope
    binding: MetricBinding
    aggregation: AggregationRule
    authority: str = "operational"
    grain: str | None = None
    description: str = ""
    synonyms: tuple[str, ...] = ()
    caveats: tuple[str, ...] = ()
    fanout_warnings: tuple[str, ...] = ()
    state: str = "draft"
    provenance: str = "human"
    review: MetricReview | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not METRIC_ID.fullmatch(self.id):
            _invalid("invalid_metric", "Metric IDs use lowercase letters, digits, '.', '_', '-'.")
        _text(self.name, 200, "metric name")
        if not isinstance(self.concept_key, str) or not CONCEPT_KEY.fullmatch(self.concept_key):
            _invalid("invalid_metric", "Concept keys use lowercase letters, digits and '_'.")
        if not isinstance(self.scope, MetricScope) or not isinstance(self.binding, MetricBinding):
            _invalid("invalid_metric", "A metric requires a typed scope and binding.")
        if not isinstance(self.aggregation, AggregationRule):
            _invalid("invalid_metric", "A metric requires a typed aggregation rule.")
        if self.authority not in AUTHORITIES:
            _invalid("invalid_metric", f"Unknown authority: {self.authority!r}.")
        if self.grain is not None:
            _text(self.grain, 200, "grain")
        if self.description:
            _text(self.description, 2000, "description")
        for values, name in (
            (self.synonyms, "synonyms"),
            (self.caveats, "caveats"),
            (self.fanout_warnings, "fanout_warnings"),
        ):
            if not isinstance(values, tuple) or len(values) > 32:
                _invalid("invalid_metric", f"{name} holds at most 32 entries.")
            for value in values:
                _text(value, 500, name)
            if len({value.casefold() for value in values}) != len(values):
                _invalid("invalid_metric", f"{name} must be distinct.")
        self._check_semantics()
        self._check_review()

    def _check_semantics(self) -> None:
        rule, binding = self.aggregation, self.binding
        if rule.additivity == "semi_additive" and binding.time_field is None:
            _invalid("invalid_metric", "A semi-additive metric names its time field.")
        weighted = "WEIGHTED_AVG" in (rule.default_aggregation, rule.time_aggregation)
        if weighted and binding.weight_field is None:
            _invalid("invalid_metric", "A weighted average names its weight field.")

    def _check_review(self) -> None:
        if self.state not in METRIC_STATES:
            _invalid("invalid_metric", f"Unknown metric state: {self.state!r}.")
        if self.provenance not in PROVENANCES:
            _invalid("invalid_metric", f"Unknown metric provenance: {self.provenance!r}.")
        if self.review is not None and not isinstance(self.review, MetricReview):
            _invalid("invalid_metric", "A metric review must use the typed review contract.")
        if self.state == "draft" and self.review is not None:
            _invalid("invalid_metric", "A draft metric carries no review decision.")
        if self.state == "rejected" and (self.review is None or self.review.decision != "reject"):
            _invalid("invalid_metric", "A rejected metric requires a human reject review.")
        if self.state == "validated":
            if self.review is not None and self.review.decision != "approve":
                _invalid("invalid_metric", "A validated metric cannot carry a reject review.")
            if self.provenance == "agent" and self.review is None:
                _invalid("invalid_metric", "An agent metric is validated only by a human review.")

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "concept_key": self.concept_key,
            "scope": self.scope.to_dict(),
            "binding": self.binding.to_dict(),
            "aggregation": self.aggregation.to_dict(),
            "authority": self.authority,
            "grain": self.grain,
            "description": self.description,
            "synonyms": list(self.synonyms),
            "caveats": list(self.caveats),
            "fanout_warnings": list(self.fanout_warnings),
            "state": self.state,
            "provenance": self.provenance,
            "review": self.review.to_dict() if self.review is not None else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScopedMetric:
        _fields(data, _METRIC_FIELDS, "scoped metric")
        for name in ("synonyms", "caveats", "fanout_warnings"):
            if not isinstance(data[name], list):
                _invalid("invalid_metric", f"Metric {name} must be an array.")
        try:
            aggregation = AggregationRule.from_dict(data["aggregation"])
        except MetricSemanticsFailure as exc:
            raise MetricFailure("invalid_metric", str(exc)) from exc
        return cls(
            id=data["id"],
            name=data["name"],
            concept_key=data["concept_key"],
            scope=MetricScope.from_dict(data["scope"]),
            binding=MetricBinding.from_dict(data["binding"]),
            aggregation=aggregation,
            authority=data["authority"],
            grain=data["grain"],
            description=data["description"],
            synonyms=tuple(data["synonyms"]),
            caveats=tuple(data["caveats"]),
            fanout_warnings=tuple(data["fanout_warnings"]),
            state=data["state"],
            provenance=data["provenance"],
            review=MetricReview.from_dict(data["review"]) if data["review"] is not None else None,
        )


_METRIC_FIELDS = frozenset(
    {
        "id",
        "name",
        "concept_key",
        "scope",
        "binding",
        "aggregation",
        "authority",
        "grain",
        "description",
        "synonyms",
        "caveats",
        "fanout_warnings",
        "state",
        "provenance",
        "review",
    }
)


@dataclass(frozen=True, slots=True)
class ScopedMetricDocument:
    """All scoped metrics of one workspace; ``revision`` guards concurrent edits."""

    workspace: str
    metrics: tuple[ScopedMetric, ...] = ()
    contract_version: str = SCOPED_METRIC_CONTRACT_VERSION

    def __post_init__(self) -> None:
        if not _is_name(self.workspace):
            _invalid("invalid_metrics_document", "A metrics document names its workspace.")
        if self.contract_version != SCOPED_METRIC_CONTRACT_VERSION:
            _invalid("invalid_metrics_document", "Unsupported scoped-metric contract.")
        if not isinstance(self.metrics, tuple) or len(self.metrics) > 10000:
            _invalid("invalid_metrics_document", "A workspace holds at most 10,000 metrics.")
        if any(not isinstance(item, ScopedMetric) for item in self.metrics):
            _invalid("invalid_metrics_document", "Metrics must use the typed metric contract.")
        ids = [item.id for item in self.metrics]
        if len(set(ids)) != len(ids):
            raise MetricFailure("duplicate_metric_id", "Metric IDs are unique per workspace.")
        canonical: dict[tuple[tuple[str, str, str], str], str] = {}
        for item in self.metrics:
            if item.authority != "canonical" or item.state == "rejected":
                continue
            key = (item.scope.key, item.concept_key)
            if key in canonical:
                raise MetricFailure(
                    "duplicate_canonical_metric",
                    f"{item.scope.label} already has a canonical metric for concept "
                    f"{item.concept_key!r}: {canonical[key]}",
                    details={"existing": canonical[key], "metric": item.id},
                )
            canonical[key] = item.id

    def get(self, metric_id: str) -> ScopedMetric | None:
        return next((item for item in self.metrics if item.id == metric_id), None)

    @property
    def revision(self) -> str:
        payload = json.dumps(
            self.to_dict(include_revision=False),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def to_dict(self, *, include_revision: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "contract_version": self.contract_version,
            "workspace": self.workspace,
            "metrics": [item.to_dict() for item in sorted(self.metrics, key=lambda m: m.id)],
        }
        if include_revision:
            payload["revision"] = self.revision
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScopedMetricDocument:
        if not isinstance(data, dict):
            _invalid("invalid_metrics_document", "A metrics document is a JSON object.")
        expected = {"contract_version", "workspace", "metrics"}
        if not expected <= data.keys() or set(data) - expected - {"revision"}:
            _invalid("invalid_metrics_document", "Missing or unsupported metrics document fields.")
        if not isinstance(data["metrics"], list):
            _invalid("invalid_metrics_document", "Metrics must be an array.")
        document = cls(
            workspace=data["workspace"],
            metrics=tuple(ScopedMetric.from_dict(item) for item in data["metrics"]),
            contract_version=data["contract_version"],
        )
        if "revision" in data and data["revision"] != document.revision:
            _invalid("invalid_metrics_document", "Metrics revision does not match its content.")
        return document


def _fields(data: object, expected: set[str] | frozenset[str], noun: str) -> None:
    if not isinstance(data, dict) or set(data) != set(expected):
        _invalid("invalid_metric", f"Missing or unsupported {noun} fields.")


def _is_name(value: object) -> bool:
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def _is_reference(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= 512
        and not any(ord(character) < 32 for character in value)
    )


def _text(value: object, maximum: int, name: str) -> None:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > maximum
        or any(ord(character) < 32 and character not in "\n\t" for character in value)
    ):
        _invalid("invalid_metric", f"{name} must be nonempty text of at most {maximum} characters.")


def _invalid(code: str, message: str) -> NoReturn:
    raise MetricFailure(code, message)
