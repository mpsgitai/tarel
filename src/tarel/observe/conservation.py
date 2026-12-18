"""Stage 3 Cross-Layer Measure Conservation & Key Referential Coverage (L3 deep)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from tarel.connectors.application import ConfiguredConnector
from tarel.connectors.contracts import ConnectorFailure
from tarel.connectors.observe_contracts import (
    ObserveCheckConnector,
    ObserveCheckRequest,
    ObserveTimeAxis,
)
from tarel.graph.contracts import GraphDocument, GraphNode
from tarel.observe.contracts import (
    ObserveError,
    Signal,
    StoredObservation,
)
from tarel.observe.policy import FieldMetadata

CONSERVATION_MODES = frozenset({"exact", "bounded_subset"})


@dataclass(frozen=True, slots=True)
class JoinOrphanTarget:
    """Confirmed FK/lookup target on an upstream fact for correlated orphan-rate checking."""

    fact_key_field: str
    dim_namespace: str
    dim_object_name: str
    dim_key_field: str
    dim_object_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConservationSpec:
    """Grain-independent mass-balance contract along a lineage edge U -> D."""

    upstream_object_id: str
    downstream_object_id: str
    upstream_field: str
    downstream_field: str
    grain: str = "total"  # day | month | total
    mode: str = "exact"  # exact | bounded_subset
    tolerance: float = 0.001

    def to_dict(self) -> dict[str, object]:
        return {
            "downstream_field": self.downstream_field,
            "grain": self.grain,
            "mode": self.mode,
            "tolerance": self.tolerance,
            "upstream_field": self.upstream_field,
            "upstream_object_id": self.upstream_object_id,
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        downstream_object_id: str,
    ) -> ConservationSpec:
        up_obj = str(data.get("upstream_object_id") or "").strip()
        up_f = str(data.get("upstream_field") or "").strip()
        dn_f = str(data.get("downstream_field") or "").strip()
        if not up_obj or not up_f or not dn_f:
            raise ObserveError(
                "invalid_conservation",
                "Conservation spec requires upstream_object_id, upstream_field, downstream_field.",
            )
        grain = str(data.get("grain") or "total").strip()
        if grain not in {"day", "month", "total"}:
            raise ObserveError("invalid_conservation", f"Invalid conservation grain: {grain}")
        mode = str(data.get("mode") or "exact").strip()
        if mode not in CONSERVATION_MODES:
            raise ObserveError("invalid_conservation", f"Invalid conservation mode: {mode}")
        raw_tol = data.get("tolerance", 0.001)
        tol = float(raw_tol) if isinstance(raw_tol, (int, float)) else 0.001
        return cls(
            upstream_object_id=up_obj,
            downstream_object_id=downstream_object_id,
            upstream_field=up_f,
            downstream_field=dn_f,
            grain=grain,
            mode=mode,
            tolerance=max(0.0, tol),
        )


@dataclass(frozen=True, slots=True)
class ConservationCheckContext:
    """Resolved execution endpoints for one side of a conservation check."""

    graph: str
    object_id: str
    label: str
    namespace: str
    object_name: str
    configured: ConfiguredConnector
    time_axis: ObserveTimeAxis | None
    fk_targets: tuple[JoinOrphanTarget, ...] = ()


def discover_conservation_specs(
    *,
    deep_object_ids: set[str],
    nodes_by_id: Mapping[str, GraphNode],
    fields_by_obj: Mapping[str, tuple[FieldMetadata, ...]],
    lineage_edges: Sequence[tuple[str, str]],
    documents: Sequence[GraphDocument],
) -> tuple[ConservationSpec, ...]:
    """Collect explicit conservation specs plus inferred measure links on L3 deep edges."""
    specs: list[ConservationSpec] = []
    seen: set[tuple[str, str, str, str]] = set()

    def _add(spec: ConservationSpec) -> None:
        key = (
            spec.upstream_object_id,
            spec.downstream_object_id,
            spec.upstream_field,
            spec.downstream_field,
        )
        if key not in seen:
            seen.add(key)
            specs.append(spec)

    # 1. Explicit conservation specs on object annotation (`observe.conservation`)
    for oid, node in nodes_by_id.items():
        if not node.annotation or not node.annotation.observe:
            continue
        raw_list = node.annotation.observe.get("conservation")
        if not isinstance(raw_list, list):
            continue
        for item in raw_list:
            if isinstance(item, dict):
                _add(ConservationSpec.from_dict(item, downstream_object_id=oid))

    # 2. Explicit conservation specs on graph edges (`edge.metadata["conservation"]`)
    for doc in documents:
        for edge in doc.edges:
            raw_c = edge.metadata.get("conservation")
            if isinstance(raw_c, dict):
                merged = {"upstream_object_id": edge.source_id, **raw_c}
                _add(ConservationSpec.from_dict(merged, downstream_object_id=edge.target_id))

    # 3. Auto-infer matching additive measure names for L3 deep downstream edges
    for up_id, down_id in lineage_edges:
        if down_id not in deep_object_ids:
            continue
        up_measures = {
            f.name.lower(): f.name for f in fields_by_obj.get(up_id, ()) if f.is_measure
        }
        down_measures = {
            f.name.lower(): f.name for f in fields_by_obj.get(down_id, ()) if f.is_measure
        }
        for lower_name, up_name in sorted(up_measures.items()):
            if lower_name in down_measures:
                _add(
                    ConservationSpec(
                        upstream_object_id=up_id,
                        downstream_object_id=down_id,
                        upstream_field=up_name,
                        downstream_field=down_measures[lower_name],
                        grain="total",
                        mode="exact",
                        tolerance=0.001,
                    )
                )
    return tuple(specs)


def fk_targets_for_graph(doc: GraphDocument) -> dict[str, tuple[JoinOrphanTarget, ...]]:
    """Extract confirmed foreign-key join targets per object from graph edges."""
    nodes = doc.node_by_id()
    by_obj: dict[str, list[JoinOrphanTarget]] = {}
    for edge in doc.edges:
        if edge.type not in {"foreign_key", "references"}:
            continue
        src = nodes.get(edge.source_id)
        dst = nodes.get(edge.target_id)
        if src is None or dst is None:
            continue
        from_cols = edge.metadata.get("from_fields") or edge.metadata.get("source_fields")
        to_cols = edge.metadata.get("to_fields") or edge.metadata.get("target_fields")
        if (
            isinstance(from_cols, list)
            and isinstance(to_cols, list)
            and len(from_cols) == 1
            and len(to_cols) == 1
        ):
            by_obj.setdefault(src.id, []).append(
                JoinOrphanTarget(
                    fact_key_field=str(from_cols[0]),
                    dim_namespace=str(dst.metadata.get("namespace") or "main"),
                    dim_object_name=str(dst.metadata.get("name") or dst.label),
                    dim_key_field=str(to_cols[0]),
                    dim_object_id=dst.id,
                )
            )
    return {oid: tuple(items) for oid, items in by_obj.items()}


@dataclass(frozen=True, slots=True)
class ConservationCheckOutcome:
    """Persisted result of one Stage 3 cross-layer conservation evaluation."""

    graph_name: str
    object_id: str
    upstream_object_id: str
    field_name: str
    bucket_date: str
    mass_ratio: float
    breached: bool
    details: dict[str, object]


def run_conservation_check(
    spec: ConservationSpec,
    *,
    upstream: ConservationCheckContext,
    downstream: ConservationCheckContext,
    as_of: str,
) -> tuple[list[StoredObservation], ConservationCheckOutcome | None, int]:
    """Execute Stage 3 measure_sum on both sides + correlated key_orphan_rate on breach."""
    checks_run = 0
    up_conn = upstream.configured.connector
    dn_conn = downstream.configured.connector
    if (
        "observe_check" not in up_conn.manifest.capabilities
        or "observe_check" not in dn_conn.manifest.capabilities
    ):
        return [], None, 0

    try:
        up_res = cast(ObserveCheckConnector, up_conn).observe_check(
            ObserveCheckRequest(
                url=upstream.configured.url,
                database=upstream.configured.database,
                check_kind="measure_sum",
                namespace=upstream.namespace,
                object_name=upstream.object_name,
                time_axis=upstream.time_axis if spec.grain != "total" else None,
                measure_field=spec.upstream_field,
                grain=spec.grain,
                credential=upstream.configured.credential,
            )
        )
        checks_run += 1
        dn_res = cast(ObserveCheckConnector, dn_conn).observe_check(
            ObserveCheckRequest(
                url=downstream.configured.url,
                database=downstream.configured.database,
                check_kind="measure_sum",
                namespace=downstream.namespace,
                object_name=downstream.object_name,
                time_axis=downstream.time_axis if spec.grain != "total" else None,
                measure_field=spec.downstream_field,
                grain=spec.grain,
                credential=downstream.configured.credential,
            )
        )
        checks_run += 1
    except ConnectorFailure:
        return [], None, checks_run

    up_map = {b.bucket: b for b in up_res.buckets}
    dn_map = {b.bucket: b for b in dn_res.buckets}
    all_buckets = sorted(set(up_map) | set(dn_map))
    if not all_buckets:
        return [], None, checks_run

    obs: list[StoredObservation] = []
    breached = False
    worst_detail: dict[str, object] | None = None
    worst_ratio: float | None = None

    for b in all_buckets:
        u_b = up_map.get(b)
        d_b = dn_map.get(b)
        u_sum = u_b.sum_value if (u_b and u_b.sum_value is not None) else 0.0
        d_sum = d_b.sum_value if (d_b and d_b.sum_value is not None) else 0.0
        u_rows = u_b.row_count if u_b else 0
        d_rows = d_b.row_count if d_b else 0
        if abs(u_sum) < 1e-12:
            if abs(d_sum) < 1e-12:
                continue
            # Upstream is 0 while downstream has nonzero mass -> explicit conservation breach!
            breached = True
            ratio = 0.0
            missing = round(d_sum - u_sum, 4)
            if worst_ratio is None or abs(ratio - 1.0) >= abs(worst_ratio - 1.0):
                worst_ratio = ratio
                worst_detail = {
                    "bucket": b,
                    "downstream_field": spec.downstream_field,
                    "downstream_rows": d_rows,
                    "downstream_sum": round(d_sum, 4),
                    "grain": spec.grain,
                    "mass_delta": missing,
                    "mass_ratio": ratio,
                    "mode": spec.mode,
                    "tolerance": spec.tolerance,
                    "upstream_field": spec.upstream_field,
                    "upstream_label": upstream.label,
                    "upstream_object_id": upstream.object_id,
                    "upstream_rows": u_rows,
                    "upstream_sum": round(u_sum, 4),
                    "upstream_zero_breach": True,
                }
            continue
        ratio = round(d_sum / u_sum, 6)
        missing = round(d_sum - u_sum, 4)
        is_bad = (
            abs(ratio - 1.0) > spec.tolerance
            if spec.mode == "exact"
            else ratio > 1.0 + spec.tolerance
        )
        if is_bad:
            breached = True
            if worst_ratio is None or abs(ratio - 1.0) > abs(worst_ratio - 1.0):
                worst_ratio = ratio
                worst_detail = {
                    "bucket": b,
                    "downstream_field": spec.downstream_field,
                    "downstream_rows": d_rows,
                    "downstream_sum": round(d_sum, 4),
                    "grain": spec.grain,
                    "mass_delta": missing,
                    "mass_ratio": ratio,
                    "mode": spec.mode,
                    "tolerance": spec.tolerance,
                    "upstream_field": spec.upstream_field,
                    "upstream_label": upstream.label,
                    "upstream_object_id": upstream.object_id,
                    "upstream_rows": u_rows,
                    "upstream_sum": round(u_sum, 4),
                }

    # If breached, probe upstream FK targets for correlated key_orphan_rate (0 raw keys!)
    orphan_findings: list[dict[str, object]] = []
    if breached and upstream.fk_targets:
        for fk in upstream.fk_targets:
            try:
                fk_res = cast(ObserveCheckConnector, up_conn).observe_check(
                    ObserveCheckRequest(
                        url=upstream.configured.url,
                        database=upstream.configured.database,
                        check_kind="key_orphan_rate",
                        namespace=upstream.namespace,
                        object_name=upstream.object_name,
                        time_axis=upstream.time_axis if spec.grain != "total" else None,
                        key_field=fk.fact_key_field,
                        dim_namespace=fk.dim_namespace,
                        dim_object=fk.dim_object_name,
                        dim_key_field=fk.dim_key_field,
                        credential=upstream.configured.credential,
                    )
                )
                checks_run += 1
            except ConnectorFailure:
                continue
            for fb in fk_res.buckets:
                if fb.orphan_rows and fb.orphan_rows > 0 and fb.orphan_rate is not None:
                    orphan_findings.append(
                        {
                            "dim_key_field": fk.dim_key_field,
                            "dim_object": f"{fk.dim_namespace}.{fk.dim_object_name}",
                            "dim_object_id": fk.dim_object_id,
                            "fact_key_field": fk.fact_key_field,
                            "orphan_rate": fb.orphan_rate,
                            "orphan_rows": fb.orphan_rows,
                            "total_rows": fb.row_count,
                        }
                    )
                    obs.append(
                        StoredObservation(
                            object_id=upstream.object_id,
                            field_name=fk.fact_key_field,
                            metric="orphan_rate",
                            value=fb.orphan_rate,
                            origin="conservation_query",
                            bucket_date=as_of,
                        )
                    )

    total_u = sum(b.sum_value for b in up_res.buckets if b.sum_value is not None)
    total_d = sum(b.sum_value for b in dn_res.buckets if b.sum_value is not None)
    rep_ratio = worst_ratio if worst_ratio is not None else (
        round(total_d / total_u, 6) if total_u else 1.0
    )

    obs.append(
        StoredObservation(
            object_id=downstream.object_id,
            field_name=spec.downstream_field,
            upstream_object_id=upstream.object_id,
            metric="mass_ratio",
            value=rep_ratio,
            origin="conservation_query",
            bucket_date=as_of,
        )
    )
    detail_payload: dict[str, object] = worst_detail or {
        "bucket": "total",
        "downstream_field": spec.downstream_field,
        "downstream_rows": sum(b.row_count for b in dn_res.buckets),
        "downstream_sum": round(total_d, 4),
        "grain": spec.grain,
        "mass_delta": round(total_d - total_u, 4),
        "mass_ratio": rep_ratio,
        "mode": spec.mode,
        "tolerance": spec.tolerance,
        "upstream_field": spec.upstream_field,
        "upstream_label": upstream.label,
        "upstream_object_id": upstream.object_id,
        "upstream_rows": sum(b.row_count for b in up_res.buckets),
        "upstream_sum": round(total_u, 4),
    }
    if orphan_findings:
        detail_payload["orphan_checks"] = orphan_findings

    outcome = ConservationCheckOutcome(
        graph_name=downstream.graph,
        object_id=downstream.object_id,
        upstream_object_id=upstream.object_id,
        field_name=spec.downstream_field,
        bucket_date=as_of,
        mass_ratio=rep_ratio,
        breached=breached,
        details=detail_payload,
    )
    return obs, outcome, checks_run


def evaluate_conservation_signals(
    *,
    conservation_records: Sequence[tuple[str, str | None, str | None, float, dict[str, Any]]],
    labels: Mapping[str, str],
) -> list[Signal]:
    """Turn recorded Stage 3 conservation breach payloads into crisp high-severity Signals."""
    signals: list[Signal] = []
    for obj_id, field_name, up_id, ratio, detail in conservation_records:
        down_label = labels.get(obj_id, obj_id)
        up_label = str(detail.get("upstream_label") or labels.get(up_id or "", up_id or "upstream"))
        up_field = str(detail.get("upstream_field") or field_name or "measure")
        dn_field = str(detail.get("downstream_field") or field_name or "measure")
        bucket = str(detail.get("bucket") or "total")
        delta = float(detail.get("mass_delta") or 0.0)
        tol = float(detail.get("tolerance") or 0.001)
        pct = 100.0 * (ratio - 1.0)
        summary = (
            f"Mass balance breach on {up_label}.{up_field} -> {down_label}.{dn_field} "
            f"({bucket}): ratio={ratio:.4f} ({pct:+.2f}%, {delta:+,.2f} missing vs 1.000 ±{tol:g})."
        )
        orphans = detail.get("orphan_checks")
        if isinstance(orphans, list) and orphans:
            top = orphans[0]
            if isinstance(top, dict):
                summary += (
                    f" Correlated key check: {up_label}.{top['fact_key_field']} -> "
                    f"{top['dim_object']}.{top['dim_key_field']}: "
                    f"orphan_rate={float(top['orphan_rate']):.2%} "
                    f"({top['orphan_rows']}/{top['total_rows']} rows unmatched)."
                )
        signals.append(
            Signal(
                object_id=obj_id,
                category="conservation",
                rule="mass_balance_breach",
                score=round(abs(pct), 4),
                strength=max(2.5, abs(pct)),
                summary=summary,
                origin="conservation_query",
                field=dn_field,
                upstream_object_id=up_id,
                value=ratio,
                expected_range=(round(1.0 - tol, 6), round(1.0 + tol, 6)),
                details=dict(detail),
            )
        )
    return signals


def encode_conservation_meta(detail: Mapping[str, object]) -> str:
    return json.dumps(dict(detail), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
