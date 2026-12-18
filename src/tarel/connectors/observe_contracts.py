"""Optional read-only observation contracts shared by TAREL and `tarel.source-mcp.v1`."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol

from tarel.connectors.contracts import ConnectorFailure, Credential

MONTH_ENCODINGS = frozenset({"yyyy_mm_text", "yyyymm_int"})
TIME_ENCODINGS = frozenset(
    {"native_date", "yyyymmdd_int", "iso8601_text", "epoch_s", "epoch_ms", *MONTH_ENCODINGS}
)
OBSERVATION_ORIGINS = frozenset(
    {
        "approx_window_query",
        "catalog_stats",
        "conservation_query",
        "derived",
        "file_metadata",
        "file_stream",
        "manifest_stats",
        "window_query",
    }
)


def month_end(day: date) -> date:
    """Return the last calendar day of ``day``'s month."""
    return next_month(day) - timedelta(days=1)


def next_month(day: date) -> date:
    """Return the first day of the month after ``day``."""
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1)


def window_start(first: date, last: date, encoding: str | None) -> date:
    """Return the first day a Stage 2 window reads.

    Month grains always include the last closed month, so a short daily lookback still re-reads
    the month that baselines and retroactive-change checks evaluate.
    """
    if encoding not in MONTH_ENCODINGS:
        return first
    last_closed = (last.replace(day=1) - timedelta(days=1)).replace(day=1)
    return min(first.replace(day=1), last_closed)


def window_bucket_days(first: date, last: date, encoding: str | None) -> list[str]:
    """Return the ISO bucket days a Stage 2 window reports for ``first``..``last``.

    Daily encodings report every day (missing days count as zero rows). Month encodings report
    one bucket per month start, so a monthly table never shows zero-row days between months.
    """
    if encoding not in MONTH_ENCODINGS:
        span = max(1, (last - first).days + 1)
        return [(first + timedelta(days=offset)).isoformat() for offset in range(span)]
    months: list[str] = []
    cursor = first.replace(day=1)
    while cursor <= last:
        months.append(cursor.isoformat())
        cursor = next_month(cursor)
    return months


def bucket_period_end(bucket_day: date, encoding: str | None, as_of: date) -> date:
    """Return the last day a bucket covers, never later than ``as_of``.

    Month encodings (``yyyy_mm_text``, ``yyyymm_int``) bucket on the first day of the month, but
    the bucket covers the whole month: a mart row for the running month is current, not weeks old.
    """
    if encoding in MONTH_ENCODINGS:
        return min(month_end(bucket_day), as_of)
    return bucket_day


@dataclass(frozen=True, slots=True)
class ObserveObjectRef:
    """One physical object requested for Stage 1 metadata pulse."""

    namespace: str
    object_name: str
    kind: str = "table"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "namespace": self.namespace,
            "object_name": self.object_name,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ObserveObjectRef:
        return cls(
            namespace=_req_str(data.get("namespace"), "namespace"),
            object_name=_req_str(data.get("object_name"), "object_name"),
            kind=_opt_str(data.get("kind"), "kind") or "table",
        )


@dataclass(frozen=True, slots=True)
class ColumnMetadataStat:
    """Optional zero-scan column stat returned by catalogs or lakehouse manifests."""

    field_name: str
    null_rate: float | None = None
    distinct_count: float | None = None
    is_estimate: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "distinct_count": self.distinct_count,
            "field_name": self.field_name,
            "is_estimate": self.is_estimate,
            "null_rate": self.null_rate,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ColumnMetadataStat:
        return cls(
            field_name=_req_str(data.get("field_name"), "field_name"),
            null_rate=_opt_float(data.get("null_rate"), "null_rate"),
            distinct_count=_opt_float(data.get("distinct_count"), "distinct_count"),
            is_estimate=bool(data.get("is_estimate", True)),
        )


@dataclass(frozen=True, slots=True)
class ObserveMetadataRequest:
    """Stage 1 zero-scan metadata pulse request for a batch of objects."""

    url: str = field(repr=False)
    database: str | None
    objects: tuple[ObserveObjectRef, ...]
    allow_aggregate_fallback: bool = False
    credential: Credential | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class ObjectMetadataSnapshot:
    """Cheapest native Stage 1 metadata truth for one object."""

    namespace: str
    object_name: str
    kind: str
    row_count: int | None
    byte_size: int | None
    version_token: str | None
    last_modified_at: str | None
    origin: str = "catalog_stats"
    is_estimate: bool = True
    column_stats: tuple[ColumnMetadataStat, ...] = ()
    note: str | None = None
    schema_fingerprint: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "byte_size": self.byte_size,
            "column_stats": [item.to_dict() for item in self.column_stats],
            "is_estimate": self.is_estimate,
            "kind": self.kind,
            "last_modified_at": self.last_modified_at,
            "namespace": self.namespace,
            "note": self.note,
            "object_name": self.object_name,
            "origin": self.origin,
            "row_count": self.row_count,
            "schema_fingerprint": self.schema_fingerprint,
            "version_token": self.version_token,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ObjectMetadataSnapshot:
        raw_cols = data.get("column_stats", [])
        if not isinstance(raw_cols, list):
            raise ConnectorFailure("invalid_mcp_response", "column_stats must be a list.")
        return cls(
            namespace=_req_str(data.get("namespace"), "namespace"),
            object_name=_req_str(data.get("object_name"), "object_name"),
            kind=_opt_str(data.get("kind"), "kind") or "table",
            row_count=_opt_int(data.get("row_count"), "row_count"),
            byte_size=_opt_int(data.get("byte_size"), "byte_size"),
            version_token=_opt_str(data.get("version_token"), "version_token"),
            last_modified_at=_opt_str(data.get("last_modified_at"), "last_modified_at"),
            origin=_req_str(data.get("origin", "catalog_stats"), "origin"),
            is_estimate=bool(data.get("is_estimate", True)),
            column_stats=tuple(ColumnMetadataStat.from_dict(item) for item in raw_cols),
            note=_opt_str(data.get("note"), "note"),
            schema_fingerprint=_opt_str(data.get("schema_fingerprint"), "schema_fingerprint"),
        )


@dataclass(frozen=True, slots=True)
class ObserveMetadataResult:
    """Batch Stage 1 metadata pulse result."""

    connector: str
    catalog: str
    snapshots: tuple[ObjectMetadataSnapshot, ...]
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "catalog": self.catalog,
            "connector": self.connector,
            "duration_ms": round(self.duration_ms, 2),
            "snapshots": [item.to_dict() for item in self.snapshots],
            "status": "ok",
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ObserveMetadataResult:
        raw_snaps = data.get("snapshots")
        if not isinstance(raw_snaps, list):
            raise ConnectorFailure("invalid_mcp_response", "snapshots must be a list.")
        return cls(
            connector=_req_str(data.get("connector"), "connector"),
            catalog=_req_str(data.get("catalog"), "catalog"),
            snapshots=tuple(ObjectMetadataSnapshot.from_dict(item) for item in raw_snaps),
            duration_ms=_opt_float(data.get("duration_ms"), "duration_ms") or 0.0,
        )


@dataclass(frozen=True, slots=True)
class ObserveTimeAxis:
    """Typed semantic time axis with sargable native bounds."""

    field: str
    encoding: str  # native_date | yyyymmdd_int | iso8601_text | epoch_s | epoch_ms
    start_date: str  # YYYY-MM-DD (inclusive)
    end_date: str  # YYYY-MM-DD (inclusive)

    def __post_init__(self) -> None:
        if self.encoding not in TIME_ENCODINGS:
            raise ConnectorFailure(
                "invalid_request",
                f"Unsupported time encoding: {self.encoding}",
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "encoding": self.encoding,
            "end_date": self.end_date,
            "field": self.field,
            "start_date": self.start_date,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ObserveTimeAxis:
        return cls(
            field=_req_str(data.get("field"), "time_axis.field"),
            encoding=_req_str(data.get("encoding"), "time_axis.encoding"),
            start_date=_req_str(data.get("start_date"), "time_axis.start_date"),
            end_date=_req_str(data.get("end_date"), "time_axis.end_date"),
        )


@dataclass(frozen=True, slots=True)
class ObserveColumnSpec:
    """Typed column descriptor sent to Stage 2 bounded window sketching."""

    name: str
    data_type: str
    is_primary_key: bool = False
    is_measure: bool = False
    is_text: bool = False
    is_pii: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "data_type": self.data_type,
            "is_measure": self.is_measure,
            "is_pii": self.is_pii,
            "is_primary_key": self.is_primary_key,
            "is_text": self.is_text,
            "name": self.name,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ObserveColumnSpec:
        return cls(
            name=_req_str(data.get("name"), "column.name"),
            data_type=_opt_str(data.get("data_type"), "column.data_type") or "",
            is_primary_key=bool(data.get("is_primary_key", False)),
            is_measure=bool(data.get("is_measure", False)),
            is_text=bool(data.get("is_text", False)),
            is_pii=bool(data.get("is_pii", False)),
        )


@dataclass(frozen=True, slots=True)
class ObserveWindowRequest:
    """Stage 2 bounded aggregate sketch request for one object."""

    url: str = field(repr=False)
    database: str | None
    namespace: str
    object_name: str
    time_axis: ObserveTimeAxis | None
    columns: tuple[ObserveColumnSpec, ...]
    as_of: str  # YYYY-MM-DD
    lookback_days: int = 7
    include_quantiles: bool = True
    allow_small_domains: bool = False
    min_cohort_size: int = 10
    max_columns: int = 24
    timeout_seconds: float = 10.0
    max_file_bytes: int | None = None
    expected_headers: tuple[str, ...] = ()
    credential: Credential | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class WindowObservationPoint:
    """One aggregate sketch measurement (never raw rows)."""

    bucket_date: str | None
    field_name: str | None
    metric: str
    value: float | None = None
    distribution: dict[str, float] | None = None
    origin: str = "window_query"
    is_estimate: bool = False
    suppressed_reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "bucket_date": self.bucket_date,
            "distribution": self.distribution,
            "field_name": self.field_name,
            "is_estimate": self.is_estimate,
            "metric": self.metric,
            "origin": self.origin,
            "value": self.value,
        }
        if self.suppressed_reason is not None:
            payload["suppressed_reason"] = self.suppressed_reason
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WindowObservationPoint:
        raw_dist = data.get("distribution")
        dist: dict[str, float] | None = None
        if raw_dist is not None:
            if not isinstance(raw_dist, dict):
                raise ConnectorFailure("invalid_mcp_response", "distribution must be an object.")
            dist = {str(k): float(v) for k, v in raw_dist.items() if isinstance(v, (int, float))}
        return cls(
            bucket_date=_opt_str(data.get("bucket_date"), "bucket_date"),
            field_name=_opt_str(data.get("field_name"), "field_name"),
            metric=_req_str(data.get("metric"), "metric"),
            value=_opt_float(data.get("value"), "value"),
            distribution=dist,
            origin=_req_str(data.get("origin", "window_query"), "origin"),
            is_estimate=bool(data.get("is_estimate", False)),
            suppressed_reason=_opt_str(data.get("suppressed_reason"), "suppressed_reason"),
        )


@dataclass(frozen=True, slots=True)
class ObserveWindowResult:
    """Stage 2 bounded aggregate sketch result for one object."""

    connector: str
    catalog: str
    namespace: str
    object_name: str
    points: tuple[WindowObservationPoint, ...]
    origin: str = "window_query"
    is_estimate: bool = False
    duration_ms: float = 0.0
    bytes_scanned: int | None = None
    columns_sampled: int = 0
    columns_total: int = 0
    note: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "bytes_scanned": self.bytes_scanned,
            "catalog": self.catalog,
            "columns_sampled": self.columns_sampled,
            "columns_total": self.columns_total,
            "connector": self.connector,
            "duration_ms": round(self.duration_ms, 2),
            "is_estimate": self.is_estimate,
            "namespace": self.namespace,
            "note": self.note,
            "object_name": self.object_name,
            "origin": self.origin,
            "points": [item.to_dict() for item in self.points],
            "status": "ok",
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ObserveWindowResult:
        raw_points = data.get("points")
        if not isinstance(raw_points, list):
            raise ConnectorFailure("invalid_mcp_response", "points must be a list.")
        return cls(
            connector=_req_str(data.get("connector"), "connector"),
            catalog=_req_str(data.get("catalog"), "catalog"),
            namespace=_req_str(data.get("namespace"), "namespace"),
            object_name=_req_str(data.get("object_name"), "object_name"),
            points=tuple(WindowObservationPoint.from_dict(item) for item in raw_points),
            origin=_req_str(data.get("origin", "window_query"), "origin"),
            is_estimate=bool(data.get("is_estimate", False)),
            duration_ms=_opt_float(data.get("duration_ms"), "duration_ms") or 0.0,
            bytes_scanned=_opt_int(data.get("bytes_scanned"), "bytes_scanned"),
            columns_sampled=_opt_int(data.get("columns_sampled"), "columns_sampled") or 0,
            columns_total=_opt_int(data.get("columns_total"), "columns_total") or 0,
            note=_opt_str(data.get("note"), "note"),
        )


class ObserveMetadataConnector(Protocol):
    def observe_metadata(self, request: ObserveMetadataRequest) -> ObserveMetadataResult: ...


class ObserveWindowConnector(Protocol):
    def observe_window(self, request: ObserveWindowRequest) -> ObserveWindowResult: ...


CHECK_KINDS = frozenset({"measure_sum", "key_orphan_rate"})
CONSERVATION_GRAINS = frozenset({"day", "month", "total"})


@dataclass(frozen=True, slots=True)
class ObserveCheckRequest:
    """Stage 3 typed, parameterized aggregate integrity check (never raw SQL)."""

    url: str = field(repr=False)
    database: str | None
    check_kind: str  # measure_sum | key_orphan_rate
    namespace: str
    object_name: str
    time_axis: ObserveTimeAxis | None = None
    measure_field: str | None = None
    grain: str = "total"  # day | month | total
    key_field: str | None = None
    dim_namespace: str | None = None
    dim_object: str | None = None
    dim_key_field: str | None = None
    timeout_seconds: float = 10.0
    credential: Credential | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.check_kind not in CHECK_KINDS:
            raise ConnectorFailure(
                "invalid_request", f"Unsupported observe check_kind: {self.check_kind}"
            )
        if self.grain not in CONSERVATION_GRAINS:
            raise ConnectorFailure(
                "invalid_request", f"Unsupported conservation grain: {self.grain}"
            )


@dataclass(frozen=True, slots=True)
class CheckBucketValue:
    """One aggregate bucket from Stage 3 measure_sum or key_orphan_rate."""

    bucket: str
    row_count: int
    sum_value: float | None = None
    orphan_rows: int | None = None
    orphan_rate: float | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "bucket": self.bucket,
            "orphan_rate": self.orphan_rate,
            "orphan_rows": self.orphan_rows,
            "row_count": self.row_count,
            "sum_value": self.sum_value,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CheckBucketValue:
        rc = _opt_int(data.get("row_count"), "row_count")
        if rc is None:
            raise ConnectorFailure("invalid_mcp_response", "Check bucket requires row_count.")
        return cls(
            bucket=_req_str(data.get("bucket"), "bucket"),
            row_count=rc,
            sum_value=_opt_float(data.get("sum_value"), "sum_value"),
            orphan_rows=_opt_int(data.get("orphan_rows"), "orphan_rows"),
            orphan_rate=_opt_float(data.get("orphan_rate"), "orphan_rate"),
        )


@dataclass(frozen=True, slots=True)
class ObserveCheckResult:
    """Stage 3 integrity check result (strictly aggregates, zero raw keys or rows)."""

    connector: str
    catalog: str
    check_kind: str
    namespace: str
    object_name: str
    buckets: tuple[CheckBucketValue, ...]
    origin: str = "conservation_query"
    is_estimate: bool = False
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "buckets": [item.to_dict() for item in self.buckets],
            "catalog": self.catalog,
            "check_kind": self.check_kind,
            "connector": self.connector,
            "duration_ms": round(self.duration_ms, 2),
            "is_estimate": self.is_estimate,
            "namespace": self.namespace,
            "object_name": self.object_name,
            "origin": self.origin,
            "status": "ok",
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ObserveCheckResult:
        raw_buckets = data.get("buckets")
        if not isinstance(raw_buckets, list):
            raise ConnectorFailure("invalid_mcp_response", "buckets must be a list.")
        return cls(
            connector=_req_str(data.get("connector"), "connector"),
            catalog=_req_str(data.get("catalog"), "catalog"),
            check_kind=_req_str(data.get("check_kind"), "check_kind"),
            namespace=_req_str(data.get("namespace"), "namespace"),
            object_name=_req_str(data.get("object_name"), "object_name"),
            buckets=tuple(CheckBucketValue.from_dict(item) for item in raw_buckets),
            origin=_req_str(data.get("origin", "conservation_query"), "origin"),
            is_estimate=bool(data.get("is_estimate", False)),
            duration_ms=_opt_float(data.get("duration_ms"), "duration_ms") or 0.0,
        )


class ObserveCheckConnector(Protocol):
    def observe_check(self, request: ObserveCheckRequest) -> ObserveCheckResult: ...


def _req_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConnectorFailure("invalid_request", f"{label} must be a non-empty string.")
    return value.strip()


def _opt_str(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConnectorFailure("invalid_request", f"{label} must be a string or null.")
    stripped = value.strip()
    return stripped or None


def _opt_int(value: object, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConnectorFailure("invalid_request", f"{label} must be an integer or null.")
    return value


def _opt_float(value: object, label: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConnectorFailure("invalid_request", f"{label} must be a number or null.")
    num = float(value)
    if not math.isfinite(num):
        raise ConnectorFailure("invalid_request", f"{label} must be finite.")
    return num
