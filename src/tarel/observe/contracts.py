"""Versioned, dependency-free contracts for integrated TAREL observation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tarel.errors import TarelError

OBSERVE_SIGNALS_CONTRACT_VERSION = "tarel.observe.signals.v0.2"
OBSERVE_DIGEST_CONTRACT_VERSION = "tarel.observe.digest.v0.2"
OBSERVE_COVERAGE_CONTRACT_VERSION = "tarel.observe.coverage.v0.1"

OBSERVE_LEVELS: tuple[str, ...] = ("off", "pulse", "watch", "standard", "deep")
LEVEL_RANK: dict[str, int] = {name: idx for idx, name in enumerate(OBSERVE_LEVELS)}
DEPTH_CODE: dict[str, str] = {
    "off": "off",
    "pulse": "L0",
    "watch": "L1",
    "standard": "L2",
    "deep": "L3",
}
VALID_CADENCES = frozenset({"hourly", "daily", "weekly", "monthly"})
CADENCE_MAX_HOURS: dict[str, float] = {
    "hourly": 2.0,
    "daily": 30.0,
    "weekly": 180.0,
    "monthly": 792.0,
}


class ObserveError(TarelError):
    """Base domain error for observation operations."""


@dataclass(frozen=True, slots=True)
class ObservationBudget:
    """Hard per-source/per-run guardrails preventing expensive scans or downloads."""

    max_query_seconds: float = 10.0
    max_source_seconds: float = 60.0
    max_stage2_objects: int = 50
    max_columns: int = 24
    max_file_bytes: int = 25 * 1024 * 1024  # 25 MiB cap for streamed spreadsheets/files

    def to_dict(self) -> dict[str, object]:
        return {
            "max_columns": self.max_columns,
            "max_file_bytes": self.max_file_bytes,
            "max_query_seconds": self.max_query_seconds,
            "max_source_seconds": self.max_source_seconds,
            "max_stage2_objects": self.max_stage2_objects,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ObservationBudget:
        if not data:
            return cls()
        return cls(
            max_query_seconds=_pos_float(data.get("max_query_seconds"), 10.0, "max_query_seconds"),
            max_source_seconds=_pos_float(
                data.get("max_source_seconds"), 60.0, "max_source_seconds"
            ),
            max_stage2_objects=_pos_int(data.get("max_stage2_objects"), 50, "max_stage2_objects"),
            max_columns=_pos_int(data.get("max_columns"), 24, "max_columns"),
            max_file_bytes=_pos_int(
                data.get("max_file_bytes"), 25 * 1024 * 1024, "max_file_bytes"
            ),
        )


@dataclass(frozen=True, slots=True)
class ObservationPolicy:
    """Annotation-driven observation intent on a source, object, or field."""

    level: str | None = None
    default_level: str | None = None
    max_level: str | None = None
    cadence: str | None = None
    time_field: str | None = None
    time_encoding: str | None = None
    min_cohort_size: int | None = None
    budget: ObservationBudget | None = None
    include_fields: tuple[str, ...] = ()
    exclude_fields: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {}
        if self.level is not None:
            payload["level"] = self.level
        if self.default_level is not None:
            payload["default_level"] = self.default_level
        if self.max_level is not None:
            payload["max_level"] = self.max_level
        if self.cadence is not None:
            payload["cadence"] = self.cadence
        if self.time_field is not None:
            payload["time_field"] = self.time_field
        if self.time_encoding is not None:
            payload["time_encoding"] = self.time_encoding
        if self.min_cohort_size is not None:
            payload["min_cohort_size"] = self.min_cohort_size
        if self.budget is not None:
            payload["budget"] = self.budget.to_dict()
        if self.include_fields:
            payload["include_fields"] = list(self.include_fields)
        if self.exclude_fields:
            payload["exclude_fields"] = list(self.exclude_fields)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ObservationPolicy:
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise ObserveError("invalid_observe_policy", "Observe policy must be a JSON object.")
        level = _opt_level(data.get("level"), "level")
        default_level = _opt_level(data.get("default_level"), "default_level")
        max_level = _opt_level(data.get("max_level"), "max_level")
        cadence = _opt_cadence(data.get("cadence"))
        time_field = _opt_str(data.get("time_field"), "time_field")
        time_encoding = _opt_str(data.get("time_encoding"), "time_encoding")
        min_cohort = (
            _pos_int(data.get("min_cohort_size"), 10, "min_cohort_size")
            if data.get("min_cohort_size") is not None
            else None
        )
        raw_budget = data.get("budget")
        if raw_budget is not None and not isinstance(raw_budget, dict):
            raise ObserveError("invalid_observe_policy", "observe.budget must be a JSON object.")
        budget = ObservationBudget.from_dict(raw_budget) if isinstance(raw_budget, dict) else None
        inc = _opt_str_tuple(data.get("include_fields"), "include_fields")
        exc = _opt_str_tuple(data.get("exclude_fields"), "exclude_fields")
        return cls(
            level=level,
            default_level=default_level,
            max_level=max_level,
            cadence=cadence,
            time_field=time_field,
            time_encoding=time_encoding,
            min_cohort_size=min_cohort,
            budget=budget,
            include_fields=inc,
            exclude_fields=exc,
        )


@dataclass(frozen=True, slots=True)
class TimeAxisResolution:
    """Resolved semantic time axis for one table or view."""

    field: str
    encoding: str  # one of connectors.observe_contracts.TIME_ENCODINGS (incl. month grains)
    provenance: str  # explicit_annotation | semantic_annotation | heuristic


@dataclass(frozen=True, slots=True)
class CoverageEntry:
    """Axis 1 (Coverage): explicit honesty record for one registered object."""

    graph: str
    object_id: str
    label: str
    source: str
    connector: str
    status: str  # observed | degraded | blind
    depth: str  # L0 | L1 | L2 | L3 | off
    requested_level: str
    effective_level: str
    reason: str | None = None
    origin: str | None = None
    is_estimate: bool = False
    time_axis: str | None = None
    time_encoding: str | None = None
    stage2_skipped: bool = False
    columns_sampled: int | None = None
    columns_total: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "columns_sampled": self.columns_sampled,
            "columns_total": self.columns_total,
            "connector": self.connector,
            "depth": self.depth,
            "effective_level": self.effective_level,
            "graph": self.graph,
            "is_estimate": self.is_estimate,
            "label": self.label,
            "object_id": self.object_id,
            "origin": self.origin,
            "reason": self.reason,
            "requested_level": self.requested_level,
            "source": self.source,
            "stage2_skipped": self.stage2_skipped,
            "status": self.status,
            "time_axis": self.time_axis,
            "time_encoding": self.time_encoding,
        }


@dataclass(frozen=True, slots=True)
class CoverageLedger:
    """Summary of coverage across all in-scope objects (never hides blind spots)."""

    total: int
    observed: int
    degraded: int
    blind: int
    by_depth: dict[str, int]
    degraded_reasons: dict[str, int]
    blind_reasons: dict[str, int]

    def to_dict(self) -> dict[str, object]:
        return {
            "blind": self.blind,
            "blind_reasons": dict(sorted(self.blind_reasons.items())),
            "by_depth": dict(sorted(self.by_depth.items())),
            "degraded": self.degraded,
            "degraded_reasons": dict(sorted(self.degraded_reasons.items())),
            "observed": self.observed,
            "observed_pct": round(100.0 * self.observed / self.total, 1) if self.total else 0.0,
            "total": self.total,
        }


@dataclass(frozen=True, slots=True)
class StoredObservation:
    """One persisted aggregate sketch point in sketches.sqlite."""

    object_id: str
    metric: str
    value: float | None
    origin: str
    bucket_date: str | None = None
    field_name: str | None = None
    upstream_object_id: str | None = None
    distribution: dict[str, float] | None = None
    is_estimate: bool = False


@dataclass(frozen=True, slots=True)
class Signal:
    """One fired rule on one metric before per-object folding."""

    object_id: str
    category: str  # volume_shift | quality_shift | distribution_shift | flow_shift | conservation
    rule: str
    score: float
    strength: float
    summary: str
    origin: str
    field: str | None = None
    upstream_object_id: str | None = None
    value: float | None = None
    expected_range: tuple[float, float] | None = None
    distribution_comparison: dict[str, dict[str, float]] | None = None
    details: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "category": self.category,
            "expected_range": (
                [self.expected_range[0], self.expected_range[1]]
                if self.expected_range is not None
                else None
            ),
            "field": self.field,
            "object_id": self.object_id,
            "origin": self.origin,
            "rule": self.rule,
            "score": round(self.score, 4),
            "strength": round(self.strength, 4),
            "summary": self.summary,
            "upstream_object_id": self.upstream_object_id,
            "value": self.value,
        }
        if self.distribution_comparison is not None:
            payload["distribution_comparison"] = self.distribution_comparison
        if self.details:
            payload["details"] = self.details
        return payload


@dataclass(frozen=True, slots=True)
class Finding:
    """One folded, actionable finding for an object on a given day."""

    finding_id: str
    kind: str  # upstream_candidate | object_finding
    severity: str  # high | medium
    object_id: str
    category: str
    rule: str
    field: str | None
    summary: str
    origin: str
    score: float
    signals: tuple[Signal, ...] = ()
    evidence_sql: str | None = None
    schema_change_report: str | None = None
    distribution_comparison: dict[str, dict[str, float]] | None = None
    downstream_affected: tuple[str, ...] = ()
    details: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "category": self.category,
            "distribution_comparison": self.distribution_comparison,
            "downstream_affected": list(self.downstream_affected),
            "evidence_sql": self.evidence_sql,
            "field": self.field,
            "finding_id": self.finding_id,
            "kind": self.kind,
            "object_id": self.object_id,
            "origin": self.origin,
            "rule": self.rule,
            "schema_change_report": self.schema_change_report,
            "score": round(self.score, 4),
            "severity": self.severity,
            "signals": [item.to_dict() for item in self.signals],
            "summary": self.summary,
        }
        if self.details:
            payload["details"] = self.details
        return payload


@dataclass(frozen=True, slots=True)
class PulseEntry:
    """Compact one-line liveness + coverage summary for one object."""

    graph: str
    object_id: str
    label: str
    state: str  # active | static | empty | anomalous | blind
    coverage_status: str  # observed | degraded | blind
    coverage_reason: str | None
    depth: str  # L0 | L1 | L2 | L3 | off
    origin: str
    is_estimate: bool
    rows: int | None
    delta_7d_pct: float | None
    sparkline_14d: tuple[float, ...] = ()
    expected_range: tuple[float, float] | None = None
    schema_change_report: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "coverage_reason": self.coverage_reason,
            "coverage_status": self.coverage_status,
            "delta_7d_pct": self.delta_7d_pct,
            "depth": self.depth,
            "expected_range": (
                [self.expected_range[0], self.expected_range[1]]
                if self.expected_range is not None
                else None
            ),
            "graph": self.graph,
            "is_estimate": self.is_estimate,
            "label": self.label,
            "object_id": self.object_id,
            "origin": self.origin,
            "rows": self.rows,
            "schema_change_report": self.schema_change_report,
            "sparkline_14d": list(self.sparkline_14d),
            "state": self.state,
        }


@dataclass(frozen=True, slots=True)
class RunCostSummary:
    """Explicit cost & execution telemetry for one observation run."""

    duration_ms: float
    stage1_objects: int
    stage2_objects: int
    stage2_skipped_unchanged: int
    stage3_checks: int
    bytes_scanned: int

    def to_dict(self) -> dict[str, object]:
        return {
            "bytes_scanned": self.bytes_scanned,
            "duration_ms": round(self.duration_ms, 2),
            "stage1_objects": self.stage1_objects,
            "stage2_objects": self.stage2_objects,
            "stage2_skipped_unchanged": self.stage2_skipped_unchanged,
            "stage3_checks": self.stage3_checks,
        }


@dataclass(frozen=True, slots=True)
class ObserveRunResult:
    """Result of `tarel observe run`."""

    run_id: str
    observed_at: str
    as_of: str
    scope: dict[str, object]
    coverage: CoverageLedger
    entries: tuple[CoverageEntry, ...]
    cost: RunCostSummary
    observations_written: int
    sidecars_written: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "as_of": self.as_of,
            "cost": self.cost.to_dict(),
            "coverage": self.coverage.to_dict(),
            "entries": [item.to_dict() for item in self.entries],
            "observations_written": self.observations_written,
            "observed_at": self.observed_at,
            "run_id": self.run_id,
            "scope": self.scope,
            "sidecars_written": list(self.sidecars_written),
            "status": "ok",
        }


@dataclass(frozen=True, slots=True)
class ObserveDigestResult:
    """Result of `tarel observe digest`."""

    contract_version: str
    scope: dict[str, object]
    observed_at: str | None
    as_of: str
    coverage: CoverageLedger
    cost: RunCostSummary | None
    anomalies: tuple[Finding, ...]
    notable_shifts: tuple[Signal, ...]
    pulse: tuple[PulseEntry, ...]
    edge_shifts: tuple[dict[str, object], ...]
    noisy_series: tuple[str, ...]
    suppressed_findings: int = 0
    pulse_counts: dict[str, int] | None = None
    pulse_truncated: bool = False
    compact: bool = False

    def to_dict(self) -> dict[str, object]:
        counts = (
            dict(self.pulse_counts)
            if self.pulse_counts is not None
            else {
                "active": sum(1 for item in self.pulse if item.state == "active"),
                "anomalous": sum(1 for item in self.pulse if item.state == "anomalous"),
                "blind": sum(1 for item in self.pulse if item.state == "blind"),
                "empty": sum(1 for item in self.pulse if item.state == "empty"),
                "static": sum(1 for item in self.pulse if item.state == "static"),
                "tables_total": len(self.pulse),
            }
        )
        pulse_block: dict[str, object] = {
            **counts,
            "objects": [item.to_dict() for item in self.pulse],
        }
        if self.pulse_truncated or self.compact:
            pulse_block["returned"] = len(self.pulse)
            pulse_block["truncated"] = self.pulse_truncated
        payload: dict[str, object] = {
            "anomalies": [item.to_dict() for item in self.anomalies],
            "as_of": self.as_of,
            "contract_version": self.contract_version,
            "cost": self.cost.to_dict() if self.cost is not None else None,
            "coverage": self.coverage.to_dict(),
            "edge_shifts": list(self.edge_shifts),
            "noisy_series": list(self.noisy_series),
            "notable_shifts": [item.to_dict() for item in self.notable_shifts],
            "observed_at": self.observed_at,
            "pulse": pulse_block,
            "scope": self.scope,
            "status": "ok",
            "suppressed_findings": self.suppressed_findings,
        }
        if self.compact or self.pulse_truncated:
            payload["compact"] = self.compact
            payload["truncated"] = self.pulse_truncated
        return payload


@dataclass(frozen=True, slots=True)
class ObserveCoverageResult:
    """Result of `tarel observe coverage`."""

    contract_version: str
    scope: dict[str, object]
    observed_at: str | None
    coverage: CoverageLedger
    entries: tuple[CoverageEntry, ...]
    total_entries: int | None = None
    truncated: bool = False
    compact: bool = False

    def to_dict(self) -> dict[str, object]:
        total = self.total_entries if self.total_entries is not None else len(self.entries)
        payload: dict[str, object] = {
            "contract_version": self.contract_version,
            "coverage": self.coverage.to_dict(),
            "entries": [item.to_dict() for item in self.entries],
            "observed_at": self.observed_at,
            "scope": self.scope,
            "status": "ok",
            "total_entries": total,
            "truncated": self.truncated,
        }
        if self.compact:
            payload["compact"] = True
        return payload


@dataclass(frozen=True, slots=True)
class IgnoredWindow:
    """One persisted ignored-window annotation in sketches.sqlite."""

    id: int
    object_id: str
    metric: str | None
    bucket_date: str
    reason: str
    created_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "bucket_date": self.bucket_date,
            "created_at": self.created_at,
            "id": self.id,
            "metric": self.metric,
            "object_id": self.object_id,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ObserveIgnoreResult:
    """Result of `tarel observe ignore`."""

    object_ids: tuple[str, ...]
    bucket_date: str
    metric: str | None
    reason: str
    recorded: int

    def to_dict(self) -> dict[str, object]:
        return {
            "bucket_date": self.bucket_date,
            "metric": self.metric,
            "object_ids": list(self.object_ids),
            "reason": self.reason,
            "recorded": self.recorded,
            "status": "ok",
        }


def _opt_level(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in LEVEL_RANK:
        raise ObserveError(
            "invalid_observe_policy",
            f"observe.{label} must be one of: {', '.join(OBSERVE_LEVELS)}.",
        )
    return value


def _opt_cadence(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in VALID_CADENCES:
        raise ObserveError(
            "invalid_observe_policy",
            f"observe.cadence must be one of: {', '.join(sorted(VALID_CADENCES))}.",
        )
    return value


def _opt_str(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ObserveError("invalid_observe_policy", f"observe.{label} must be a string.")
    return value.strip()


def _opt_str_tuple(value: object, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ObserveError("invalid_observe_policy", f"observe.{label} must be a string list.")
    return tuple(item.strip() for item in value if item.strip())


def _pos_int(value: object, default: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ObserveError("invalid_observe_policy", f"observe.{label} must be a positive int.")
    return value


def _pos_float(value: object, default: float, label: str) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
        raise ObserveError("invalid_observe_policy", f"observe.{label} must be a positive number.")
    return float(value)
