"""Result records of the scoped-metric use cases; ``to_dict`` is the ``--format json`` payload."""

from __future__ import annotations

from dataclasses import dataclass

from tarel.metrics.contracts import SCOPED_METRIC_CONTRACT_VERSION, MetricScope, ScopedMetric
from tarel.metrics.match import distinct_scopes


@dataclass(frozen=True, slots=True)
class MetricListing:
    workspace: str
    revision: str
    metrics: tuple[ScopedMetric, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "contract": SCOPED_METRIC_CONTRACT_VERSION,
            "workspace": self.workspace,
            "revision": self.revision,
            "metrics": [item.to_dict() for item in self.metrics],
        }


@dataclass(frozen=True, slots=True)
class MetricChange:
    """A pin, review or unpin; ``revision`` is the workspace document after the change."""

    workspace: str
    revision: str
    metric: ScopedMetric | None = None
    removed: str | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"workspace": self.workspace, "revision": self.revision}
        if self.metric is not None:
            payload["metric"] = self.metric.to_dict()
        if self.removed is not None:
            payload["removed"] = self.removed
        return payload


@dataclass(frozen=True, slots=True)
class MetricMatch:
    metric: ScopedMetric
    guardrails: tuple[str, ...]
    effective_grain: str | None
    grain_source: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "metric": self.metric.to_dict(),
            "guardrails": list(self.guardrails),
            "effective_grain": self.effective_grain,
            "grain_source": self.grain_source,
        }


@dataclass(frozen=True, slots=True)
class MetricResolution:
    """All metrics a term names; ``ambiguous`` when they come from more than one scope."""

    workspace: str
    term: str
    matches: tuple[MetricMatch, ...]

    @property
    def ambiguous(self) -> bool:
        return distinct_scopes(item.metric for item in self.matches) > 1

    def to_dict(self) -> dict[str, object]:
        return {
            "workspace": self.workspace,
            "term": self.term,
            "ambiguous": self.ambiguous,
            "matches": [item.to_dict() for item in self.matches],
        }


@dataclass(frozen=True, slots=True)
class MetricDiagnostic:
    code: str
    severity: str
    metric_id: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "metric_id": self.metric_id,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class MetricCheckReport:
    workspace: str
    metrics: int
    drafts: int
    diagnostics: tuple[MetricDiagnostic, ...]

    def count(self, severity: str) -> int:
        return sum(1 for item in self.diagnostics if item.severity == severity)

    @property
    def outcome(self) -> str:
        if self.count("error"):
            return "errors"
        return "warnings" if self.count("warning") else "ok"

    def to_dict(self) -> dict[str, object]:
        return {
            "workspace": self.workspace,
            "outcome": self.outcome,
            "counts": {
                "metrics": self.metrics,
                "drafts": self.drafts,
                "errors": self.count("error"),
                "warnings": self.count("warning"),
            },
            "diagnostics": [item.to_dict() for item in self.diagnostics],
        }


@dataclass(frozen=True, slots=True)
class MetricCandidate:
    """A field annotated as a measure that no scoped metric describes yet."""

    graph: str
    object_id: str
    object_label: str
    field: str
    annotation_state: str
    description: str

    def to_dict(self) -> dict[str, str]:
        return {
            "graph": self.graph,
            "object_id": self.object_id,
            "object": self.object_label,
            "field": self.field,
            "annotation_state": self.annotation_state,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class MetricCandidates:
    workspace: str
    scope: MetricScope
    candidates: tuple[MetricCandidate, ...]
    omitted: int

    def to_dict(self) -> dict[str, object]:
        return {
            "workspace": self.workspace,
            "scope": self.scope.to_dict(),
            "candidates": [item.to_dict() for item in self.candidates],
            "omitted": self.omitted,
        }
