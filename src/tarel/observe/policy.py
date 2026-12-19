"""Annotation-driven policy inheritance, Tarel Wall clamping, and Semantic TimeAxis resolution."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from tarel.connectors.observe_contracts import TIME_ENCODINGS, ObserveColumnSpec
from tarel.graph.contracts import GraphNode
from tarel.observe.contracts import (
    DEPTH_CODE,
    LEVEL_RANK,
    OBSERVE_LEVELS,
    ObservationBudget,
    ObservationPolicy,
    TimeAxisResolution,
)
from tarel.sources.contracts import SourceProfile

_DATE_TYPES = frozenset(
    {"DATE", "DATETIME", "DATETIME2", "SMALLDATETIME", "DATETIMEOFFSET", "TIMESTAMP"}
)
_INT_TYPES = frozenset({"INT", "INTEGER", "BIGINT", "INT64", "INT32", "SMALLINT", "NUMERIC"})
_MEASURE_TYPES = frozenset(
    {"REAL", "FLOAT", "DOUBLE", "DECIMAL", "NUMERIC", "MONEY", "SMALLMONEY", "NUMBER"}
)
_TEXT_TYPES = frozenset({"TEXT", "VARCHAR", "NVARCHAR", "CHAR", "NCHAR", "STRING"})

_DATE_KEY_NAME = re.compile(
    r"(^|_)(date|dt|day|cal|calendar)_?(key|id|sk|num|yyyymmdd)$", re.I
)
_ISO_DATE_NAME = re.compile(
    r"(^|_)(date|dt|ts|timestamp|created_at|updated_at|event_time|"
    r"order_date|invoice_date|sale_date)$",
    re.I,
)
_MONTH_NAME = re.compile(r"(^|_)(year_month|yyyy_mm|yyyymm|month_key|period_month)$", re.I)
_EPOCH_NAME = re.compile(r"(^|_)(epoch|unix_ts|timestamp_s|timestamp_ms|event_epoch)$", re.I)
_PII_TAGS = frozenset({"pii", "sensitive", "identifier", "personal_data", "secret"})
_PII_SEMANTIC = frozenset({"email", "phone", "ssn", "person_name", "full_name", "address", "iban"})
_TIME_ROLES = frozenset({"event_time", "business_date", "transaction_date", "time_key", "date_key"})
_SEMANTIC_TIME_MAP: dict[str, str] = {
    "date": "native_date",
    "datetime": "native_date",
    "timestamp": "native_date",
    "date_key_yyyymmdd": "yyyymmdd_int",
    "yyyymmdd_int": "yyyymmdd_int",
    "iso8601_text": "iso8601_text",
    "iso_timestamp_text": "iso8601_text",
    "iso_date_text": "iso8601_text",
    "epoch_s": "epoch_s",
    "epoch_seconds": "epoch_s",
    "epoch_ms": "epoch_ms",
    "epoch_millis": "epoch_ms",
    "year_month": "yyyy_mm_text",
    "yyyy_mm_text": "yyyy_mm_text",
    "yyyymm_int": "yyyymm_int",
    "month_key_yyyymm": "yyyymm_int",
}
_ACTIVE_ROLES = frozenset({"fact", "mart", "event", "transaction", "telemetry", "aggregate"})
_PASSIVE_ROLES = frozenset({"dimension", "reference", "lookup", "staging", "archive", "config"})


@dataclass(frozen=True, slots=True)
class FieldMetadata:
    """Normalized physical + semantic view of one field on an object."""

    name: str
    data_type: str
    position: int
    is_primary_key: bool
    is_foreign_key: bool
    role: str | None = None
    semantic_type: str | None = None
    tags: tuple[str, ...] = ()
    observe: ObservationPolicy = field(default_factory=ObservationPolicy)

    @property
    def base_type(self) -> str:
        return self.data_type.upper().split("(", 1)[0].strip()

    @property
    def is_pii(self) -> bool:
        if any(t.lower() in _PII_TAGS for t in self.tags):
            return True
        if self.semantic_type and self.semantic_type.lower() in _PII_SEMANTIC:
            return True
        return bool(self.role and self.role.lower() in {"pii", "person_name"})

    @property
    def is_measure(self) -> bool:
        if self.is_primary_key or self.is_foreign_key or self.is_pii:
            return False
        if self.role and self.role.lower() in {"measure", "metric", "amount", "quantity"}:
            return True
        if _DATE_KEY_NAME.search(self.name):
            return False
        return self.base_type in _MEASURE_TYPES

    @property
    def is_text(self) -> bool:
        return self.base_type in _TEXT_TYPES and not self.is_primary_key and not self.is_pii

    def to_column_spec(self) -> ObserveColumnSpec:
        return ObserveColumnSpec(
            name=self.name,
            data_type=self.data_type,
            is_primary_key=self.is_primary_key,
            is_measure=self.is_measure,
            is_text=self.is_text,
            is_pii=self.is_pii,
        )


@dataclass(frozen=True, slots=True)
class ResolvedObjectPlan:
    """Effective observation plan for one object after inheritance and Tarel Wall clamping."""

    graph: str
    object_id: str
    label: str
    namespace: str
    name: str
    kind: str  # table | view | file
    source: str
    connector: str
    requested_level: str
    effective_level: str
    depth: str
    coverage_status: str  # observed | degraded | blind
    coverage_reason: str | None
    cadence: str | None
    min_cohort_size: int
    allow_small_domains: bool
    time_axis: TimeAxisResolution | None
    fields: tuple[FieldMetadata, ...]
    budget: ObservationBudget


def resolve_object_plan(
    *,
    graph: str,
    node: GraphNode,
    fields: tuple[FieldMetadata, ...],
    source: SourceProfile,
    connector_capabilities: frozenset[str],
    connector_available: bool,
    cli_max_level: str | None = None,
    include_draft_observe: bool = False,
) -> ResolvedObjectPlan:
    """Resolve monitoring intent via annotation inheritance and clamp by Tarel Wall."""
    source_policy = ObservationPolicy.from_dict(source.observe)
    obj_policy = ObservationPolicy.from_dict(node.annotation.observe if node.annotation else None)
    budget = obj_policy.budget or source_policy.budget or ObservationBudget()
    min_cohort = (
        obj_policy.min_cohort_size
        if obj_policy.min_cohort_size is not None
        else (
            source_policy.min_cohort_size if source_policy.min_cohort_size is not None else 10
        )
    )
    cadence = obj_policy.cadence or source_policy.cadence
    kind = str(node.metadata.get("kind") or node.type)
    namespace = str(node.metadata.get("namespace") or "main")
    name = str(node.metadata.get("name") or node.label)

    # 1. Resolve raw intent: Built-in (pulse) -> Source default -> Semantic role -> Object override
    requested = source_policy.default_level or "pulse"
    if obj_policy.level is not None:
        requested = obj_policy.level
        # Draft agent proposals cannot silently escalate to deep without validation.
        if (
            not include_draft_observe
            and node.annotation is not None
            and node.annotation.state != "validated"
            and LEVEL_RANK[requested] > LEVEL_RANK["watch"]
        ):
            requested = "watch"
    else:
        role = (node.annotation.role or "").strip().lower() if node.annotation else ""
        if kind == "view":
            requested = "pulse"
        elif role in _ACTIVE_ROLES:
            requested = "standard" if source.allows_enrichment("aggregates") else "watch"
        elif role in _PASSIVE_ROLES:
            requested = "pulse"

    # Clamp by source max_level and CLI override (intent never moves upward)
    effective = requested
    if source_policy.max_level is not None:
        effective = _min_level(effective, source_policy.max_level)
    if cli_max_level is not None:
        effective = _min_level(effective, cli_max_level)

    time_axis = resolve_time_axis(
        fields=fields,
        obj_policy=obj_policy,
        connector=source.connector,
    )

    # 2. Check explicit off
    if effective == "off":
        return _plan(
            graph=graph, node=node, namespace=namespace, name=name, kind=kind,
            source=source, requested=requested, effective="off", status="blind",
            reason="monitoring_off", cadence=cadence, min_cohort=min_cohort,
            time_axis=time_axis, fields=fields, budget=budget,
        )

    # 3. Check connector availability
    if not connector_available:
        return _plan(
            graph=graph, node=node, namespace=namespace, name=name, kind=kind,
            source=source, requested=requested, effective="off", status="blind",
            reason="connector_unavailable", cadence=cadence, min_cohort=min_cohort,
            time_axis=time_axis, fields=fields, budget=budget,
        )

    has_meta = "observe_metadata" in connector_capabilities
    has_win = "observe_window" in connector_capabilities
    has_chk = "observe_check" in connector_capabilities
    if not has_meta and not has_win:
        return _plan(
            graph=graph, node=node, namespace=namespace, name=name, kind=kind,
            source=source, requested=requested, effective="off", status="blind",
            reason="capability_missing", cadence=cadence, min_cohort=min_cohort,
            time_axis=time_axis, fields=fields, budget=budget,
        )

    # 4. Tarel Wall permissions gate (intent NEVER escalates permissions!)
    allows_meta = source.allows_metadata_stats()
    allows_agg = source.allows_enrichment("aggregates")
    if not allows_meta and not allows_agg:
        return _plan(
            graph=graph, node=node, namespace=namespace, name=name, kind=kind,
            source=source, requested=requested, effective="off", status="blind",
            reason="permission_denied", cadence=cadence, min_cohort=min_cohort,
            time_axis=time_axis, fields=fields, budget=budget,
        )

    status = "observed"
    reason: str | None = None

    if LEVEL_RANK[effective] >= LEVEL_RANK["watch"] and not allows_agg:
        # Clamped to L0 pulse if metadata_stats is permitted
        effective = "pulse"
        status = "degraded"
        reason = "permission_clamped_to_pulse"

    # Views without an explicit watch/standard/deep override & time axis never run Stage 2
    if kind == "view" and effective == "pulse":
        status = "degraded"
        reason = reason or "virtual_view_uncounted"

    if LEVEL_RANK[effective] >= LEVEL_RANK["watch"] and not has_win:
        effective = "pulse"
        status = "degraded"
        reason = "metadata_only"

    if LEVEL_RANK[effective] == LEVEL_RANK["deep"] and not has_chk:
        effective = "standard" if has_win else "pulse"
        status = "degraded"
        reason = reason or "conservation_capability_missing"

    if (
        LEVEL_RANK[effective] >= LEVEL_RANK["watch"]
        and time_axis is None
        and source.connector != "files"
    ):
        effective = "pulse"
        status = "degraded"
        reason = "no_time_axis"

    return _plan(
        graph=graph, node=node, namespace=namespace, name=name, kind=kind,
        source=source, requested=requested, effective=effective, status=status,
        reason=reason, cadence=cadence, min_cohort=min_cohort,
        time_axis=time_axis, fields=fields, budget=budget,
    )


def resolve_time_axis(
    *,
    fields: tuple[FieldMetadata, ...],
    obj_policy: ObservationPolicy,
    connector: str,
) -> TimeAxisResolution | None:
    """Resolve the Semantic Time Axis in strict 4-step precedence order."""
    by_name = {f.name: f for f in fields}

    # Step 1: Explicit observation annotation on object or field
    if obj_policy.time_field and obj_policy.time_field in by_name:
        target = by_name[obj_policy.time_field]
        enc = _resolve_encoding(target, obj_policy.time_encoding)
        return TimeAxisResolution(target.name, enc, "explicit_annotation")
    for f in fields:
        if f.observe.time_encoding and f.observe.time_encoding in TIME_ENCODINGS:
            return TimeAxisResolution(f.name, f.observe.time_encoding, "explicit_annotation")

    # Step 2: Validated or annotated semantic role / semantic_type
    for f in fields:
        sem = (f.semantic_type or "").strip().lower()
        role = (f.role or "").strip().lower()
        if sem in _SEMANTIC_TIME_MAP:
            return TimeAxisResolution(f.name, _SEMANTIC_TIME_MAP[sem], "semantic_annotation")
        if role in _TIME_ROLES:
            return TimeAxisResolution(f.name, _resolve_encoding(f, None), "semantic_annotation")

    # Step 3: Deterministic physical date, YYYYMMDD integer date key, epoch, or ISO text heuristic
    for f in fields:
        if f.base_type in _DATE_TYPES and not (
            connector == "sqlserver" and f.base_type == "TIMESTAMP"
        ):
            return TimeAxisResolution(f.name, "native_date", "heuristic")
    for f in fields:
        if f.base_type in _INT_TYPES and not f.is_primary_key and _DATE_KEY_NAME.search(f.name):
            return TimeAxisResolution(f.name, "yyyymmdd_int", "heuristic")
    for f in fields:
        if f.base_type in _INT_TYPES and _EPOCH_NAME.search(f.name):
            enc = "epoch_ms" if "ms" in f.name.lower() else "epoch_s"
            return TimeAxisResolution(f.name, enc, "heuristic")
    for f in fields:
        if f.base_type in _TEXT_TYPES and _ISO_DATE_NAME.search(f.name):
            return TimeAxisResolution(f.name, "iso8601_text", "heuristic")

    for f in fields:
        if _MONTH_NAME.search(f.name):
            if f.base_type in _INT_TYPES:
                return TimeAxisResolution(f.name, "yyyymm_int", "heuristic")
            if f.base_type in _TEXT_TYPES:
                return TimeAxisResolution(f.name, "yyyy_mm_text", "heuristic")

    # Step 4: Honest fallback (None -> degraded: no_time_axis)
    return None


def prioritize_columns(
    fields: tuple[FieldMetadata, ...],
    *,
    time_field: str | None,
    obj_policy: ObservationPolicy,
    max_columns: int,
) -> tuple[ObserveColumnSpec, ...]:
    """Deterministically prioritize columns up to max_columns to keep wide ERP tables cheap."""
    excluded = set(obj_policy.exclude_fields)
    included = set(obj_policy.include_fields)
    candidates = [f for f in fields if f.name != time_field and f.name not in excluded]

    def _priority(item: FieldMetadata) -> tuple[int, int]:
        if item.name in included:
            return (0, item.position)
        if item.is_primary_key:
            return (1, item.position)
        if item.is_measure:
            return (2, item.position)
        if item.is_foreign_key:
            return (3, item.position)
        if item.role is not None:
            return (4, item.position)
        return (5, item.position)

    ordered = sorted(candidates, key=_priority)
    return tuple(item.to_column_spec() for item in ordered[: max(1, max_columns)])


def _resolve_encoding(field: FieldMetadata, explicit: str | None) -> str:
    if explicit and explicit in TIME_ENCODINGS:
        return explicit
    sem = (field.semantic_type or "").strip().lower()
    if sem in _SEMANTIC_TIME_MAP:
        return _SEMANTIC_TIME_MAP[sem]
    if field.base_type in _INT_TYPES:
        if _MONTH_NAME.search(field.name):
            return "yyyymm_int"
        if _EPOCH_NAME.search(field.name):
            return "epoch_ms" if "ms" in field.name.lower() else "epoch_s"
        return "yyyymmdd_int"
    if field.base_type in _TEXT_TYPES:
        return "yyyy_mm_text" if _MONTH_NAME.search(field.name) else "iso8601_text"
    return "native_date"


def _min_level(a: str, b: str) -> str:
    return OBSERVE_LEVELS[min(LEVEL_RANK[a], LEVEL_RANK[b])]


def _plan(
    *,
    graph: str,
    node: GraphNode,
    namespace: str,
    name: str,
    kind: str,
    source: SourceProfile,
    requested: str,
    effective: str,
    status: str,
    reason: str | None,
    cadence: str | None,
    min_cohort: int,
    time_axis: TimeAxisResolution | None,
    fields: tuple[FieldMetadata, ...],
    budget: ObservationBudget,
) -> ResolvedObjectPlan:
    return ResolvedObjectPlan(
        graph=graph,
        object_id=node.id,
        label=node.label,
        namespace=namespace,
        name=name,
        kind=kind,
        source=source.name,
        connector=source.connector,
        requested_level=requested,
        effective_level=effective,
        depth=DEPTH_CODE[effective],
        coverage_status=status,
        coverage_reason=reason,
        cadence=cadence,
        min_cohort_size=min_cohort,
        allow_small_domains=source.allows_enrichment("small_domains"),
        time_axis=time_axis,
        fields=fields,
        budget=budget,
    )
