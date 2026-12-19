"""Observation use cases: run, digest, coverage, ignore, and annotation policy updates."""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from tarel.connectors.application import ConfiguredConnector, configured_connector
from tarel.connectors.contracts import ConnectorFailure
from tarel.connectors.host import check_connector
from tarel.connectors.observe_contracts import (
    MONTH_ENCODINGS,
    TIME_ENCODINGS,
    ObjectMetadataSnapshot,
    ObserveMetadataConnector,
    ObserveMetadataRequest,
    ObserveObjectRef,
    ObserveTimeAxis,
    ObserveWindowConnector,
    ObserveWindowRequest,
    month_end,
)
from tarel.errors import TarelError
from tarel.graph.contracts import AnnotationProvenance, GraphAnnotation, GraphDocument, GraphNode
from tarel.graph.revision import graph_revision, physical_graph_revision
from tarel.lineage.application import table_lineage_view_use_case
from tarel.observe.conservation import (
    ConservationCheckContext,
    ConservationSpec,
    discover_conservation_specs,
    evaluate_conservation_signals,
    fk_targets_for_graph,
    run_conservation_check,
)
from tarel.observe.contracts import (
    DEPTH_CODE,
    LEVEL_RANK,
    OBSERVE_COVERAGE_CONTRACT_VERSION,
    OBSERVE_DIGEST_CONTRACT_VERSION,
    CoverageEntry,
    IgnoredWindow,
    ObservationPolicy,
    ObserveCoverageResult,
    ObserveDigestResult,
    ObserveError,
    ObserveIgnoreResult,
    ObserveRunResult,
    PulseEntry,
    RunCostSummary,
    StoredObservation,
)
from tarel.observe.detector import (
    ObservationSeries,
    build_coverage_ledger,
    evaluate_observations,
    month_grained_objects,
)
from tarel.observe.policy import (
    FieldMetadata,
    ResolvedObjectPlan,
    prioritize_columns,
    resolve_object_plan,
)
from tarel.runtime import TarelRuntime, resolve_runtime
from tarel.sources.contracts import SourceProfile, config_reference_parts
from tarel.workspaces.application import resolve_workspace_scope_use_case


@dataclass(frozen=True, slots=True)
class _ScopedGraph:
    name: str
    document: GraphDocument
    revision: str
    physical_revision: str
    source: SourceProfile | None
    objects: tuple[GraphNode, ...]
    fields_by_obj: dict[str, tuple[FieldMetadata, ...]]
    primary_keys: dict[str, set[str]]


def observe_run_use_case(
    *,
    graphs: Sequence[str] = (),
    workspace: str | None = None,
    systems: Sequence[str] = (),
    areas: Sequence[str] = (),
    zones: Sequence[str] = (),
    lookback_days: int = 7,
    as_of: str | None = None,
    max_level: str | None = None,
    force_stage2: bool = False,
    include_draft_observe: bool = False,
    runtime: TarelRuntime | None = None,
) -> ObserveRunResult:
    """Execute Stage 1 metadata pulse and change-gated Stage 2 sketches across scope."""
    started_total = time.perf_counter()
    rt = resolve_runtime(runtime)
    if max_level is not None and max_level not in LEVEL_RANK:
        raise ObserveError("invalid_level", f"Unknown observation level: {max_level}")
    as_of_date = _parse_as_of(as_of)
    observed_at = _observed_at_iso(as_of)
    run_id = f"run_{as_of_date.strftime('%Y%m%d')}_{uuid.uuid4().hex[:8]}"

    scope_desc, scoped_graphs, edges = _resolve_scope(
        rt, graphs=graphs, workspace=workspace, systems=systems, areas=areas, zones=zones
    )
    store = _store(rt)

    all_entries: list[CoverageEntry] = []
    total_obs_written = 0
    total_s1 = 0
    total_s2 = 0
    total_s2_skipped = 0
    total_s3 = 0
    total_bytes = 0
    sidecars: list[str] = []

    for sg in scoped_graphs:
        graph_started = time.perf_counter()
        g_obs: list[StoredObservation] = []
        g_entries: list[CoverageEntry] = []
        g_state_updates: list[tuple[str, str | None, str | None, CoverageEntry]] = []
        g_s1 = 0
        g_s2 = 0
        g_s2_skip = 0
        g_s3 = 0
        g_bytes = 0

        if sg.source is None:
            for node in sg.objects:
                entry = CoverageEntry(
                    graph=sg.name,
                    object_id=node.id,
                    label=node.label,
                    source="unmapped",
                    connector="none",
                    status="blind",
                    depth="off",
                    requested_level="pulse",
                    effective_level="off",
                    reason="source_not_found",
                )
                g_entries.append(entry)
                g_state_updates.append((node.id, None, None, entry))
        else:
            source = sg.source
            conn_check = _safe_check_connector(source.connector)
            caps = frozenset(conn_check.capabilities) if conn_check else frozenset()
            available = bool(conn_check and conn_check.available)

            plans = [
                resolve_object_plan(
                    graph=sg.name,
                    node=node,
                    fields=sg.fields_by_obj.get(node.id, ()),
                    source=source,
                    connector_capabilities=caps,
                    connector_available=available,
                    cli_max_level=max_level,
                    include_draft_observe=include_draft_observe,
                )
                for node in sg.objects
            ]

            blind_plans = [p for p in plans if p.coverage_status == "blind"]
            active_plans = [p for p in plans if p.coverage_status != "blind"]
            for p in blind_plans:
                entry = _entry_from_plan(p)
                g_entries.append(entry)
                g_state_updates.append((p.object_id, None, None, entry))

            if active_plans:
                configured = _resolve_configured_connector(rt, source)
                if configured is None:
                    for p in active_plans:
                        entry = _entry_from_plan(
                            p, status="blind", depth="off", effective="off",
                            reason="source_config_not_resolved",
                        )
                        g_entries.append(entry)
                        g_state_updates.append((p.object_id, None, None, entry))
                else:
                    prev_tokens = store.load_version_tokens(sg.name)
                    sketch_state = store.load_sketch_state(sg.name)
                    source_budget = ObservationPolicy.from_dict(source.observe).budget
                    max_s2_objs = source_budget.max_stage2_objects if source_budget else 50
                    max_src_secs = source_budget.max_source_seconds if source_budget else 60.0

                    with configured.session():
                        # Stage 1: single batch metadata pulse
                        snaps_by_key: dict[tuple[str, str], ObjectMetadataSnapshot] = {}
                        meta_failed = False
                        if "observe_metadata" in caps:
                            refs = tuple(
                                ObserveObjectRef(p.namespace, p.name, p.kind) for p in active_plans
                            )
                            try:
                                meta_res = cast(
                                    ObserveMetadataConnector, configured.connector
                                ).observe_metadata(
                                    ObserveMetadataRequest(
                                        url=configured.url,
                                        database=configured.database,
                                        objects=refs,
                                        allow_aggregate_fallback=source.allows_enrichment(
                                            "aggregates"
                                        ),
                                        credential=configured.credential,
                                    )
                                )
                                g_s1 += len(meta_res.snapshots)
                                for meta_snap in meta_res.snapshots:
                                    key = (meta_snap.namespace, meta_snap.object_name)
                                    snaps_by_key[key] = meta_snap
                            except ConnectorFailure:
                                snaps_by_key = {}
                                meta_failed = True

                        # Priority sort for Stage 2: deep > standard > watch
                        stage2_candidates = sorted(
                            [
                                p
                                for p in active_plans
                                if LEVEL_RANK[p.effective_level] >= LEVEL_RANK["watch"]
                            ],
                            key=lambda p: (-LEVEL_RANK[p.effective_level], p.object_id),
                        )
                        stage2_allowed_ids = {p.object_id for p in stage2_candidates[:max_s2_objs]}

                        for p in active_plans:
                            snap: ObjectMetadataSnapshot | None = snaps_by_key.get(
                                (p.namespace, p.name)
                            )
                            snap_origin = snap.origin if snap else "catalog_stats"
                            snap_est = snap.is_estimate if snap else True
                            token = snap.version_token if snap else None
                            last_mod = snap.last_modified_at if snap else None

                            if snap is not None:
                                if snap.row_count is not None:
                                    g_obs.append(
                                        StoredObservation(
                                            object_id=p.object_id,
                                            metric="rows",
                                            value=float(snap.row_count),
                                            origin=snap.origin,
                                            is_estimate=snap.is_estimate,
                                        )
                                    )
                                if snap.byte_size is not None:
                                    g_obs.append(
                                        StoredObservation(
                                            object_id=p.object_id,
                                            metric="byte_size",
                                            value=float(snap.byte_size),
                                            origin=snap.origin,
                                            is_estimate=snap.is_estimate,
                                        )
                                    )
                                for col_stat in snap.column_stats:
                                    if col_stat.null_rate is not None:
                                        g_obs.append(
                                            StoredObservation(
                                                object_id=p.object_id,
                                                field_name=col_stat.field_name,
                                                metric="null_rate",
                                                value=col_stat.null_rate,
                                                origin=snap.origin,
                                                is_estimate=col_stat.is_estimate,
                                            )
                                        )

                            if LEVEL_RANK[p.effective_level] < LEVEL_RANK["watch"]:
                                status = p.coverage_status
                                reason = p.coverage_reason
                                eff_depth: str | None = None
                                eff_level: str | None = None
                                if meta_failed:
                                    status = "blind"
                                    eff_depth = "off"
                                    eff_level = "off"
                                    reason = "metadata_query_failed"
                                elif snap is None or snap.note == "object_not_found":
                                    status = "blind"
                                    eff_depth = "off"
                                    eff_level = "off"
                                    reason = "object_not_found"
                                elif snap.note == "virtual_view":
                                    status = "degraded"
                                    reason = reason or "virtual_view_uncounted"
                                elif snap.note == "no_catalog_stats":
                                    status = "degraded"
                                    reason = reason or "no_catalog_stats"
                                entry = _entry_from_plan(
                                    p,
                                    status=status,
                                    depth=eff_depth,
                                    effective=eff_level,
                                    reason=reason,
                                    origin=None if status == "blind" else snap_origin,
                                    is_estimate=snap_est,
                                )
                                g_entries.append(entry)
                                g_state_updates.append(
                                    (
                                        p.object_id,
                                        token if entry.status == "observed" else None,
                                        last_mod,
                                        entry,
                                    )
                                )
                                continue

                            # Change-gate check
                            prev_token, _ = prev_tokens.get(p.object_id, (None, None))
                            # A new time axis needs fresh windows even on unchanged data, until
                            # Stage 2 has recorded them (a budget-capped run does not count). A
                            # month grain also re-reads once after a sketched month has closed,
                            # so the completed month is recorded as a baseline.
                            prev_axis, sketched_on = sketch_state.get(p.object_id, (None, None))
                            axis_changed = p.time_axis is not None and (
                                prev_axis != f"{p.time_axis.field}|{p.time_axis.encoding}"
                                or (
                                    p.time_axis.encoding in MONTH_ENCODINGS
                                    and (sketched_on or "")[:7] < as_of_date.isoformat()[:7]
                                )
                            )
                            if (
                                not force_stage2
                                and not axis_changed
                                and token is not None
                                and prev_token is not None
                                and token == prev_token
                            ):
                                g_s2_skip += 1
                                entry = _entry_from_plan(
                                    p,
                                    origin=snap_origin,
                                    is_estimate=snap_est,
                                    stage2_skipped=True,
                                )
                                g_entries.append(entry)
                                g_state_updates.append((p.object_id, token, last_mod, entry))
                                continue

                            # Budget cap check
                            elapsed = time.perf_counter() - graph_started
                            if p.object_id not in stage2_allowed_ids or elapsed > max_src_secs:
                                entry = _entry_from_plan(
                                    p,
                                    status="degraded",
                                    depth="L0",
                                    effective="pulse",
                                    reason="budget_capped",
                                    origin=snap_origin,
                                    is_estimate=snap_est,
                                )
                                g_entries.append(entry)
                                g_state_updates.append((p.object_id, None, last_mod, entry))
                                continue

                            # Stage 2 bounded window sketch
                            obj_node = next(n for n in sg.objects if n.id == p.object_id)
                            obj_pol = ObservationPolicy.from_dict(
                                obj_node.annotation.observe if obj_node.annotation else None
                            )
                            first_day = as_of_date - timedelta(days=max(1, lookback_days) - 1)
                            t_axis = (
                                ObserveTimeAxis(
                                    field=p.time_axis.field,
                                    encoding=p.time_axis.encoding,
                                    start_date=first_day.isoformat(),
                                    end_date=as_of_date.isoformat(),
                                )
                                if p.time_axis is not None
                                else None
                            )
                            cols = prioritize_columns(
                                p.fields,
                                time_field=p.time_axis.field if p.time_axis else None,
                                obj_policy=obj_pol,
                                max_columns=p.budget.max_columns,
                            )
                            try:
                                win_res = cast(
                                    ObserveWindowConnector, configured.connector
                                ).observe_window(
                                    ObserveWindowRequest(
                                        url=configured.url,
                                        database=configured.database,
                                        namespace=p.namespace,
                                        object_name=p.name,
                                        time_axis=t_axis,
                                        columns=cols,
                                        as_of=as_of_date.isoformat(),
                                        lookback_days=lookback_days,
                                        include_quantiles=LEVEL_RANK[p.effective_level]
                                        >= LEVEL_RANK["standard"],
                                        allow_small_domains=p.allow_small_domains
                                        and LEVEL_RANK[p.effective_level] >= LEVEL_RANK["standard"],
                                        min_cohort_size=p.min_cohort_size,
                                        max_columns=p.budget.max_columns,
                                        timeout_seconds=p.budget.max_query_seconds,
                                        max_file_bytes=p.budget.max_file_bytes,
                                        expected_headers=tuple(f.name for f in p.fields),
                                        credential=configured.credential,
                                    )
                                )
                                g_s2 += 1
                                if win_res.bytes_scanned:
                                    g_bytes += win_res.bytes_scanned
                                for pt in win_res.points:
                                    if pt.suppressed_reason is not None:
                                        continue
                                    g_obs.append(
                                        StoredObservation(
                                            object_id=p.object_id,
                                            metric=pt.metric,
                                            value=pt.value,
                                            origin=pt.origin,
                                            bucket_date=pt.bucket_date,
                                            field_name=pt.field_name,
                                            distribution=pt.distribution,
                                            is_estimate=pt.is_estimate,
                                        )
                                    )
                                status = p.coverage_status
                                reason = p.coverage_reason
                                win_depth: str | None = None
                                win_level: str | None = None
                                if win_res.note:
                                    status = "degraded"
                                    reason = win_res.note
                                    if not win_res.points:
                                        win_depth = "L0"
                                        win_level = "pulse"
                                entry = _entry_from_plan(
                                    p,
                                    status=status,
                                    depth=win_depth,
                                    effective=win_level,
                                    reason=reason,
                                    origin=win_res.origin,
                                    is_estimate=win_res.is_estimate,
                                    columns_sampled=win_res.columns_sampled,
                                    columns_total=win_res.columns_total,
                                )
                            except ConnectorFailure:
                                entry = _entry_from_plan(
                                    p,
                                    status="blind",
                                    depth="off",
                                    effective="off",
                                    reason="query_failed",
                                )
                            g_entries.append(entry)
                            g_state_updates.append(
                                (
                                    p.object_id,
                                    token if entry.status == "observed" else None,
                                    last_mod,
                                    entry,
                                )
                            )

        g_cost = RunCostSummary(
            duration_ms=(time.perf_counter() - graph_started) * 1000.0,
            stage1_objects=g_s1,
            stage2_objects=g_s2,
            stage2_skipped_unchanged=g_s2_skip,
            stage3_checks=g_s3,
            bytes_scanned=g_bytes,
        )
        total_obs_written += store.record_run(
            run_id=f"{run_id}_{sg.name}",
            observed_at=observed_at,
            graph_name=sg.name,
            graph_revision=sg.revision,
            physical_revision=sg.physical_revision,
            observations=g_obs,
            state_updates=g_state_updates,
            cost=g_cost,
        )
        all_entries.extend(g_entries)
        total_s1 += g_s1
        total_s2 += g_s2
        total_s2_skipped += g_s2_skip
        total_s3 += g_s3
        total_bytes += g_bytes

    # Derive lineage_ratio across observed graphs for the active window
    _record_lineage_ratios(
        store, scoped_graphs, edges, run_id, observed_at, as_of_date, lookback_days, all_entries
    )

    # Stage 3: Cross-layer Measure Conservation & Key Referential Coverage (L3 deep / explicit)
    s3_written, s3_checks = _run_stage3_conservation(
        rt=rt,
        store=store,
        scoped_graphs=scoped_graphs,
        all_entries=all_entries,
        edges=edges,
        run_id=run_id,
        observed_at=observed_at,
        as_of_date=as_of_date,
        lookback_days=lookback_days,
    )
    total_obs_written += s3_written
    total_s3 += s3_checks

    # Materialize per-graph signals sidecars via digest evaluation
    digest = observe_digest_use_case(
        graphs=graphs,
        workspace=workspace,
        systems=systems,
        areas=areas,
        zones=zones,
        as_of=as_of_date.isoformat(),
        runtime=rt,
    )
    for sg in scoped_graphs:
        graph_entries = [e for e in all_entries if e.graph == sg.name]
        graph_ledger = build_coverage_ledger(graph_entries)
        graph_findings = [
            f for f in digest.anomalies if any(e.object_id == f.object_id for e in graph_entries)
        ]
        graph_edges = [
            es
            for es in digest.edge_shifts
            if any(
                e.object_id in (es["upstream_object_id"], es["downstream_object_id"])
                for e in graph_entries
            )
        ]
        path = store.write_signals_sidecar(
            graph_name=sg.name,
            graph_revision=sg.revision,
            physical_revision=sg.physical_revision,
            observed_at=observed_at,
            coverage=graph_ledger,
            cost=digest.cost,
            pulse=digest.pulse,
            findings=graph_findings,
            edge_shifts=graph_edges,
        )
        sidecars.append(path.relative_to(rt.root).as_posix())

    return ObserveRunResult(
        run_id=run_id,
        observed_at=observed_at,
        as_of=as_of_date.isoformat(),
        scope=scope_desc,
        coverage=build_coverage_ledger(all_entries),
        entries=tuple(all_entries),
        cost=RunCostSummary(
            duration_ms=(time.perf_counter() - started_total) * 1000.0,
            stage1_objects=total_s1,
            stage2_objects=total_s2,
            stage2_skipped_unchanged=total_s2_skipped,
            stage3_checks=total_s3,
            bytes_scanned=total_bytes,
        ),
        observations_written=total_obs_written,
        sidecars_written=tuple(sidecars),
    )


_DIGEST_STATUS_FILTERS = frozenset(
    {"observed", "degraded", "blind", "anomalous", "active", "static", "empty"}
)
_COVERAGE_STATUS_FILTERS = frozenset({"observed", "degraded", "blind"})
_COVERAGE_STATUS_RANK = {"observed": 0, "degraded": 1, "blind": 2}
_PULSE_STATE_RANK = {"anomalous": 0, "empty": 1, "active": 2, "static": 3, "blind": 4}
_DEPTH_PRIORITY = {"L3": 0, "L2": 1, "L1": 2, "L0": 3, "off": 4}
DEFAULT_COMPACT_COVERAGE_ENTRIES = 100


def _validate_projection_args(
    *,
    max_entries: int | None,
    status_filter: str | None,
    valid_statuses: frozenset[str],
) -> str | None:
    if max_entries is not None and max_entries < 0:
        raise ObserveError("invalid_limit", "max_entries must be >= 0.")
    if status_filter is None:
        return None
    cleaned = status_filter.strip().lower()
    if not cleaned:
        return None
    if cleaned not in valid_statuses:
        raise ObserveError(
            "invalid_status_filter",
            f"Unknown status_filter {status_filter!r}; expected one of: "
            f"{', '.join(sorted(valid_statuses))}.",
        )
    return cleaned


def observe_digest_use_case(
    *,
    graphs: Sequence[str] = (),
    workspace: str | None = None,
    systems: Sequence[str] = (),
    areas: Sequence[str] = (),
    zones: Sequence[str] = (),
    as_of: str | None = None,
    include_notable: bool = False,
    compact: bool = False,
    max_entries: int | None = None,
    status_filter: str | None = None,
    runtime: TarelRuntime | None = None,
) -> ObserveDigestResult:
    """Compress stored observations into the 4-axis digest."""
    rt = resolve_runtime(runtime)
    as_of_date = _parse_as_of(as_of)
    norm_status = _validate_projection_args(
        max_entries=max_entries,
        status_filter=status_filter,
        valid_statuses=_DIGEST_STATUS_FILTERS,
    )
    scope_desc, scoped_graphs, edges = _resolve_scope(
        rt, graphs=graphs, workspace=workspace, systems=systems, areas=areas, zones=zones
    )
    store = _store(rt)
    graph_names = [sg.name for sg in scoped_graphs]

    records = store.load_observations(graph_names)
    latest_run_by_graph, prev_phys_by_graph, latest_obs_at, cost = store.load_latest_runs(
        graph_names
    )
    ignored = store.load_ignored()
    saved_cov = store.load_latest_coverage(graph_names)

    entries: list[CoverageEntry] = []
    primary_keys: dict[str, set[str]] = {}
    cadences: dict[str, str | None] = {}
    schema_reports: dict[str, str | None] = {}

    for sg in scoped_graphs:
        prev_phys = prev_phys_by_graph.get(sg.name)
        if prev_phys and prev_phys != sg.physical_revision:
            chg_path = rt.graph_change_store().path(sg.name, prev_phys, sg.physical_revision)
            schema_reports[sg.name] = (
                chg_path.relative_to(rt.root).as_posix() if chg_path.is_file() else None
            )
        else:
            schema_reports[sg.name] = None

        src_pol = ObservationPolicy.from_dict(sg.source.observe if sg.source else None)
        for node in sg.objects:
            primary_keys[node.id] = sg.primary_keys.get(node.id, set())
            obj_pol = ObservationPolicy.from_dict(
                node.annotation.observe if node.annotation else None
            )
            cadences[node.id] = obj_pol.cadence or src_pol.cadence
            raw_cov = saved_cov.get((sg.name, node.id))
            if raw_cov is not None:
                entries.append(_coverage_from_dict(raw_cov))
            else:
                entries.append(
                    CoverageEntry(
                        graph=sg.name,
                        object_id=node.id,
                        label=node.label,
                        source=sg.source.name if sg.source else "unmapped",
                        connector=sg.source.connector if sg.source else "none",
                        status="blind",
                        depth="off",
                        requested_level="pulse",
                        effective_level="off",
                        reason="never_observed",
                    )
                )

    series = ObservationSeries(records)
    breaches = store.load_conservation_breaches(graph_names)
    labels_by_id = {e.object_id: e.label for e in entries}
    conservation_signals = evaluate_conservation_signals(
        conservation_records=breaches,
        labels=labels_by_id,
    )
    evaluation = evaluate_observations(
        series,
        day=as_of_date,
        latest_runs=set(latest_run_by_graph.values()),
        coverage_entries=entries,
        primary_keys=primary_keys,
        cadences=cadences,
        edges=edges,
        ignored=ignored,
        schema_change_reports=schema_reports,
        extra_signals=conservation_signals,
    )
    full_pulse = evaluation.pulse
    pulse_counts = {
        "active": sum(1 for item in full_pulse if item.state == "active"),
        "anomalous": sum(1 for item in full_pulse if item.state == "anomalous"),
        "blind": sum(1 for item in full_pulse if item.state == "blind"),
        "empty": sum(1 for item in full_pulse if item.state == "empty"),
        "static": sum(1 for item in full_pulse if item.state == "static"),
        "tables_total": len(full_pulse),
    }

    projected_pulse: tuple[PulseEntry, ...] = full_pulse
    if norm_status is not None:
        projected_pulse = tuple(
            item
            for item in projected_pulse
            if item.state == norm_status or item.coverage_status == norm_status
        )
    if compact or max_entries is not None:
        projected_pulse = tuple(
            sorted(
                projected_pulse,
                key=lambda item: (
                    _PULSE_STATE_RANK.get(item.state, 9),
                    _COVERAGE_STATUS_RANK.get(item.coverage_status, 9),
                    _DEPTH_PRIORITY.get(item.depth, 9),
                    item.graph,
                    item.label,
                ),
            )
        )
    effective_cap = max_entries
    if compact and effective_cap is None:
        effective_cap = 0 if norm_status is None else DEFAULT_COMPACT_COVERAGE_ENTRIES
    pulse_truncated = False
    if effective_cap is not None and len(projected_pulse) > effective_cap:
        projected_pulse = projected_pulse[:effective_cap]
        pulse_truncated = True
    elif norm_status is not None and len(projected_pulse) < len(full_pulse):
        pulse_truncated = True

    return ObserveDigestResult(
        contract_version=OBSERVE_DIGEST_CONTRACT_VERSION,
        scope=scope_desc,
        observed_at=latest_obs_at,
        as_of=as_of_date.isoformat(),
        coverage=build_coverage_ledger(entries),
        cost=cost,
        anomalies=evaluation.findings,
        notable_shifts=evaluation.notable if include_notable else (),
        pulse=projected_pulse,
        edge_shifts=evaluation.edge_shifts,
        noisy_series=evaluation.noisy,
        suppressed_findings=evaluation.suppressed_findings,
        pulse_counts=pulse_counts,
        pulse_truncated=pulse_truncated,
        compact=compact,
    )


def observe_coverage_use_case(
    *,
    graphs: Sequence[str] = (),
    workspace: str | None = None,
    systems: Sequence[str] = (),
    areas: Sequence[str] = (),
    zones: Sequence[str] = (),
    compact: bool = False,
    max_entries: int | None = None,
    status_filter: str | None = None,
    runtime: TarelRuntime | None = None,
) -> ObserveCoverageResult:
    """Inspect coverage honesty across scope without touching any source database."""
    rt = resolve_runtime(runtime)
    norm_status = _validate_projection_args(
        max_entries=max_entries,
        status_filter=status_filter,
        valid_statuses=_COVERAGE_STATUS_FILTERS,
    )
    scope_desc, scoped_graphs, _ = _resolve_scope(
        rt, graphs=graphs, workspace=workspace, systems=systems, areas=areas, zones=zones
    )
    store = _store(rt)
    graph_names = [sg.name for sg in scoped_graphs]
    _, _, latest_obs_at, _ = store.load_latest_runs(graph_names)
    saved_cov = store.load_latest_coverage(graph_names)

    entries: list[CoverageEntry] = []
    for sg in scoped_graphs:
        for node in sg.objects:
            raw = saved_cov.get((sg.name, node.id))
            if raw is not None:
                entries.append(_coverage_from_dict(raw))
            else:
                entries.append(
                    CoverageEntry(
                        graph=sg.name,
                        object_id=node.id,
                        label=node.label,
                        source=sg.source.name if sg.source else "unmapped",
                        connector=sg.source.connector if sg.source else "none",
                        status="blind",
                        depth="off",
                        requested_level="pulse",
                        effective_level="off",
                        reason="never_observed",
                    )
                )

    ledger = build_coverage_ledger(entries)
    filtered = [e for e in entries if norm_status is None or e.status == norm_status]
    if compact or max_entries is not None:
        filtered.sort(
            key=lambda e: (
                _COVERAGE_STATUS_RANK.get(e.status, 9),
                _DEPTH_PRIORITY.get(e.depth, 9),
                e.graph,
                e.label,
            )
        )
    effective_cap = max_entries
    if compact and effective_cap is None:
        effective_cap = DEFAULT_COMPACT_COVERAGE_ENTRIES
    truncated = False
    if effective_cap is not None and len(filtered) > effective_cap:
        filtered = filtered[:effective_cap]
        truncated = True
    elif norm_status is not None and len(filtered) < len(entries):
        truncated = True

    return ObserveCoverageResult(
        contract_version=OBSERVE_COVERAGE_CONTRACT_VERSION,
        scope=scope_desc,
        observed_at=latest_obs_at,
        coverage=ledger,
        entries=tuple(filtered),
        total_entries=len(entries),
        truncated=truncated,
        compact=compact,
    )


def observe_ignore_use_case(
    *,
    object_ids: Sequence[str],
    bucket_date: str,
    reason: str,
    metric: str | None = None,
    runtime: TarelRuntime | None = None,
) -> ObserveIgnoreResult:
    """Record an explained event so active alerts and future baselines stay clean."""
    rt = resolve_runtime(runtime)
    if not object_ids:
        raise ObserveError("invalid_ignore", "Pass at least one --object id.")
    _parse_as_of(bucket_date)
    store = _store(rt)
    now = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    recorded = store.add_ignore(
        object_ids=tuple(object_ids),
        bucket_date=bucket_date,
        metric=metric,
        reason=reason,
        created_at=now,
    )
    return ObserveIgnoreResult(
        object_ids=tuple(object_ids),
        bucket_date=bucket_date,
        metric=metric,
        reason=reason.strip(),
        recorded=recorded,
    )


def observe_list_ignores_use_case(
    *,
    object_id: str | None = None,
    bucket_date: str | None = None,
    runtime: TarelRuntime | None = None,
) -> list[IgnoredWindow]:
    """List recorded ignored windows, optionally filtered by object or bucket date."""
    rt = resolve_runtime(runtime)
    if bucket_date is not None:
        _parse_as_of(bucket_date)
    return _store(rt).list_ignores(object_id=object_id, bucket_date=bucket_date)


def observe_unignore_use_case(
    *,
    object_id: str | None = None,
    bucket_date: str | None = None,
    metric: str | None = None,
    ignore_id: int | None = None,
    runtime: TarelRuntime | None = None,
) -> dict[str, object]:
    """Remove matching ignored-window rows so suppressed findings surface again."""
    rt = resolve_runtime(runtime)
    if bucket_date is not None:
        _parse_as_of(bucket_date)
    removed = _store(rt).remove_ignore(
        object_id=object_id,
        bucket_date=bucket_date,
        metric=metric,
        ignore_id=ignore_id,
    )
    return {
        "bucket_date": bucket_date,
        "ignore_id": ignore_id,
        "metric": metric,
        "object_id": object_id,
        "removed": removed,
        "status": "ok",
    }


def observe_get_policy_use_case(
    *,
    graph: str,
    object_id: str,
    include_draft_observe: bool = False,
    runtime: TarelRuntime | None = None,
) -> dict[str, object]:
    """Read raw annotation policy and resolved observation plan for one graph object."""
    rt = resolve_runtime(runtime)
    _, scoped_graphs, _ = _resolve_scope(
        rt, graphs=(graph,), workspace=None, systems=(), areas=(), zones=()
    )
    sg = scoped_graphs[0]
    node = next((n for n in sg.objects if n.id == object_id), None)
    if node is None:
        raise ObserveError(
            "object_not_found", f"Object {object_id!r} not found in graph {graph!r}."
        )
    raw_observe = (
        dict(node.annotation.observe) if (node.annotation and node.annotation.observe) else {}
    )
    raw_conservation = (
        [item for item in raw_observe.get("conservation", []) if isinstance(item, dict)]
        if isinstance(raw_observe.get("conservation"), list)
        else []
    )
    resolved_payload: dict[str, object] | None = None
    if sg.source is not None:
        conn_check = _safe_check_connector(sg.source.connector)
        caps = frozenset(conn_check.capabilities) if conn_check else frozenset()
        available = bool(conn_check and conn_check.available)
        plan = resolve_object_plan(
            graph=sg.name,
            node=node,
            fields=sg.fields_by_obj.get(node.id, ()),
            source=sg.source,
            connector_capabilities=caps,
            connector_available=available,
            include_draft_observe=include_draft_observe,
        )
        resolved_payload = {
            "budget": plan.budget.to_dict(),
            "cadence": plan.cadence,
            "connector": sg.source.connector,
            "coverage_reason": plan.coverage_reason,
            "coverage_status": plan.coverage_status,
            "depth": DEPTH_CODE.get(plan.effective_level, "off"),
            "effective_level": plan.effective_level,
            "min_cohort_size": plan.min_cohort_size,
            "requested_level": plan.requested_level,
            "source": sg.source.name,
            "time_axis": plan.time_axis.field if plan.time_axis else None,
            "time_encoding": plan.time_axis.encoding if plan.time_axis else None,
        }
    return {
        "annotation_state": node.annotation.state if node.annotation else None,
        "conservation": raw_conservation,
        "graph": graph,
        "label": node.label,
        "object_id": object_id,
        "observe": raw_observe,
        "resolved": resolved_payload,
        "status": "ok",
    }


def observe_set_policy_use_case(
    *,
    graph: str,
    object_id: str,
    level: str | None = None,
    cadence: str | None = None,
    time_field: str | None = None,
    time_encoding: str | None = None,
    min_cohort_size: int | None = None,
    validate: bool = True,
    runtime: TarelRuntime | None = None,
) -> dict[str, object]:
    """Attach or update an annotation-driven ObservationPolicy on a graph object."""
    if time_encoding is not None and time_encoding not in TIME_ENCODINGS:
        raise ObserveError(
            "invalid_time_encoding",
            f"Unknown time encoding: {time_encoding!r}.",
            hint=f"Use one of: {', '.join(sorted(TIME_ENCODINGS))}.",
        )
    rt = resolve_runtime(runtime)
    gstore = rt.graph_store()
    doc = gstore.load(graph)
    nodes = list(doc.nodes)
    target_idx: int | None = None
    for idx, node in enumerate(nodes):
        if node.id == object_id:
            target_idx = idx
            break
    if target_idx is None:
        raise ObserveError(
            "object_not_found", f"Object {object_id!r} not found in graph {graph!r}."
        )

    node = nodes[target_idx]
    existing_raw = (
        dict(node.annotation.observe) if (node.annotation and node.annotation.observe) else {}
    )
    if level is not None:
        existing_raw["level"] = level
    if cadence is not None:
        existing_raw["cadence"] = cadence
    if time_field is not None:
        existing_raw["time_field"] = time_field
    if time_encoding is not None:
        existing_raw["time_encoding"] = time_encoding
    if min_cohort_size is not None:
        existing_raw["min_cohort_size"] = min_cohort_size
    validated_pol = ObservationPolicy.from_dict(existing_raw)
    merged_observe = validated_pol.to_dict()
    if isinstance(existing_raw.get("conservation"), list) and existing_raw["conservation"]:
        merged_observe["conservation"] = list(existing_raw["conservation"])

    if node.annotation is not None:
        new_ann = replace(
            node.annotation,
            observe=merged_observe,
            state="validated" if validate else node.annotation.state,
        )
    else:
        new_ann = GraphAnnotation(
            description=f"Observed object {node.label}.",
            provenance=AnnotationProvenance(source="human" if validate else "agent"),
            state="validated" if validate else "draft",
            observe=merged_observe,
        )
    nodes[target_idx] = replace(node, annotation=new_ann)
    updated_doc = replace(doc, nodes=tuple(nodes))
    gstore.save(updated_doc)
    return {
        "graph": graph,
        "object_id": object_id,
        "observe": merged_observe,
        "state": new_ann.state,
        "status": "ok",
    }


def observe_set_source_policy_use_case(
    *,
    source: str,
    default_level: str | None = None,
    max_level: str | None = None,
    cadence: str | None = None,
    min_cohort_size: int | None = None,
    budget: dict[str, float | int] | None = None,
    clear: bool = False,
    runtime: TarelRuntime | None = None,
) -> dict[str, object]:
    """Merge source-wide observation defaults and the cost budget into a source profile.

    Only the given keys change; ``clear`` drops the stored source policy first. The source's
    enrichment permissions are never touched: a policy cannot widen what TAREL may read.
    """
    rt = resolve_runtime(runtime)
    store = rt.source_store()
    profile = store.load(source)
    raw: dict[str, Any] = {} if clear else dict(profile.observe or {})
    for key, value in (
        ("default_level", default_level),
        ("max_level", max_level),
        ("cadence", cadence),
        ("min_cohort_size", min_cohort_size),
    ):
        if value is not None:
            raw[key] = value
    if budget:
        merged_budget = dict(raw.get("budget") or {})
        merged_budget.update(budget)
        raw["budget"] = merged_budget
    policy = ObservationPolicy.from_dict(raw)  # validates levels, cadence and budget values
    observe = policy.to_dict() or None
    store.save(replace(profile, observe=observe))
    return {"observe": observe or {}, "source": source, "status": "ok"}


def observe_add_conservation_use_case(
    *,
    graph: str,
    downstream_object_id: str,
    upstream_object_id: str,
    upstream_field: str,
    downstream_field: str,
    grain: str = "total",
    mode: str = "exact",
    tolerance: float = 0.001,
    validate: bool = True,
    runtime: TarelRuntime | None = None,
) -> dict[str, object]:
    """Attach a cross-layer Measure Conservation rule directly to a downstream object annotation."""
    rt = resolve_runtime(runtime)
    gstore = rt.graph_store()
    doc = gstore.load(graph)
    nodes = list(doc.nodes)
    target_idx = next((i for i, n in enumerate(nodes) if n.id == downstream_object_id), None)
    if target_idx is None:
        raise ObserveError(
            "object_not_found",
            f"Object {downstream_object_id!r} not found in graph {graph!r}.",
        )
    spec = ConservationSpec.from_dict(
        {
            "downstream_field": downstream_field,
            "grain": grain,
            "mode": mode,
            "tolerance": tolerance,
            "upstream_field": upstream_field,
            "upstream_object_id": upstream_object_id,
        },
        downstream_object_id=downstream_object_id,
    )
    node = nodes[target_idx]
    existing_raw = (
        dict(node.annotation.observe) if (node.annotation and node.annotation.observe) else {}
    )
    existing_raw.setdefault("level", "deep")
    raw_list = list(existing_raw.get("conservation") or [])
    spec_dict = spec.to_dict()
    raw_list = [
        item
        for item in raw_list
        if not (
            isinstance(item, dict)
            and item.get("upstream_object_id") == upstream_object_id
            and item.get("upstream_field") == upstream_field
            and item.get("downstream_field") == downstream_field
        )
    ]
    raw_list.append(spec_dict)
    existing_raw["conservation"] = raw_list

    if node.annotation is not None:
        new_ann = replace(
            node.annotation,
            observe=existing_raw,
            state="validated" if validate else node.annotation.state,
        )
    else:
        new_ann = GraphAnnotation(
            description=f"Conserved downstream object {node.label}.",
            provenance=AnnotationProvenance(source="human" if validate else "agent"),
            state="validated" if validate else "draft",
            observe=existing_raw,
        )
    nodes[target_idx] = replace(node, annotation=new_ann)
    gstore.save(replace(doc, nodes=tuple(nodes)))
    return {
        "conservation": spec_dict,
        "graph": graph,
        "object_id": downstream_object_id,
        "status": "ok",
    }


def observe_remove_conservation_use_case(
    *,
    graph: str,
    downstream_object_id: str,
    upstream_object_id: str | None = None,
    upstream_field: str | None = None,
    downstream_field: str | None = None,
    remove_all: bool = False,
    runtime: TarelRuntime | None = None,
) -> dict[str, object]:
    """Remove matching Measure Conservation rule(s) from a downstream object annotation."""
    if not remove_all and not any((upstream_object_id, upstream_field, downstream_field)):
        raise ObserveError(
            "invalid_conservation_filter",
            "Provide upstream_object_id, upstream_field, downstream_field, or remove_all=True.",
        )
    rt = resolve_runtime(runtime)
    gstore = rt.graph_store()
    doc = gstore.load(graph)
    nodes = list(doc.nodes)
    target_idx = next((i for i, n in enumerate(nodes) if n.id == downstream_object_id), None)
    if target_idx is None:
        raise ObserveError(
            "object_not_found",
            f"Object {downstream_object_id!r} not found in graph {graph!r}.",
        )
    node = nodes[target_idx]
    existing_raw = (
        dict(node.annotation.observe) if (node.annotation and node.annotation.observe) else {}
    )
    raw_list = list(existing_raw.get("conservation") or [])
    if remove_all:
        removed_items = [item for item in raw_list if isinstance(item, dict)]
        remaining: list[object] = []
    else:
        removed_items = []
        remaining = []
        for item in raw_list:
            matched = (
                isinstance(item, dict)
                and (
                    upstream_object_id is None
                    or item.get("upstream_object_id") == upstream_object_id
                )
                and (upstream_field is None or item.get("upstream_field") == upstream_field)
                and (downstream_field is None or item.get("downstream_field") == downstream_field)
            )
            if matched:
                removed_items.append(item)
            else:
                remaining.append(item)
    removed = len(raw_list) - len(remaining)
    if removed > 0 and node.annotation is not None:
        if remaining:
            existing_raw["conservation"] = remaining
        else:
            existing_raw.pop("conservation", None)
        new_ann = replace(node.annotation, observe=existing_raw or None)
        nodes[target_idx] = replace(node, annotation=new_ann)
        gstore.save(replace(doc, nodes=tuple(nodes)))
        removed_specs = [
            (
                str(item["upstream_object_id"]) if item.get("upstream_object_id") else None,
                str(item["upstream_field"]) if item.get("upstream_field") else None,
                str(item["downstream_field"]) if item.get("downstream_field") else None,
            )
            for item in removed_items
        ]
        _store(rt).remove_conservation_outcomes(
            graph_name=graph,
            object_id=downstream_object_id,
            removed_specs=removed_specs,
            remove_all=remove_all,
        )
    return {
        "graph": graph,
        "object_id": downstream_object_id,
        "remaining": remaining,
        "removed": removed,
        "status": "ok",
    }


def _run_stage3_conservation(
    *,
    rt: TarelRuntime,
    store: Any,
    scoped_graphs: Sequence[_ScopedGraph],
    all_entries: list[CoverageEntry],
    edges: Sequence[tuple[str, str]],
    run_id: str,
    observed_at: str,
    as_of_date: date,
    lookback_days: int,
) -> tuple[int, int]:
    """Run Stage 3 Measure Conservation and correlated FK orphan checks for eligible edges."""
    nodes_by_id: dict[str, GraphNode] = {}
    fields_by_obj: dict[str, tuple[FieldMetadata, ...]] = {}
    graph_by_obj: dict[str, _ScopedGraph] = {}
    fk_by_obj: dict[str, tuple[Any, ...]] = {}
    for sg in scoped_graphs:
        fks = fk_targets_for_graph(sg.document)
        for node in sg.objects:
            nodes_by_id[node.id] = node
            fields_by_obj[node.id] = sg.fields_by_obj.get(node.id, ())
            graph_by_obj[node.id] = sg
            if node.id in fks:
                fk_by_obj[node.id] = fks[node.id]

    entry_by_obj = {e.object_id: e for e in all_entries}
    deep_ids = {
        e.object_id
        for e in all_entries
        if e.status != "blind" and e.effective_level == "deep"
    }
    specs = discover_conservation_specs(
        deep_object_ids=deep_ids,
        nodes_by_id=nodes_by_id,
        fields_by_obj=fields_by_obj,
        lineage_edges=edges,
        documents=[sg.document for sg in scoped_graphs],
    )
    if not specs:
        return 0, 0

    first_day = as_of_date - timedelta(days=max(1, lookback_days) - 1)
    configured_cache: dict[str, ConfiguredConnector | None] = {}

    def _ctx(oid: str, start_day: date, end_day: date) -> ConservationCheckContext | None:
        sg = graph_by_obj.get(oid)
        node = nodes_by_id.get(oid)
        entry = entry_by_obj.get(oid)
        if sg is None or node is None or entry is None or sg.source is None:
            return None
        if not sg.source.allows_enrichment("aggregates"):
            return None
        if sg.source.name not in configured_cache:
            configured_cache[sg.source.name] = _resolve_configured_connector(rt, sg.source)
        cfg = configured_cache[sg.source.name]
        if cfg is None:
            return None
        t_axis = (
            ObserveTimeAxis(
                field=entry.time_axis,
                encoding=entry.time_encoding,
                start_date=start_day.isoformat(),
                end_date=end_day.isoformat(),
            )
            if entry.time_axis and entry.time_encoding
            else None
        )
        return ConservationCheckContext(
            graph=sg.name,
            object_id=oid,
            label=node.label,
            namespace=str(node.metadata.get("namespace") or "main"),
            object_name=str(node.metadata.get("name") or node.label),
            configured=cfg,
            time_axis=t_axis,
            fk_targets=fk_by_obj.get(oid, ()),
        )

    total_written = 0
    total_checks = 0
    obs_by_graph: dict[str, list[StoredObservation]] = {}
    outcomes_rows: list[tuple[str, str, str, str, str, float, bool, dict[str, object]]] = []

    for spec in specs:
        start_day, end_day = first_day, as_of_date
        endpoints = (
            entry_by_obj.get(spec.upstream_object_id),
            entry_by_obj.get(spec.downstream_object_id),
        )
        if spec.grain != "total" and any(
            e is not None and e.time_encoding in MONTH_ENCODINGS for e in endpoints
        ):
            # A month bucket holds its whole month: compare whole months on both sides (start
            # and end), and a daily endpoint cannot be compared day by day with a monthly one.
            start_day, end_day = first_day.replace(day=1), month_end(as_of_date)
            if spec.grain == "day":
                spec = replace(spec, grain="month")
        up_ctx = _ctx(spec.upstream_object_id, start_day, end_day)
        dn_ctx = _ctx(spec.downstream_object_id, start_day, end_day)
        if up_ctx is None or dn_ctx is None:
            continue
        obs, outcome, checks = run_conservation_check(
            spec,
            upstream=up_ctx,
            downstream=dn_ctx,
            as_of=as_of_date.isoformat(),
        )
        total_checks += checks
        if obs:
            obs_by_graph.setdefault(dn_ctx.graph, []).extend(obs)
        if outcome is not None:
            outcomes_rows.append(
                (
                    outcome.graph_name,
                    outcome.object_id,
                    outcome.upstream_object_id,
                    outcome.field_name,
                    outcome.bucket_date,
                    outcome.mass_ratio,
                    outcome.breached,
                    outcome.details,
                )
            )

    if outcomes_rows:
        store.record_conservation_outcomes(outcomes_rows, observed_at=observed_at)
    # Upgrade depth to L3 for downstream objects that completed Stage 3 conservation checks
    l3_completed_ids = {row[1] for row in outcomes_rows}
    l3_state_updates_by_graph: dict[
        str, list[tuple[str, str | None, str | None, CoverageEntry]]
    ] = {}
    if l3_completed_ids:
        for idx, ent in enumerate(all_entries):
            if ent.object_id not in l3_completed_ids:
                continue
            promoted_status = (
                "observed"
                if ent.status == "degraded" and ent.reason == "no_time_axis"
                else ent.status
            )
            promoted_reason = (
                None if ent.status == "degraded" and ent.reason == "no_time_axis" else ent.reason
            )
            upgraded = replace(
                ent,
                depth="L3",
                effective_level="deep",
                status=promoted_status,
                reason=promoted_reason,
            )
            all_entries[idx] = upgraded
            l3_state_updates_by_graph.setdefault(ent.graph, []).append(
                (ent.object_id, None, None, upgraded)
            )
    for gname in sorted(set(obs_by_graph) | set(l3_state_updates_by_graph)):
        total_written += store.append_to_run(
            run_id=f"{run_id}_{gname}",
            observed_at=observed_at,
            graph_name=gname,
            observations=obs_by_graph.get(gname, ()),
            state_updates=l3_state_updates_by_graph.get(gname, ()),
            add_stage3_checks=total_checks,
        )
    return total_written, total_checks


def _store(rt: TarelRuntime) -> Any:
    from tarel.observe.store import ObservationStore

    return ObservationStore(rt.root / "anomaly")


def _resolve_scope(
    rt: TarelRuntime,
    *,
    graphs: Sequence[str],
    workspace: str | None,
    systems: Sequence[str],
    areas: Sequence[str],
    zones: Sequence[str],
) -> tuple[dict[str, object], list[_ScopedGraph], list[tuple[str, str]]]:
    if bool(graphs) == bool(workspace):
        raise ObserveError("invalid_scope", "Pass either --graph or --workspace.")
    allowed_objects: set[str] | None = None
    if workspace:
        resolved = resolve_workspace_scope_use_case(
            workspace,
            systems=tuple(systems),
            areas=tuple(areas),
            zones=tuple(zones),
            runtime=rt,
        )
        graph_names = tuple(resolved.graph_names)
        allowed_objects = {item.object_id for item in resolved.objects}
        scope_desc: dict[str, object] = {"workspace": workspace, **resolved.selection.to_dict()}
    else:
        graph_names = tuple(dict.fromkeys(graphs))
        scope_desc = {"graphs": list(graph_names)}

    sources_by_graph = _sources_by_graph(rt)
    scoped: list[_ScopedGraph] = []
    known_ids: set[str] = set()
    for name in graph_names:
        doc = rt.graph_store().load(name)
        fk_fields = _foreign_key_fields(doc)
        fields_map: dict[str, list[FieldMetadata]] = {}
        pks: dict[str, set[str]] = {}
        for node in doc.nodes:
            if node.type != "field":
                continue
            oid = str(node.metadata.get("object_id") or "")
            is_pk = bool(node.metadata.get("is_primary_key"))
            if is_pk:
                pks.setdefault(oid, set()).add(node.label)
            sem_type = node.metadata.get("semantic_type")
            ann = node.annotation
            fields_map.setdefault(oid, []).append(
                FieldMetadata(
                    name=node.label,
                    data_type=str(node.metadata.get("data_type") or ""),
                    position=int(node.metadata.get("position") or 0),
                    is_primary_key=is_pk,
                    is_foreign_key=(oid, node.label) in fk_fields,
                    role=ann.role if ann else None,
                    semantic_type=str(sem_type) if isinstance(sem_type, str) else None,
                    tags=ann.tags if ann else (),
                    observe=ObservationPolicy.from_dict(ann.observe if ann else None),
                )
            )
        objs = tuple(
            node
            for node in doc.nodes
            if node.type in {"table", "view", "file"}
            and (allowed_objects is None or node.id in allowed_objects)
        )
        for obj in objs:
            known_ids.add(obj.id)
        scoped.append(
            _ScopedGraph(
                name=name,
                document=doc,
                revision=graph_revision(doc),
                physical_revision=physical_graph_revision(doc),
                source=sources_by_graph.get(name),
                objects=objs,
                fields_by_obj={
                    oid: tuple(sorted(items, key=lambda f: f.position))
                    for oid, items in fields_map.items()
                },
                primary_keys=pks,
            )
        )

    edges = _lineage_edges(rt, known_ids)
    return scope_desc, scoped, edges


def _sources_by_graph(rt: TarelRuntime) -> dict[str, SourceProfile]:
    mapping: dict[str, SourceProfile] = {}
    sstore = rt.source_store()
    for name in sstore.list():
        profile = sstore.load(name)
        for g in profile.graphs:
            mapping[g] = profile
    return mapping


def _foreign_key_fields(doc: GraphDocument) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for edge in doc.edges:
        if edge.type in {"foreign_key", "references"}:
            cols = edge.metadata.get("from_fields") or edge.metadata.get("source_fields") or ()
            if isinstance(cols, list):
                for c in cols:
                    out.add((edge.source_id, str(c)))
    return out


def _lineage_edges(rt: TarelRuntime, known_ids: set[str]) -> list[tuple[str, str]]:
    edges: set[tuple[str, str]] = set()
    lstore = rt.lineage_store()
    for name in lstore.list():
        try:
            items = table_lineage_view_use_case(name, runtime=rt)
        except TarelError:
            continue
        for item in items:
            if item.source in known_ids and item.target in known_ids and item.source != item.target:
                edges.add((item.source, item.target))
    return sorted(edges)


def _record_lineage_ratios(
    store: Any,
    scoped_graphs: Sequence[_ScopedGraph],
    edges: Sequence[tuple[str, str]],
    run_id: str,
    observed_at: str,
    as_of_date: date,
    lookback_days: int,
    entries: Sequence[CoverageEntry] = (),
) -> None:
    if not edges:
        return
    graph_names = [sg.name for sg in scoped_graphs]
    records = store.load_observations(graph_names)
    series = ObservationSeries(records)
    # Real month-start buckets only: file snapshots of a month column stay daily and comparable.
    month_grained = month_grained_objects(series, entries)
    owner: dict[str, _ScopedGraph] = {
        node.id: sg for sg in scoped_graphs for node in sg.objects
    }
    first = as_of_date - timedelta(days=max(1, lookback_days) - 1)
    by_graph: dict[str, list[StoredObservation]] = {}
    for up, down in edges:
        if up in month_grained or down in month_grained:
            continue  # a day-by-day row ratio is meaningless when one side buckets by month
        up_rows = series.values.get((up, None, "rows", None), {})
        down_rows = series.values.get((down, None, "rows", None), {})
        if not up_rows or not down_rows or down not in owner:
            continue
        sg = owner[down]
        for offset in range(max(1, lookback_days)):
            b = (first + timedelta(days=offset)).isoformat()
            u = up_rows.get(b)
            d = down_rows.get(b)
            if u is not None and d is not None and u > 0:
                by_graph.setdefault(sg.name, []).append(
                    StoredObservation(
                        object_id=down,
                        metric="lineage_ratio",
                        value=round(d / u, 6),
                        origin="derived",
                        bucket_date=b,
                        upstream_object_id=up,
                    )
                )
    for gname, obs in by_graph.items():
        store.append_to_run(
            run_id=f"{run_id}_{gname}",
            observed_at=observed_at,
            graph_name=gname,
            observations=obs,
        )


def _safe_check_connector(name: str) -> Any | None:
    try:
        return check_connector(name)
    except TarelError:
        return None


def _resolve_configured_connector(
    rt: TarelRuntime,
    source: SourceProfile,
) -> ConfiguredConnector | None:
    config: Path | None = None
    if source.config_reference is not None:
        kind, value = config_reference_parts(source.config_reference)
        if kind == "env":
            resolved = os.getenv(value)
            if not resolved:
                return None
            config = Path(resolved).expanduser()
        else:
            config = (rt.root / value).resolve()
            if not config.is_file():
                return None
    try:
        return configured_connector(source.connector, config_path=config, database=source.database)
    except TarelError:
        return None


def _entry_from_plan(
    plan: ResolvedObjectPlan,
    *,
    status: str | None = None,
    depth: str | None = None,
    effective: str | None = None,
    reason: str | None = None,
    origin: str | None = None,
    is_estimate: bool = False,
    stage2_skipped: bool = False,
    columns_sampled: int | None = None,
    columns_total: int | None = None,
) -> CoverageEntry:
    eff = effective if effective is not None else plan.effective_level
    return CoverageEntry(
        graph=plan.graph,
        object_id=plan.object_id,
        label=plan.label,
        source=plan.source,
        connector=plan.connector,
        status=status if status is not None else plan.coverage_status,
        depth=depth if depth is not None else DEPTH_CODE[eff],
        requested_level=plan.requested_level,
        effective_level=eff,
        reason=reason if reason is not None else plan.coverage_reason,
        origin=origin,
        is_estimate=is_estimate,
        time_axis=plan.time_axis.field if plan.time_axis else None,
        time_encoding=plan.time_axis.encoding if plan.time_axis else None,
        stage2_skipped=stage2_skipped,
        columns_sampled=columns_sampled,
        columns_total=columns_total,
    )


def _coverage_from_dict(raw: dict[str, Any]) -> CoverageEntry:
    return CoverageEntry(
        graph=str(raw["graph"]),
        object_id=str(raw["object_id"]),
        label=str(raw.get("label") or raw["object_id"]),
        source=str(raw.get("source") or ""),
        connector=str(raw.get("connector") or ""),
        status=str(raw.get("status") or "blind"),
        depth=str(raw.get("depth") or "off"),
        requested_level=str(raw.get("requested_level") or "pulse"),
        effective_level=str(raw.get("effective_level") or "off"),
        reason=str(raw["reason"]) if raw.get("reason") else None,
        origin=str(raw["origin"]) if raw.get("origin") else None,
        is_estimate=bool(raw.get("is_estimate", False)),
        time_axis=str(raw["time_axis"]) if raw.get("time_axis") else None,
        time_encoding=str(raw["time_encoding"]) if raw.get("time_encoding") else None,
        stage2_skipped=bool(raw.get("stage2_skipped", False)),
        columns_sampled=(
            int(raw["columns_sampled"]) if raw.get("columns_sampled") is not None else None
        ),
        columns_total=int(raw["columns_total"]) if raw.get("columns_total") is not None else None,
    )


def _parse_as_of(raw: str | None) -> date:
    if raw is None:
        return datetime.now(tz=UTC).date()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ObserveError("invalid_date", f"Date must be YYYY-MM-DD: {raw!r}") from exc


def _observed_at_iso(as_of: str | None) -> str:
    if as_of is not None:
        return f"{as_of}T23:00:00Z"
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
